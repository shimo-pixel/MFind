import codecs
import json
import tempfile
import unittest
import weakref
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import httpx
import numpy as np

from find_app.documents import ChunkPolicy, chunks, extract
from find_app.embedding import (Cancelled, EmbeddingClient, EmbeddingError, Profile, RerankProfile,
                                Settings, rerank_excerpt, rerank_excerpts)
from find_app.index import Index, VectorSnapshot, content_digest
from find_app.ranking import Match, Result, aggregate, semantic_weight


class StubVectors:
    def __init__(self):
        self.calls = []
        self.fail_queries = False

    def rerank(self, query, documents):
        return [1.0] * len(documents)

    def embed(self, texts, *args, **kwargs):
        if self.fail_queries and kwargs.get("attempts") == 1:
            raise EmbeddingError("模拟断网")
        self.calls.extend(texts)
        vectors = [
            [1, 0] if ("recover" in text.lower() or "恢复" in text) else [0, 1]
            for text in texts
        ]
        return np.array(vectors, dtype="<f4"), len(texts)


class FindTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.documents = base / "文档"
        self.documents.mkdir()
        self.data = base / "settings"
        self.data.mkdir()
        self.index = Index(self.documents, self.data)
        self.addCleanup(self.release_snapshot, self.index)
        self.profile = Profile(dimensions=2)
        self.stop = Event()

    def write(self, relative, value):
        path = self.documents / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        return path

    def prepare(self):
        prepared = self.index.prepare(self.profile, self.stop, lambda _: None)
        self.addCleanup(prepared.close)
        return prepared

    def update(self, api=None):
        return self.index.update(self.prepare(), self.profile, api, self.stop, lambda _: None)

    def search(self, query, api=None):
        return self.index.search(query, self.profile, api, lambda _: None)

    @staticmethod
    def release_snapshot(index):
        index.snapshot = None
        index.snapshot_key = None

    def test_vector_file_reused_after_restart_and_rebuilt_from_sqlite(self):
        self.write("数据库.txt", "Recover access by changing the administrator password.")
        api = StubVectors()
        self.assertEqual(self.update(api).tokens, 1)
        (vector_file,) = self.index.vector_directory.glob("*.npy")

        reopened = Index(self.documents, self.data)
        self.addCleanup(self.release_snapshot, reopened)
        with patch.object(reopened, "build_snapshot", side_effect=AssertionError("unexpected rebuild")):
            results, note = reopened.search("怎么恢复权限", self.profile, api, lambda _: None)
        self.assertEqual(results[0].path, "数据库.txt")
        self.assertFalse(note)
        self.assertEqual(api.calls, [
            "Recover access by changing the administrator password.", "怎么恢复权限",
        ])

        self.release_snapshot(self.index)
        self.release_snapshot(reopened)
        vector_file.write_bytes(b"truncated file")
        results, note = reopened.search("怎么恢复权限", self.profile, api, lambda _: None)
        self.assertEqual(results[0].path, "数据库.txt")
        self.assertFalse(note)
        self.assertEqual(len(api.calls), 2)
        self.assertGreater(vector_file.stat().st_size, len(b"truncated file"))

    def test_new_index_revision_replaces_matrix_and_clears_deleted_results(self):
        old = self.write("旧文档.txt", "Recover administrator access.")
        api = StubVectors()
        self.update(api)
        (previous,) = self.index.vector_directory.glob("*.npy")
        old.unlink()
        self.write("新文档.txt", "讨论季度财务预算与采购计划。")
        self.assertEqual(self.update(api).tokens, 1)
        (current,) = self.index.vector_directory.glob("*.npy")
        self.assertNotEqual(previous, current)
        results, note = self.search("怎么恢复权限", api)
        self.assertFalse(note)
        self.assertEqual(results, [])
        results, note = self.search("财务预算", api)
        self.assertEqual([result.path for result in results], ["新文档.txt"])

    def test_hybrid_cross_language_exact_code_cache_and_dedup(self):
        self.write("运维/同名.md", "Recover access to your database by changing the administrator password.")
        self.write("日志/同名.md", "日志显示 ERR_CONNECTION_REFUSED，检查端口。")
        self.write("副本.md", "日志显示 ERR_CONNECTION_REFUSED，检查端口。")
        api = StubVectors()
        update = self.update(api)
        self.assertEqual((update.indexed, update.tokens, update.pending), (3, 2, 0))
        results, note = self.search("怎么恢复数据库访问权限", api)
        self.assertEqual(results[0].path, str(Path("运维/同名.md")))
        self.assertFalse(note)
        self.search("怎么恢复数据库访问权限", api)
        self.assertEqual(len(api.calls), 3)
        results, _ = self.search("ERR_CONNECTION_REFUSED", api)
        self.assertIn(results[0].path, {"副本.md", str(Path("日志/同名.md"))})
        self.assertEqual(len(results), len({result.path for result in results}))

    def test_sources_and_low_scoring_lexical_noise(self):
        self.write("手册.txt", "Recover a forgotten password")
        self.write("预算.txt", "数据库年度采购清单")
        self.write("恢复.txt", "Recover access")
        api = StubVectors()
        self.update(api)
        results, _ = self.search("如何恢复数据库密码", api)
        self.assertEqual({item.path for item in results}, {"手册.txt", "恢复.txt"})
        self.assertTrue(all(item.source == "向量" for item in results))
        results, _ = self.search("恢复", api)
        self.assertEqual(results[0].source, "关键词 + 向量")
        self.assertAlmostEqual(results[0].cosine, 1)
        results, _ = self.search("数据库", None)
        self.assertEqual(results[0].source, "关键词")
        self.assertIsNone(results[0].cosine)

    def test_precise_rerank_filters_caches_and_falls_back(self):
        for number in range(33):
            self.write(f"file{number:02}.txt", f"食材清单 {number}")
        api = StubVectors()
        self.update(api)
        api.rerank = Mock(return_value=[0.65, 0.99, 0.50] + [0.05] * 27)
        interim = []
        def precise():
            return self.index.search("晚饭", self.profile, api, lambda _: None,
                                     refining=interim.append)

        results, note = precise()
        self.assertFalse(note)
        fast = interim[0]
        self.assertEqual(len(fast), 33)
        self.assertEqual([item.path for item in results], [fast[1].path, fast[0].path])
        self.assertEqual([item.rerank_score for item in results], [0.99, 0.65])
        self.assertEqual(precise()[0], results)
        api.rerank.assert_called_once_with("晚饭", [item.text for item in fast[:30]])
        self.write("file00.txt", "换了新菜单")
        self.update(api)
        mapped_snapshot = weakref.ref(self.index.snapshot)
        api.rerank.side_effect = EmbeddingError("测试限流")
        fallback, note = precise()
        self.assertEqual(fallback, interim[-1])
        self.assertIn("精排暂不可用", note)
        self.assertIn("测试限流", note)
        # Windows cannot remove the test directory while its .npy file is mapped.
        self.release_snapshot(self.index)
        self.assertIsNone(mapped_snapshot())

    def test_configured_rerank_candidate_count_applies_to_recall(self):
        for number in range(105):
            self.write(f"{number:03}.txt", f"{number:03} " + "中文资料" * 20)
        api = StubVectors()
        api.rerank_profile = RerankProfile(candidate_count=101)
        self.update(api)
        api.rerank = Mock(side_effect=lambda query, documents: [0.9] * len(documents))
        results, note = self.search("晚饭", api)
        self.assertFalse(note)
        self.assertEqual(len(results), 101)
        submitted = api.rerank.call_args.args[1]
        self.assertEqual(len(submitted), 101)

    def test_minimum_cosine_changes_recall_with_existing_vectors(self):
        path = self.write("chapter.txt", "隐藏在章节中的对话")
        api = StubVectors()

        def embed(texts, *args, **kwargs):
            api.calls.extend(texts)
            return np.array([[1, 0] if text == "口语转述" else [.29, np.sqrt(1-.29**2)]
                             for text in texts], dtype="<f4"), len(texts)

        api.embed = embed
        self.update(api)
        self.assertEqual(self.search("口语转述", api)[0], [])
        results, note = self.index.search("口语转述", self.profile, api, lambda _: None, min_cosine=.28)
        self.assertEqual(note, "")
        self.assertEqual([item.path for item in results], [path.name])
        self.assertAlmostEqual(results[0].cosine, .29)
        self.assertEqual(self.index.preview_vectors(path, results[0], self.stop), ("隐藏在章节中的对话",))
        self.assertEqual(api.calls.count("口语转述"), 1)

    def test_vector_gap_changes_recall_and_preview_using_same_index(self):
        best = self.write("best.txt", "较高分的内容\n另一个可预览的片段")
        chapter = self.write("chapter.txt", "较低分的章节")
        api = StubVectors()
        scores = {"测试查询": 1, "较高分的内容": .79, "另一个可预览的片段": .61, "较低分的章节": .58}

        def embed(texts, *args, **kwargs):
            api.calls.extend(texts)
            return np.array([[scores[t], np.sqrt(1 - scores[t]**2)] for t in texts], dtype="<f4"), len(texts)

        api.embed = embed
        def search(**params):
            return self.index.search("测试查询", self.profile, api, lambda _: None, precise=False, **params)[0]

        self.update(api)
        strict = search()
        self.assertEqual([hit.path for hit in strict], [best.name])
        self.assertEqual(self.index.preview_vectors(best, strict[0], self.stop), ("较高分的内容",))
        broad = search(vector_gap=.25)
        self.assertEqual([hit.path for hit in broad], [best.name, chapter.name])
        self.assertEqual(self.index.preview_vectors(best, broad[0], self.stop),
                         ("较高分的内容", "另一个可预览的片段"))
        self.assertEqual(api.calls.count("测试查询"), 1)

    def test_rerank_passage_limits_follow_each_indexed_chunk_mode(self):
        # Use dissimilar paragraphs so duplicate removal cannot collapse the fixture.
        paragraphs = [ch * 20 for ch in "abcdefgh"]
        self.write("paragraph.txt", "\n".join(paragraphs))
        self.write("sentence/chapter.txt", "雷电奔涌。霞光绚丽。清泉流淌。")
        whole = self.write("whole/story.txt", "全文的第一行。\n全文的第二行。")
        for subfolder, mode in (("sentence", "sentence"), ("whole", "whole")):
            Index(self.documents / subfolder, self.data).set_policy(ChunkPolicy(mode=mode, sentences=1))
        api = StubVectors()
        api.embed_whole = lambda text, stop: api.embed([text])
        api.rerank_profile = RerankProfile(passage_limits={"paragraph": 7, "sentence": 1})
        api.rerank = Mock(side_effect=lambda query, documents, **kwargs: [.9] * len(documents))
        self.update(api)
        results, note = self.search("测试", api)
        self.assertEqual(len(results), 3)
        self.assertFalse(note)
        call = api.rerank.call_args
        sent = call.args[1]
        self.assertEqual(sum(text in sent for text in paragraphs), 7)
        self.assertEqual(sum(text in sent for text in ("雷电奔涌。", "霞光绚丽。", "清泉流淌。")), 1)
        self.assertEqual([sent[position] for position in call.kwargs["full_documents"]],
                         [whole.read_bytes().decode("utf-8")])

    def test_thresholds_are_inclusive_and_reuse_raw_scores(self):
        api = StubVectors()
        api.rerank = Mock(return_value=[0.9, 0.585, 0.58499, 0.50, 0.49])
        rows = [Result(str(i), str(i), False, 0.75, False) for i in range(5)]
        def scores(query="相关内容"):
            return [item.rerank_score for item in self.index.rerank(api, ("id", query), rows)]
        self.assertEqual(scores(), [0.9, 0.585])
        api.rerank_profile = RerankProfile(relative_factor=0)
        self.assertEqual(scores(), [0.9, 0.585, 0.58499, 0.50])
        api.rerank_profile = RerankProfile(min_score=.95)
        self.assertEqual(scores(), [])
        self.assertEqual(api.rerank.call_count, 1)
        api.rerank_profile = RerankProfile()
        api.rerank.return_value = [.49] * 5
        self.assertEqual(scores("全部低分"), [])
        api.rerank_profile = RerankProfile(model="different")
        self.assertEqual(scores(), [])
        self.assertEqual(api.rerank.call_count, 3)

    def test_passages_best_preview_dedup_and_cache(self):
        self.write("a.txt", "鸟类迁徙\n鸟类迁徙\n松鼠爱吃坚果\n猫咪的习惯\n第四段不会提交")
        self.write("b.txt", "松鼠爱吃坚果")
        api = StubVectors()
        self.update(api)
        api.rerank = Mock(side_effect=lambda q, docs: [.91 if "松鼠" in d else .1 for d in docs])
        results, note = self.search("晚饭", api)
        self.assertFalse(note)
        self.assertEqual(api.rerank.call_args.args[1], ["鸟类迁徙", "松鼠爱吃坚果", "猫咪的习惯"])
        self.assertEqual({r.path for r in results}, {"a.txt", "b.txt"})
        self.assertTrue(all(r.text == "松鼠爱吃坚果" and r.rerank_score == .91 for r in results))
        self.write("a.txt", "鸟类迁徙\n松鼠爱吃坚果\n全新第三段")
        self.update(api)
        self.search("晚饭", api)
        self.assertEqual(api.rerank.call_count, 2)

    def test_exact_results_outside_top_30_and_document_budget(self):
        api = StubVectors()
        rows = [Result(str(i), str(i), True, .8, i in (0, 30)) for i in range(32)]
        evidence = {r.path: [r.path + letter for letter in "甲乙丙丁"] for r in rows}
        api.rerank = Mock(return_value=[.01] * 90)
        found = self.index.rerank(api, ("id", "查询"), rows, evidence)
        self.assertEqual(len(api.rerank.call_args.args[1]), 90)
        self.assertEqual([(r.path, r.rerank_score) for r in found], [("0", .01), ("30", None)])

    def test_filename_and_secondary_literal_survive_low_scores(self):
        self.write("春游计划.txt", "出行事项")
        self.write("资料.txt", "春游记录和工作计划\n这里包含春游计划的详细内容")
        api = StubVectors()
        self.update(api)
        api.rerank = Mock(side_effect=lambda q, docs: [.01] * len(docs))
        found, _ = self.search("春游计划", api)
        self.assertEqual({item.path for item in found if item.exact}, {"春游计划.txt", "资料.txt"})

    def test_exact_keyword_survives_semantic_threshold_and_reranking(self):
        self.write("a.txt", "Recover from ERR_502")
        self.write("b.txt", "故障排查")
        api = StubVectors()
        self.update(api)
        api.rerank = Mock(return_value=[0.01, 0.96])
        results, _ = self.index.search("ERR_502", self.profile, api, lambda _: None, precise=True)
        sources = {hit.path: hit.source for hit in results}
        self.assertEqual(sources, {"a.txt": "关键词", "b.txt": "向量"})

    def test_dynamic_threshold_and_distinct_passage_weight(self):
        data = np.empty(4, dtype=VectorSnapshot.dtype(2))
        data["file"] = [1, 2, 3, 4]
        data["passage"] = [11, 12, 13, 14]
        data["vector"][:, 0] = [0.91, 0.79, 0.62, 0.20]
        data["vector"][:, 1] = np.sqrt(1 - data["vector"][:, 0] ** 2)
        hits = VectorSnapshot(data).candidates(np.array([1, 0]), 100)
        self.assertEqual(list(hits), [1, 2])
        bodies = {1: ("a", "here is the same text"), 2: ("a", "here is the same text"),
                  3: ("a", "this passage is different")}
        score = aggregate([Match(1, 0.9), Match(2, 0.9), Match(3, 0.5)], bodies)
        self.assertAlmostEqual(score, 0.8 * 0.9 + 0.2 * 0.7)
        self.assertEqual(semantic_weight("10.0.0.1"), 0.05)
        self.assertEqual(semantic_weight("err_bad_connection"), 0.1)
        self.assertEqual(semantic_weight("如何找到出差申请表"), 0.85)

    def test_incremental_update_cancel_and_keyword_fallback(self):
        path = self.write("旧.txt", "原始会议纪要 开会时间")
        self.write("空.pdf", "")
        self.write("新增.txt", "会议时间改到了周五")
        prepared = self.prepare()
        self.assertGreaterEqual(prepared.skipped, 1)
        self.stop.set()
        with self.assertRaises(Cancelled):
            self.index.update(prepared, self.profile, None, self.stop, lambda _: None)
        self.assertEqual(self.index.count(), 0)
        self.stop.clear()
        api = StubVectors()
        self.update(api)
        api.fail_queries = True
        results, note = self.search("会议时间", api)
        self.assertEqual(results[0].path, "新增.txt")
        self.assertIn("模拟断网", note)
        path.unlink()
        self.write("新增.txt", "开发排期已经调整")
        self.assertEqual(self.update(api).tokens, 1)
        self.assertEqual(self.search("原始会议纪要")[0], [])
        self.assertEqual(self.search("开发排期")[0][0].path, "新增.txt")

    def test_partial_vector_failure_is_resumable(self):
        for i in range(20):
            self.write(f"{i:02}.txt", f"文档正文 {i:02}")
        prepared = self.prepare()

        class Partial(StubVectors):
            def embed(self, texts, *args, **kwargs):
                if any("正文 12" in text for text in texts):
                    raise EmbeddingError("模拟限流")
                return super().embed(texts, *args, **kwargs)

        first = self.index.update(prepared, self.profile, Partial(), self.stop, lambda _: None)
        self.assertEqual((first.indexed, first.pending, first.tokens, first.failed), (20, 10, 10, 10))
        self.assertEqual(self.prepare().pending, 10)
        self.assertEqual(self.update(StubVectors()).tokens, 10)

    def test_extraction_and_paragraph_boundaries(self):
        sample = self.documents / "本地日志.txt"
        sample.write_bytes("中文内容".encode("gb18030"))
        self.assertEqual(list(extract(sample)), ["中文内容"])
        sample.write_bytes(codecs.BOM_UTF16_BE + "中文内容".encode("utf-16-be"))
        self.assertEqual(list(extract(sample)), ["中文内容"])
        long = "甲" * 790 + "唯一标记" + "乙" * 300
        blocks = list(chunks(["  第一段。还有一句！\r\n\n第二段\r   ", long, "第三段\x00"]))
        self.assertEqual(blocks, ["第一段。还有一句！", "第二段", long, "第三段"])
        html = self.write("介绍.html", "<p>第一段\n有<b>加粗</b></p><p>第二段</p>")
        self.assertEqual(list(chunks(extract(html))), ["第一段 有加粗", "第二段"])

    def test_legacy_index_upgrade_is_deferred_and_incremental(self):
        # Keep the Windows input identical on every test host. The old chunker
        # normalized line endings before storing the whole short document.
        (self.documents / "项目.txt").write_bytes("首段内容\r\n末段内容".encode("utf-8"))
        self.write("单段.txt", "首段内容")
        api = StubVectors()

        def legacy_chunks(parts, checkpoint):
            for part in parts:
                checkpoint()
                yield part.replace("\r\n", "\n").replace("\r", "\n")

        with patch("find_app.documents.chunks", side_effect=legacy_chunks):
            self.update(api)
        with closing(self.index.connect()) as db, db:
            db.execute("ALTER TABLE files DROP COLUMN chunk_version")
        api.calls.clear()
        self.index = Index(self.documents, self.data)
        self.addCleanup(self.release_snapshot, self.index)
        self.assertTrue(self.index.needs_rechunk())
        self.assertEqual(self.search("末段内容")[0][0].text, "首段内容\n末段内容")
        stage = self.prepare()
        self.assertEqual(stage.pending, 1)
        stage.close()
        self.assertEqual(self.search("末段内容")[0][0].text, "首段内容\n末段内容")
        self.update(api)
        self.assertFalse(self.index.needs_rechunk())
        self.assertEqual(api.calls, ["末段内容"])
        self.assertEqual(self.search("末段内容")[0][0].text, "末段内容")
        with patch.object(Index, "stage_file", side_effect=AssertionError("unnecessary refresh")):
            prepared = self.prepare()
            self.assertEqual((prepared.skipped, prepared.pending, prepared.files), (0, 0, 2))

    def test_long_paragraph_batched_on_wire_only(self):
        paragraph = "甲乙🙂" * 8100 + "目标关键词"
        sent = []

        def respond(request):
            batch = json.loads(request.content)["input"]
            self.assertLessEqual(len(batch), 10)
            self.assertTrue(all(0 < len(text.encode()) <= 7600 for text in batch))
            sent.extend(batch)
            return httpx.Response(200, json={
                "data": [{"index": i, "embedding": [1, 0] if text == "短段" else [0, 1]}
                         for i, text in enumerate(batch)],
                "usage": {"total_tokens": len(batch)},
            })

        with EmbeddingClient(self.profile, "test-only") as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            vectors, usage = api.embed(["短段", paragraph])
        self.assertGreater(usage, 10)
        self.assertEqual(usage, len(sent))
        self.assertEqual("".join(sent), "短段" + paragraph)
        np.testing.assert_array_equal(vectors, [[1, 0], [0, 1]])
        excerpt = rerank_excerpt(paragraph, "目标关键词")
        self.assertIn("目标关键词", excerpt)
        self.assertLessEqual(len(excerpt.encode()), 3800)

    def test_rerank_reaches_late_evidence_in_whole_file_chunks(self):
        evidence = "张绣见曹操留宿，遂引兵夜袭。"
        whole = "营中点将，各军依令而行。" * 450 + evidence + "诸将领命退下。" * 250
        excerpts = list(rerank_excerpts(whole, "曹操为何遭张绣夜袭", 3))
        self.assertIn(evidence, excerpts[0])
        self.assertEqual(len(excerpts), 3)
        self.assertTrue(all(len(excerpt.encode()) <= 3800 for excerpt in excerpts))

    def test_whole_file_sends_full_text_once_and_keeps_other_successful_vectors(self):
        self.index.set_policy(ChunkPolicy(mode="whole"))
        accepted = "短于模型上限" * 1800
        rejected = "超过模型上限" * 2200
        self.write("a.txt", accepted)
        bad = self.write("b.txt", rejected)
        copy = self.write("c.txt", rejected)
        submitted = []

        def respond(request):
            texts = json.loads(request.content)["input"]
            self.assertEqual(len(texts), 1)
            submitted.append(texts[0])
            if texts[0] == rejected:
                return httpx.Response(400, json={"code": "InvalidParameter",
                                               "message": "Range of input length should be [1, 8192]"})
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0, 1]}]})

        with EmbeddingClient(self.profile, "test") as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            result = self.update(api)
        self.assertCountEqual(submitted, [accepted, rejected])
        self.assertEqual((result.completed, result.failed, result.pending), (1, 1, 1))
        paths, reason = result.oversized[0]
        self.assertCountEqual(map(Path, paths), [bad, copy])
        self.assertIn("拒绝超长输入", reason)
        self.assertEqual(self.index.preview("b.txt"), rejected)

    def test_legacy_whole_vector_is_not_reused_for_direct_embedding(self):
        text = "章节正文" * 1500
        self.write("chapter.txt", text)
        self.index.set_policy(ChunkPolicy(mode="whole"))
        self.update()
        with closing(self.index.connect()) as db, db:
            db.execute("UPDATE files SET signature='whole'")
            db.execute("UPDATE passages SET digest=?", (content_digest(text),))
            db.execute("DELETE FROM metadata WHERE key='whole-direct-v1'")
            db.execute("INSERT INTO vectors VALUES (?,?,?)",
                       (self.profile.identity, content_digest(text), np.array([0, 1], dtype="<f4").tobytes()))
        reopened = Index(self.documents, self.data)
        self.assertFalse(reopened.has_vectors(self.profile))
        self.assertTrue(reopened.needs_rechunk())
        with closing(reopened.prepare(self.profile, self.stop, lambda _: None)) as prepared:
            self.assertEqual((prepared.pending, prepared.reused), (1, 0))

    def test_whole_file_rerank_sends_full_text_and_reports_rejected_batch(self):
        whole = "开头。" + "全文证据" * 550 + "最后一段。"
        normal = "普通段落" * 600
        path = self.write("whole/故事.txt", whole)
        self.write("普通.txt", normal)
        whole_index = Index(path.parent, self.data)
        whole_index.set_policy(ChunkPolicy(mode="whole"))
        rerank_inputs = []
        reject = False

        def respond(request):
            body = json.loads(request.content)
            if request.url.path.endswith("/embeddings"):
                return httpx.Response(200, json={"data": [
                    {"index": i, "embedding": [0, 1]} for i, _ in enumerate(body["input"])
                ]})
            documents = body["input"]["documents"]
            rerank_inputs.extend(documents)
            if reject:
                return httpx.Response(400, json={"code": "InvalidParameter", "message": "Document too long"})
            return httpx.Response(200, json={"output": {"results": [
                {"index": i, "relevance_score": 0.9} for i, _ in enumerate(documents)
            ]}})

        with EmbeddingClient(self.profile, "test") as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            self.update(api)
            results, note = self.search("讲了什么", api)
            self.assertEqual(note, "")
            self.assertEqual(len(results), 2)
            self.assertEqual(rerank_inputs.count(whole), 1)
            self.assertTrue(any("普通段落" in part for part in rerank_inputs))
            self.assertTrue(all(len(part.encode("utf-8")) <= 3800 for part in rerank_inputs if part != whole))

            reject = True
            rerank_inputs.clear()
            errors = []
            results, note = self.index.search("情节是什么", self.profile, api, lambda _: None,
                                              report_error=errors.append)
            self.assertEqual(rerank_inputs.count(whole), 1)
            self.assertEqual(len(results), 2)
            self.assertTrue(all(item.rerank_score is None for item in results))
            self.assertIn("已按综合相关度排序", note)
            self.assertIn("超过模型输入上限", errors[0])
            self.assertIn(str(path.relative_to(self.documents)), errors[0])

    def test_spreadsheet_uses_cells_beyond_incorrect_declared_range(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "项目进度"
        sheet["A1"] = "任务"
        sheet["C3"] = "月末验收"
        path = self.documents / "任务.xlsx"
        book.save(path)
        self.update()
        self.assertEqual(self.search("月末验收")[0][0].path, "任务.xlsx")


class ApiTest(unittest.TestCase):
    def test_rerank_service_protocol_and_invalid_response(self):
        def respond(request):
            self.assertEqual(request.url.path, "/api/v1/services/rerank/text-rerank/text-rerank")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "qwen3-rerank")
            self.assertEqual(payload["input"], {"query": "问题", "documents": ["段落甲", "段落乙"]})
            return httpx.Response(200, json={"output": {"results": [
                {"index": 1, "relevance_score": 0.95}, {"index": 0, "relevance_score": 0.32},
            ]}})

        with EmbeddingClient(Profile(), "test-only") as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            self.assertEqual(api.rerank("问题", ["段落甲", "段落乙"]), [0.32, 0.95])
            with patch.object(api.client, "post", return_value=httpx.Response(
                200, json={"output": {"results": [{"index": 0, "relevance_score": -1}]}}
            )):
                with self.assertRaises(EmbeddingError):
                    api.rerank("问题", ["段落甲"])

    def test_long_rerank_batches_restore_original_order(self):
        batches = []
        def respond(request):
            payload = json.loads(request.content)
            docs = payload["input"]["documents"]
            query = payload["input"]["query"]
            self.assertLessEqual(sum(len((query + d).encode()) for d in docs), 116000)
            self.assertEqual(payload["parameters"]["top_n"], len(docs))
            batches.append(len(docs))
            results = [{"index": i, "relevance_score": int(d[:2]) / 100}
                       for i, d in enumerate(docs)]
            return httpx.Response(200, json={"output": {"results": results[::-1]}})
        with EmbeddingClient(Profile(), "test") as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            docs = [f"{i:02}" + "字" * 1150 for i in range(90)]
            self.assertEqual(api.rerank("问题" * 60, docs), [i / 100 for i in range(90)])
        self.assertGreater(len(batches), 1)

    def test_rerank_provider_limit_error_identifies_the_setting(self):
        with EmbeddingClient(Profile(), "test", RerankProfile(candidate_count=60)) as api:
            api.client.close()
            def respond(request):
                body = json.loads(request.content)
                self.assertEqual(len(body["input"]["documents"][0].encode()), 3798)
                return httpx.Response(400, json={"code": "InvalidParameter",
                                               "message": "Document token count exceeds 4000 tokens"})
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            with self.assertRaisesRegex(EmbeddingError, "超过模型输入上限") as error:
                api.rerank("问题", ["汉" * 1900])
            self.assertIn("3,798 字节", str(error.exception))
            self.assertIn("候选文件数", str(error.exception))

    def test_compatible_api_checks_order_and_normalizes(self):
        self.assertEqual(Settings().api_key, "")

        def respond(request):
            self.assertEqual(request.url.path, "/compatible-mode/v1/embeddings")
            self.assertEqual(request.headers["Authorization"], "Bearer test-only")
            return httpx.Response(200, json={
                "data": [{"index": 1, "embedding": [0, 4]}, {"index": 0, "embedding": [3, 0]}],
                "usage": {"total_tokens": 9},
            })

        with EmbeddingClient(Profile(dimensions=2), "test-only") as api:
            api.client.close()
            api.client = httpx.Client(
                transport=httpx.MockTransport(respond), headers={"Authorization": "Bearer test-only"}
            )
            vectors, usage = api.embed(["一个", "two"])
            np.testing.assert_array_equal(vectors, [[1, 0], [0, 1]])
            self.assertEqual(usage, 9)

    def test_rejects_wrong_dimensions(self):
        with EmbeddingClient(Profile(dimensions=2), "") as api:
            with self.assertRaises(EmbeddingError):
                api.decode(httpx.Response(200, json={
                    "data": [{"index": 0, "embedding": [3]}],
                }), 1)


if __name__ == "__main__":
    unittest.main()
