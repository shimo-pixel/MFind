"""Search a local Everything instance with voidtools' official ES client."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

from .embedding import Cancelled
from .everything_component import ES, installed_executable
from .ranking import Result

RESULT_LIMIT = 10000
EPOCH_FILETIME = 116444736000000000

def run_es(args, stop):
    with subprocess.Popen([str(ES), *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as process:
        deadline = time.monotonic() + 12
        while process.poll() is None:
            cancelled = stop.wait(.05)
            if cancelled or time.monotonic() >= deadline:
                process.kill()
                process.wait()
                if cancelled:
                    raise Cancelled()
                raise OSError("Everything 没有及时响应，请检查它是否正在建立索引。")
        return process.returncode


def read_results(path, stop):
    if not path.is_file():
        return []
    results = []
    try:
        content = path.read_text(encoding="utf-8-sig")
        # ES writes a zero-byte export when a search has no hits.
        rows = json.loads(content) if content.strip() else []
        for row in rows:
            if stop.is_set():
                raise Cancelled()
            name = row["filename"]
            full_path = Path(name)
            if not full_path.is_absolute():
                continue
            is_dir = bool(int(row.get("attributes") or 0) & 16) or name.endswith(("/", "\\"))
            modified = max(0, (int(row.get("date_modified") or 0) - EPOCH_FILETIME) * 100)
            size = row.get("size")
            results.append(Result(str(full_path), "", False, None, False, modified=modified,
                                  is_dir=is_dir, size=None if is_dir or size is None else int(size), external=True))
    except (KeyError, ValueError, TypeError) as error:
        raise OSError("Everything 返回的结果格式不兼容。") from error
    return results


def search(query, stop):
    if os.name != "nt" or not ES.is_file():
        raise OSError("文件名检索需要 Windows 版 MFind 附带的 Everything 命令行组件。")
    with TemporaryDirectory(prefix="find-everything-") as folder:
        output = Path(folder) / "results.json"
        args = ["-timeout", "6000", "-n", str(RESULT_LIMIT + 1), "-filename", "-size", "-dm",
                "-attributes", "-date-format", "2", "-size-format", "1", "-no-match-path",
                "-no-case", "-no-whole-word", "-no-result-error", "-export-json", str(output), "-search*", query]

        def query_backend(instance=()):
            output.unlink(missing_ok=True)
            return run_es([*instance, *args], stop)

        code = query_backend()
        if code == 8:
            code = query_backend(("-instance", "1.5a"))
        if code == 8:
            executable = installed_executable()
            if not executable:
                raise OSError("Everything 未安装或未运行。请在 MFind 安装包中勾选 Everything，或启动已有的标准版 Everything。")
            subprocess.Popen([str(executable), "-startup"], cwd=executable.parent)
            deadline = time.monotonic() + 18
            while code == 8 and time.monotonic() < deadline:
                if stop.wait(.25):
                    raise Cancelled()
                code = query_backend()
                if code == 8:
                    code = query_backend(("-instance", "1.5a"))
        if code == 8:
            raise OSError("未能连接到 Everything。请确认标准版 Everything 正在运行并允许本机 IPC。")
        if code not in (0, 9):
            raise OSError(f"Everything 文件名检索失败（错误 {code}）。请检查 Everything 是否已完成索引。")
        results = [] if code == 9 else read_results(output, stop)
        note = f"结果超过 {RESULT_LIMIT:,} 项，已显示前 {RESULT_LIMIT:,} 项 · 可缩小关键词范围" if (
            len(results) > RESULT_LIMIT) else f"Everything · 全盘文件名 · {len(results):,} 项"
        return results[:RESULT_LIMIT], note
