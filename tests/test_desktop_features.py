import csv
from datetime import datetime
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from find_app.embedding import Settings, Profile, load_settings, save_settings, Cancelled
from find_app.exporting import export
from find_app.expressions import Expression, is_expression, isolated
from find_app.index import Index
from find_app.keys import DEFAULTS, parse, validate
from find_app.ranking import Result
from find_app.schedule import Schedule, next_run, compact, run_batch
from find_app.windows import Instance


class DesktopTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "local"
        self.directory = self.root / "项目 资料"
        self.directory.mkdir()
        self.data.mkdir()
        self.settings = Settings()
        self.entries = []

    def run_index(self, mode="local", paths=None, confirm=None):
        return run_batch(self.data, paths or [self.directory], self.settings, mode, Event(),
                         lambda _: None, self.entries.append, confirm)

    def test_expression_precedence_and_file_scope(self):
        for s in ("预算 (新版).docx", "如何写项目计划？", "report and archive", "https://example.com/a?x=1&y=2"):
            self.assertFalse(is_expression(s))
        for s in ('合同 AND 付款', '合同 & 付款', '合同 NOT 草稿', '(付款 OR 收据) AND 合同',
                  r'/付款\s*\d+/ AND 合同', '合同 & !草稿', '"付款"', '合同 | 发票', 'NOT 草稿'):
            self.assertTrue(is_expression(s))
            self.assertIsNotNone(Expression(s).match("合同.txt", ["其他", "付款 500"]))
        self.assertIsNone(Expression("NOT 草稿").match("草稿文档", ["正文"]))
        self.assertIsNone(Expression("收据 OR 付款 AND 合同").match("x", ["付款"]))
        self.assertIsNone(Expression("合同 AND (付款 OR 发票) NOT 草稿").match(
            "合同", ["发票", "草稿"]))
        self.assertTrue(Expression("foo|bar", raw=True).match("file", ["FOO"]))
        self.assertTrue(Expression(r'/a\/b/').match("file", ["a/b"]))
        for bad in ("付款 AND", "NOT", "付款 OR )", "(付款 AND 条款", "/[a-/", '""'):
            with self.assertRaises(ValueError):
                Expression(bad)

    def test_complete_expression_worker_and_highlights(self):
        for i in range(117):
            (self.directory / f'合同 {i}.txt').write_text("付款 500\n\n另一段\n\n验收", encoding="utf-8")
        (self.directory / '草稿.txt').write_text("付款", encoding='utf-8')
        self.run_index()
        index = Index(self.directory, self.data)
        results, _ = isolated(index, r"合同 AND /付款\s*\d+/ AND 验收 NOT 草稿", False, Event())
        self.assertEqual(len(results),117)
        self.assertTrue(all(r.highlights and r.keyword and r.cosine is None for r in results))
        self.assertEqual(len(isolated(index,"NOT 合同",False,Event())[0]),1)
        with self.assertRaises(ValueError):
            isolated(index, "[", True, Event())
        stop = Event()
        stop.set()
        with self.assertRaises(Cancelled):
            isolated(index, ".*", True, stop)
        with self.assertRaisesRegex(ValueError, "超时"):
            isolated(index, "(a+)+$", True, Event(), timeout=0)
        self.assertFalse(list(self.data.glob("find-query-*")))

    def test_preview_navigation_merges_keyword_and_vector_starts(self):
        from find_app.preview import Preview
        preview = Preview("甲乙丙丁戊", matches=((0, 1), (2, 3)), blocks=((2, 4), (4, 5)))
        self.assertEqual(preview.navigation_spans(), ((0, 1), (2, 3), (4, 5)))
        self.assertEqual(preview.block, (2, 4))
        self.assertEqual(Preview("").navigation_spans(), ())

    def test_full_preview_keyword_vector_and_expression_offsets(self):
        from find_app.preview import read_preview, locate
        source = "第一行\n" + "其他文字\n"*15000 + "  命中位置\n\n  后段正文\n最后一行"
        path = self.directory / "全文.txt"
        path.write_text(source, encoding="utf-8")
        index = Index(self.directory, self.data)
        item = Result(path.name, "命中位置\n后段正文", True, .9, True)
        keyword = read_preview(index, path, item, "命中", False, False, Event())
        self.assertEqual(keyword.text, source)
        self.assertEqual(keyword.matches[0][0], source.index("命中"))
        vector = read_preview(index, path, item, "其他文字", True, False, Event())
        self.assertEqual(vector.block, (source.index("命中位置"), source.index("后段正文")+4))
        self.assertEqual(len(vector.matches), 15000)
        regex = Result(path.name, "后段正文", True, None, True, highlights=((2, 4),))
        self.assertEqual(locate(source, regex, "/正文/", expression=True).matches[0][0], source.index("正文"))
        stop = Event()
        stop.set()
        with self.assertRaises(Cancelled):
            read_preview(index, path, item, "命中", False, False, stop)

    def test_preview_all_local_vector_hits_and_expression_positions(self):
        from struct import pack
        from contextlib import closing
        from find_app.preview import read_preview

        text = "付款 500\n\n其他章节\n\n付款 800\n\n付款 500"
        path = self.directory / "付款说明.txt"
        path.write_text(text, encoding="utf-8")
        self.run_index()
        index = Index(self.directory, self.data)
        with closing(index.connect()) as db, db:
            rows = db.execute("SELECT DISTINCT digest, body FROM passages").fetchall()
            db.executemany("INSERT INTO vectors VALUES (?, ?, ?)", [
                ("fixture", digest, pack("<ff", .91 if "付款" in body else .1, 0))
                for digest, body in rows])
        item = Result(path.name, "", True, .91, True, vector_context=("fixture", pack("<ff", 1, 0)))
        preview = read_preview(index, path, item, "付款", True, False, Event())
        self.assertEqual([text[a:b] for a, b in preview.blocks], ["付款 500", "付款 800", "付款 500"])
        self.assertEqual([text[a:b] for a, b in preview.matches], ["付款"]*3)
        expression = read_preview(index, path, item, r"^付款\s+\d+$", False, True, Event(), raw=True)
        self.assertEqual([text[a:b] for a, b in expression.matches], ["付款 500", "付款 800", "付款 500"])

    def test_full_preview_rerank_excerpt_and_missing_file(self):
        from find_app.preview import read_preview
        path = self.directory / "文档.txt"
        block = "段落开头" + "内容" * 11000 + "最佳片段"
        text = "标题\n" + block + "\n末尾"
        path.write_text(text, encoding="utf8")
        self.run_index()
        index = Index(self.directory, self.data)
        result = Result(path.name, "最佳片段", False, .9, False, block=block)
        preview = read_preview(index, path, result, "测试", True, False, Event())
        self.assertEqual(preview.block, (3, len(block)+3))
        path.unlink()
        saved = read_preview(index, path, result, "测试", True, False, Event())
        self.assertIn("索引", saved.notice)
        self.assertTrue(saved.text.endswith("末尾"))

    def test_word_lists_override_style_indents_without_shifting_hits(self):
        from docx import Document
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls
        from docx.shared import Pt
        from find_app.preview import read_preview

        doc = Document()
        doc.styles["List Paragraph"].paragraph_format.left_indent = Pt(36)
        numbering = doc.part.numbering_part.element
        for ident, kind, pattern, suffix in [(51, "chineseCountingThousand", "%1、", "nothing"),
                                              (52, "lowerLetter", "%1)", "space"),
                                              (53, "decimal", "%1.", "space")]:
            numbering.append(parse_xml(f"""<w:abstractNum {nsdecls('w')} w:abstractNumId="{ident}">
                <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="{kind}"/>
                <w:lvlText w:val="{pattern}"/><w:suff w:val="{suffix}"/>
                <w:pPr><w:ind w:left="0" w:firstLine="0"/></w:pPr></w:lvl></w:abstractNum>"""))
        for ident, template in ((51, 51), (52, 52), (53, 53), (54, 52)):
            numbering.append(parse_xml(f"""<w:num {nsdecls('w')} w:numId="{ident}">
                <w:abstractNumId w:val="{template}"/>
                <w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride></w:num>"""))
        for ident, text in [(51, "准备"), (52, "命中"), (52, "命中"), (51, "步骤"), (53, "标题"), (54, "命中")]:
            p = doc.add_paragraph(text, "List Paragraph")
            num = p._p.get_or_add_pPr().get_or_add_numPr()
            num.get_or_add_numId().val = ident
            if ident == 53:
                p.paragraph_format.left_indent = Pt(18)
                p.paragraph_format.first_line_indent = Pt(-18)
        path = self.directory / "自动编号.docx"
        doc.save(path)
        item = Result(path.name, "", True, None, False)
        index = Index(self.directory, self.data)
        preview = read_preview(index, path, item, "命中", False, False, Event())
        self.assertEqual(preview.text.splitlines(), ["一、准备", "a) 命中", "b) 命中", "二、步骤", "1. 标题", "a) 命中"])
        self.assertEqual([preview.text[a:b] for a, b in preview.matches], ["命中"] * 3)
        layouts = [b.layout for b in preview.formatting.blocks]
        self.assertEqual([layout.left for layout in layouts], [0, 0, 0, 0, 18, 0])
        self.assertEqual(layouts[4].first, -18)
        with patch.object(index, "preview_vectors", return_value=["准备\n命中\n命中"]):
            vector = read_preview(index, path, item, "查询", True, False, Event())
        start, end = vector.block
        self.assertEqual(vector.text[start:end], "准备\na) 命中\nb) 命中")

    def test_interval_weekly_and_resume(self):
        start = datetime(2026,12,21,9).timestamp()
        self.assertEqual(next_run(dict(kind="daily",time="09:00"),start),start+86400)
        self.assertEqual(next_run(dict(kind="weekly",time="09:00",days=[0]),start),start+7*86400)
        plan = dict(kind='interval', minutes=30, enabled=True, next=start, all=False,
                    paths=[str(self.directory), str(self.directory / "子目录")])
        schedule = Schedule(self.data)
        schedule.plans = [plan]
        self.assertEqual(schedule.paths(schedule.plans), [self.directory])
        schedule.save()
        schedule = Schedule(self.data)
        due = schedule.due(start+9010)
        self.assertEqual(len(due),1)
        schedule.finish(due,start+9010)
        self.assertEqual(schedule.plans[0]["next"], start+10800)
        self.assertEqual(schedule.due(start+9010), [])
        schedule.paused = True
        self.assertEqual(schedule.due(start+11000), [])
        for i in range(105):
            schedule.record([i, "local", "path", "ok"])
        self.assertEqual(len(Schedule(self.data).history),100)
        self.assertEqual(compact([Path("a/b"), Path("a"), Path("abc")]),[Path("a"), Path("abc")])

    def test_no_unapproved_background_upload_and_reuse(self):
        import numpy as np
        doc = self.directory / "文档.txt"
        doc.write_text("试验文字", encoding="utf-8")
        self.settings.api_key = "private-test"
        self.settings.profile = Profile(dimensions=2)
        with patch("find_app.schedule.EmbeddingClient") as api:
            self.run_index('schedule')
            self.assertEqual(len(self.entries),1)
            api.assert_not_called()
            self.settings.options["authorized"] = self.settings.profile.identity
            self.run_index('schedule')
            api.assert_not_called()
            self.settings.options["authorized"] = self.settings.authorization
            self.run_index('local')
            api.assert_not_called()
            client = api.return_value.__enter__.return_value
            client.embed.return_value = (np.array([[1,0]],dtype='<f4'), 4)
            self.run_index('schedule')
            self.run_index('schedule')
            self.assertEqual(client.embed.call_count,1)
            client.rerank.assert_not_called()
            self.settings.profile = Profile(model="other", dimensions=2)
            self.run_index('schedule')
            self.assertEqual(client.embed.call_count,1)
            self.assertNotIn("private-test",str(self.entries))
            self.assertNotIn("试验文字",str(self.entries))
            self.run_index('manual', confirm=lambda *args: True)
            self.assertEqual(client.embed.call_count,2)

    def test_inaccessible_path_and_deduplication(self):
        (self.directory/"file.txt").write_text("资料", encoding="utf-8")
        self.run_index(paths=[self.directory, self.directory/"子目录"])
        self.assertEqual(len(self.entries),1)
        index = Index(self.directory, self.data)
        self.directory.rename(self.root/"moved")
        self.assertTrue(self.run_index('schedule')[1])
        self.assertEqual(index.count(),1)

    def test_export_filtered_all_pages_and_pins(self):
        from openpyxl import load_workbook
        items = [Result(f"={i}.txt", '=SUM(A1)', True, .8, False) for i in range(120)]
        pin = self.root/"另外的文件.xlsx"
        pins = {pin: Result(str(pin), "", False, None, False), self.directory/items[0].path: items[0]}
        csvfile = self.root/"结果.csv"
        export(csvfile, self.directory, items, pins)
        self.assertTrue(csvfile.read_bytes().startswith(b'\xef\xbb\xbf'))
        with csvfile.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.reader(stream))
        self.assertEqual(len(rows),121)
        self.assertEqual(rows[1][0],"'=0.txt")
        self.assertEqual(rows[1][-1],"是")
        dest = csvfile.with_suffix('.xlsx')
        export(dest, self.directory, items, pins, True)
        book = load_workbook(dest)
        self.addCleanup(book.close)
        self.assertEqual(book.active.max_row,122)
        self.assertEqual(book.active["H2"].data_type,'s')
        self.assertTrue(book.active["B2"].hyperlink.target.startswith('file:'))
        self.assertEqual(book.active.freeze_panes,"A2")

    def test_shortcuts_and_options_roundtrip(self):
        validate(DEFAULTS)
        self.assertEqual(parse(DEFAULTS["mode"]), ("<Shift-Tab>", 4, 9))
        with self.assertRaises(ValueError):
            parse("Tab")
        self.assertEqual(parse('Ctrl+F1'),('<Control-F1>',2,112))
        self.assertEqual(parse('Ctrl+,'),('<Control-comma>',2,188))
        for keys in ({'a':'Ctrl+B','b':'Ctrl+B'}, {'a':'A'}, {'a':'Ctrl+X+Y'}):
            with self.assertRaises(ValueError):
                validate(keys)
        self.settings.options.update(keys=DEFAULTS, authorized="old")
        save_settings(self.data, self.settings)
        self.assertEqual(load_settings(self.data).options,self.settings.options)

    def test_user_mailbox(self):
        instance = Instance(self.data)
        self.addCleanup(instance.close)
        msg = dict(action="folder",folder=str(self.directory))
        instance.send(msg)
        self.assertEqual(list(instance.receive()),[msg])
        instance.send(dict(action='background'))
        instance.send(dict(action='quit'))
        self.assertEqual(list(instance.receive()),[])
