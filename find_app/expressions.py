"""Local file-level boolean queries. Only the disposable worker evaluates user regexes."""
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from itertools import groupby
from pathlib import Path

from .library import scope_filter, subtree_ranges
from .ranking import Result

HELP = r"""新窗口默认使用文件名检索。输入 / 可查看模式命令，按 Tab 补全并按 Enter 确认。
/vector 语义检索，/file 文件名检索，/keyword 关键词检索。精确短语可加双引号。
文件名检索直接使用 Everything 搜索语法。以下是正文表达式语法。

合同 AND 付款                同一文件中同时出现（可跨段）
合同 OR 发票                    任一词命中
合同 NOT 草稿                 排除包含“草稿”的文件
NOT 草稿                          在当前目录全部索引文件中取补集
(合同 OR 协议) AND 付款 NOT 草稿
"项目验收报告"                 精确短语
/合同编号\s*\d+/ AND 付款    正则与关键词组合

优先级为括号、NOT (!)、AND (&)、OR (|)。英文运算符须大写。
文件名和已索引正文均参与，默认忽略大小写。含运算符的原文用双引号括起。
正则中的 / 写成 \/。也可勾选“纯正则”，直接输入正则表达式。
本地表达式搜索不调用 API。按清空快捷键可取消搜索。"""

OPERATORS = re.compile(r'(?<![\w])(?:NOT|OR|AND)(?![\w])|[()&|!"/]')
AUTO = re.compile(r'(?:^|[\s()])(?:AND|OR|NOT)(?=$|[\s()])|[&|]|(?:^|[\s(])!|'
                  r'(?:^|[\s(])/(?:\\.|[^/\\])+/($|[\s)])|"')
SEARCH_MODES = (("/vector", "语义检索"), ("/keyword", "关键词检索"), ("/file", "文件名检索"))


def mode_command(value):
    text = value.strip()
    return text.casefold() if text.startswith("/") and "/" not in text[1:] else None


def mode_matches(command):
    if command.startswith("/e") and "/exact".startswith(command):
        return [(1, "/exact", SEARCH_MODES[1][1])]
    return [(i, name, label) for i, (name, label) in enumerate(SEARCH_MODES) if name.startswith(command)]


def is_expression(query, raw=False):
    if not raw and re.fullmatch(r'https?://\S+', query, re.I):
        return False
    return raw or bool(AUTO.search(query))


def tokens(text):
    i = 0
    while i < len(text):
        m = OPERATORS.search(text, i)
        j = m.start() if m else len(text)
        if text[i:j].strip():
            yield "word", text[i:j].strip(), i
        if not m:
            break
        op = m.group()
        i = m.end()
        if op in ('"', '/'):
            buf = []
            while i < len(text) and text[i] != op:
                if text[i] == '\\' and i + 1 < len(text):
                    if text[i+1] == op:
                        i += 1
                    elif op == '/':
                        buf.append(text[i])
                        i += 1
                buf.append(text[i])
                i += 1
            if i == len(text) or not buf:
                raise ValueError(f"第 {j+1} 个字符处的引号或正则未闭合，或内容为空。")
            yield "regex" if op == '/' else "word", ''.join(buf), j
            i += 1
        else:
            yield {'!': 'NOT', '&': 'AND', '|': 'OR'}.get(op, op), op, j
    yield "end", "", len(text)


class Expression:
    def __init__(self, text, raw=False):
        self.patterns = []
        self.stream = iter([("regex", text, 0), ("end", "", len(text))] if raw else tokens(text))
        self.token = next(self.stream)
        self.tree = self.parse(0, 0)
        if self.token[0] != 'end':
            self.error("多余的符号或缺少运算符")

    def error(self, message):
        raise ValueError(f"第 {self.token[2]+1} 个字符附近：{message}")

    def take(self):
        token = self.token
        self.token = next(self.stream)
        return token

    def parse(self, level, depth):
        if depth > 60 or len(self.patterns) >= 128:
            self.error("表达式过于复杂")
        if self.token[0] == 'end':
            self.error("缺少搜索内容")
        kind, value, pos = self.take()
        if kind == '(':
            left = self.parse(0, depth+1)
            if self.token[0] != ')':
                self.error("缺少右括号")
            self.take()
        elif kind == 'NOT':
            left = ('NOT', self.parse(3, depth+1))
        elif kind in ('word', 'regex'):
            left = len(self.patterns)
            try:
                self.patterns.append(re.compile(value if kind == 'regex' else re.escape(value), re.I))
            except (re.error, OverflowError, RecursionError) as exc:
                raise ValueError(f"第 {pos+1} 个字符附近的正则无效：{exc}") from exc
        else:
            raise ValueError(f"第 {pos+1} 个字符附近缺少搜索内容。")
        while True:
            op = self.token[0]
            precedence = {'AND': 2, 'NOT': 2, 'OR': 1}.get(op, 0)
            if precedence <= level:
                return left
            if op != 'NOT':
                self.take()
            left = ('OR' if op == 'OR' else 'AND', left, self.parse(precedence, depth+1))

    def test(self, node, found):
        if isinstance(node, int):
            return node in found
        if node[0] == 'NOT':
            return not self.test(node[1], found)
        if node[0] == 'AND':
            return self.test(node[1], found) and self.test(node[2], found)
        return self.test(node[1], found) or self.test(node[2], found)

    def match(self, name, passages):
        found = {i for i, pattern in enumerate(self.patterns) if pattern.search(name)}
        sample = excerpt = ""
        for body in passages:
            if not body:
                continue
            if not sample:
                sample = body[:500]
            for i, pattern in enumerate(self.patterns):
                if i in found and excerpt:
                    continue
                hit = pattern.search(body)
                if hit:
                    found.add(i)
                    if not excerpt:
                        excerpt = body[max(0, hit.start()-180):hit.start()+420]
            if len(found) == len(self.patterns):
                break
        if not self.test(self.tree, found):
            return None
        text = excerpt or sample
        spans = []
        for p in self.patterns:
            for m in p.finditer(text):
                if m.end() > m.start():
                    spans.append(m.span())
                if len(spans) >= 250:
                    return text, spans
        return text, spans


def scan(database, directory, ranges, query, raw):
    expr = Expression(query, raw)
    clause, args = scope_filter(ranges, "f.key")
    with closing(sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute(f"""SELECT f.key, f.path, f.modified, f.size, p.body FROM files f
            LEFT JOIN passages p ON p.file_id=f.id WHERE {clause}
            ORDER BY f.key, p.id""", args)
        for (_, path, stamp, size), group in groupby(rows, lambda row: row[:4]):
            file = Path(path)
            match = expr.match(file.name, (r[4] for r in group))
            if match is not None:
                yield str(file.relative_to(directory) if directory else file), stamp, size, *match


def scan_preview(database, path_key, query, raw):
    expr = Expression(query, raw)

    def positive(node, negated=False):
        if isinstance(node, int):
            if not negated:
                yield node
        elif node[0] == "NOT":
            yield from positive(node[1], not negated)
        else:
            yield from positive(node[1], negated)
            yield from positive(node[2], negated)

    patterns = [expr.patterns[i] for i in positive(expr.tree)]
    with closing(sqlite3.connect(Path(database).as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT DISTINCT p.body FROM files f JOIN passages p ON p.file_id=f.id
                             WHERE f.key=?""", (path_key,))
        for (body,) in rows:
            spans = {hit.span() for pattern in patterns for hit in pattern.finditer(body)
                     if hit.start() < hit.end()}
            if spans:
                yield body, sorted(spans)


def worker():
    with open('request.json', encoding='utf-8') as inp, open('results.jsonl', 'x', encoding='utf-8') as out:
        try:
            request = json.load(inp)
            rows = scan_preview(*request["preview"]) if isinstance(request, dict) else scan(*request)
            for row in rows:
                out.write(json.dumps(row, ensure_ascii=False) + '\n')
        except Exception as exc:
            out.write(json.dumps({"error": str(exc)}) + '\n')


def worker_rows(index, request, stop, timeout):
    from .embedding import Cancelled
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False) and Path(sys.executable).name.lower() not in ('mfind.exe', 'find.exe'):
        cmd += ['-c', 'import sys;sys.path.insert(0,sys.argv[1]);from find_app.expressions import worker;worker()',
                str(Path(__file__).resolve().parent.parent)]
    else:
        cmd.append('--expression-worker')
    with tempfile.TemporaryDirectory(prefix='find-query-', dir=index.data) as tmp:
        folder = Path(tmp)
        (folder / 'request.json').write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
        with subprocess.Popen(cmd, cwd=folder, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if stop.wait(.04) or time.monotonic() > deadline:
                    proc.kill()
                    proc.wait()
                    if stop.is_set():
                        raise Cancelled()
                    raise ValueError("表达式搜索超时，请简化正则或缩小目录范围。")
            if proc.returncode:
                raise RuntimeError("本地表达式进程未能完成搜索。")
        with (folder / 'results.jsonl').open(encoding='utf-8') as stream:
            for line in stream:
                if stop.is_set():
                    raise Cancelled()
                row = json.loads(line)
                if isinstance(row, dict):
                    raise ValueError(row['error'])
                yield row


def isolated(index, query, raw, stop, timeout=45, *, directories=()):
    directory = None if directories else str(index.directory)
    ranges = subtree_ranges(directories) if directories else (index.scope,)
    request = [str(index.db), directory, ranges, query, raw]
    results = [
        Result(path, text, True, None, True, modified=modified, size=size, highlights=tuple(map(tuple, spans)),
               external=bool(directories))
        for path, modified, size, text, spans in worker_rows(index, request, stop, timeout)
    ]
    return results, f"本地表达式 · {len(results):,} 个文件"


def preview_matches(index, path, query, raw, stop):
    from .library import canonical
    request = {"preview": [str(index.db), canonical(path), query, raw]}
    return worker_rows(index, request, stop, 10)
