import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

import httpx
import numpy as np

from find_app import expressions
from find_app.documents import ChunkPolicy, document_chunks, sections
from find_app.embedding import (EmbeddingClient, EmbeddingError, Profile, RerankProfile,
                                Settings, load_settings, save_settings)
from find_app.index import Index, Progress, content_digest
from find_app.library import canonical


class Vectors:
    def __init__(self):
        self.calls = []

    def embed(self, texts, *args, **kwargs):
        self.calls.extend(texts)
        return np.array([[.6, .8] if "inside" in s else [1, 0] for s in texts], dtype="<f4"), len(texts)

    def rerank(self, query, docs):
        return [1.0] * len(docs)


class LibraryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "index"
        self.parent = Path(tmp.name) / "文档"
        self.child = self.parent / "Alpha"
        self.child.mkdir(parents=True)
        self.sample = self.child / "a.md"
        self.sample.write_bytes(b"inside\r\nsecond")
        self.other = self.parent / "Alpha2"
        self.other.mkdir()
        (self.other / "b.txt").write_bytes(b"outside")
        self.profile = Profile(dimensions=2)
        self.api = Vectors()
        self.stop = Event()
        self.events = []

    def idx(self, folder, explicit=False):
        index = Index(folder, self.data, explicit=explicit)
        self.addCleanup(setattr, index, "snapshot", None)
        return index

    def update(self, index):
        with closing(index.prepare(self.profile, self.stop, self.events.append)) as stage:
            return index.update(stage, self.profile, self.api, self.stop, self.events.append)

    def test_parent_first_ranges_and_progress(self):
        parent = self.idx(self.parent)
        self.update(parent)
        self.assertTrue(all(isinstance(e, Progress) for e in self.events))
        stats = [e for e in self.events if e.phase == "embed"]
        self.assertEqual([(e.done, e.total) for e in stats], [(0, 3), (3, 3)])
        child = self.idx(self.child)
        self.assertTrue(child.covered())
        self.assertEqual(child.count(), 1)
        self.assertEqual(child.browse()[0].path, "a.md")
        self.assertEqual(child.preview("a.md"), "inside\n\nsecond")
        self.assertEqual(child.search("outside", self.profile, None, print)[0], [])
        self.api.calls.clear()
        with patch.object(Index, "stage_file", side_effect=AssertionError()):
            self.assertEqual(self.update(child).completed, 0)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(parent.count(), 2)
        self.sample.write_bytes(b"changed\ninside")
        self.update(child)
        self.assertEqual(self.api.calls, ["changed"])
        self.assertEqual(parent.search("changed", self.profile, None, print)[0][0].path, str(Path("Alpha/a.md")))
        self.assertEqual(parent.folders()[1].lower(), "alpha2")

    def test_child_first_and_rule_inheritance(self):
        child = self.idx(self.child)
        self.update(child)
        parent = self.idx(self.parent)
        self.assertFalse(parent.covered())
        self.api.calls.clear()
        self.assertEqual(self.update(parent).completed, 1)
        self.assertEqual(self.api.calls, ["outside"])
        child.set_policy(ChunkPolicy(mode="paragraph", paragraphs=2))
        self.assertEqual(parent.affected(ChunkPolicy(mode="fixed", characters=3)), 2)
        self.update(parent)
        self.assertEqual(self.api.calls[-1], "inside\nsecond")
        parent.set_policy(ChunkPolicy(mode="fixed", characters=3))
        self.api.calls.clear()
        self.update(parent)
        self.assertCountEqual(self.api.calls, ["out", "sid", "e"])
        self.assertEqual(child.policy()[0].paragraphs, 2)
        child.set_policy(None)
        self.assertTrue(child.needs_rechunk())
        self.assertEqual(child.policy()[0].mode, "fixed")
        parent.remove_root(self.parent)
        self.assertEqual(parent.count(), 1)
        self.assertEqual(child.roots(), [self.child])
        self.assertTrue(child.has_vectors(self.profile))

    def test_semantic_range_before_threshold(self):
        self.sample.write_bytes(b"inside")
        self.update(self.idx(self.parent))
        child = self.idx(self.child)
        results, note = child.search("question", self.profile, self.api, lambda _: None)
        self.assertFalse(note)
        self.assertEqual([r.path for r in results], ["a.md"])
        self.assertAlmostEqual(results[0].cosine, .6)
        self.assertEqual(child.search("question", self.profile, None, print)[0], [])

    def test_removing_directory_vectors_preserves_keyword_and_shared_vectors(self):
        clone = self.other / "clone.md"
        clone.write_bytes(self.sample.read_bytes())
        parent = self.idx(self.parent)
        self.update(parent)
        child, other = self.idx(self.child), self.idx(self.other)
        self.assertEqual(dict(parent.vector_folders()), {self.parent: 3, self.child: 1, self.other: 2})
        self.assertEqual(parent.delete_directory_vectors([self.child]), 1)
        self.assertFalse(child.has_vectors(self.profile))
        self.assertTrue(other.has_vectors(self.profile))
        self.assertTrue(self.sample.is_file())
        self.assertEqual([result.path for result in child.search("inside", self.profile, None, print)[0]], ["a.md"])
        self.assertEqual(dict(parent.vector_folders()), {self.parent: 2, self.other: 2})
        with closing(child.prepare(self.profile, self.stop, self.events.append, restore_disabled=False)) as plan:
            child.update(plan, self.profile, self.api, self.stop, self.events.append)
        self.assertFalse(child.has_vectors(self.profile))
        self.api.calls.clear()
        self.update(child)
        self.assertTrue(child.has_vectors(self.profile))
        self.assertFalse(self.api.calls)

    def test_selected_subtrees_share_vector_recall_and_expression_scope(self):
        third = self.parent / "Beta"
        third.mkdir()
        (third / "c.txt").write_text("inside", encoding="utf-8")
        unrelated = self.parent / "Apex"
        unrelated.mkdir()
        (unrelated / "d.txt").write_text("outside", encoding="utf-8")
        self.sample.write_text("inside", encoding="utf-8")
        self.update(self.idx(self.parent))
        index = self.idx(self.child)
        directories = (self.child, third)
        expected = {self.sample, third / "c.txt"}
        self.api.calls.clear()
        results, _ = index.search("question", self.profile, self.api, lambda _: None, directories=directories)
        self.assertEqual({Path(item.path) for item in results if item.external and item.cosine is not None}, expected)
        self.assertEqual(self.api.calls, ["question"])
        results, _ = expressions.isolated(index, "NOT outside", False, self.stop, directories=directories)
        self.assertEqual({Path(item.path) for item in results if item.external}, expected)

    def test_legacy_hash_import_and_reopen(self):
        self.data.mkdir()
        key = hashlib.sha256(canonical(self.child).encode()).hexdigest()
        old = self.data / f"index-v1-{key}.sqlite"
        stat = self.sample.stat()
        with closing(sqlite3.connect(old)) as db, db:
            db.executescript("""
                CREATE TABLE files(id,path,modified,size,chunk_version);
                CREATE TABLE passages(id INTEGER PRIMARY KEY,file_id,digest,body);
                CREATE TABLE vectors(profile,digest,vector);
            """)
            db.execute("INSERT INTO files VALUES (1,'a.md',?,?,1)", (stat.st_mtime_ns, stat.st_size))
            for piece in ["inside", "second"]:
                digest = content_digest(piece)
                db.execute("INSERT INTO passages(file_id,digest,body) VALUES (1,?,?)", (digest, piece))
                db.execute("INSERT INTO vectors VALUES (?,?,?)",
                           (self.profile.identity, digest, np.array([1, 0], dtype="<f4").tobytes()))
        original = old.read_bytes()
        sibling = self.idx(self.other)
        self.update(sibling)
        child = self.idx(self.child)
        self.assertFalse(child.warnings)
        self.assertTrue(child.covered())
        self.assertEqual(child.count(), 1)
        self.assertEqual(self.update(child).completed, 0)
        self.assertEqual(self.api.calls, ["outside"])
        self.assertEqual(self.idx(self.child).count(), 1)
        self.assertEqual(original, old.read_bytes())

    def test_chunk_strategies(self):
        def split(value, mode, **kw):
            self.sample.write_bytes(value.encode())
            return list(document_chunks(self.sample, ChunkPolicy(mode=mode, **kw)))
        self.assertEqual(split("甲\n乙\n丙", "paragraph", paragraphs=2), ["甲\n乙", "丙"])
        self.assertEqual(split("甲乙🙂丙丁", "fixed", characters=3), ["甲乙🙂", "丙丁"])
        self.assertEqual(split("abcdefg", "window", window=4, overlap=1), ["abcd", "defg"])
        self.assertEqual(split("abcdefghi", "window", window=4, overlap=1), ["abcd", "defg", "ghi"])
        self.assertEqual(split("地址10.0.1.2。价格1.23元！Hello. Next?", "sentence", sentences=2),
                         ["地址10.0.1.2。\n价格1.23元！", "Hello.\nNext?"])
        self.assertEqual(split("# A\n正文\n## B\n第二节", "heading"), ["A\n正文", "A / B\n第二节"])
        self.assertEqual(split("标题\n===\n正文", "heading"), ["标题\n正文"])
        self.assertEqual(split("甲\n乙", "heading"), ["甲", "乙"])
        blocks = list(sections([(1,"A"), (0,"abcdefgh")], ChunkPolicy(mode="heading",maximum=5), lambda: None))
        self.assertEqual(blocks, ["A\nabc", "A\ndef", "A\ngh"])
        with self.assertRaises(ValueError):
            ChunkPolicy(window=30, overlap=30)
        self.assertEqual(ChunkPolicy().signature, ChunkPolicy(characters=93).signature)

    def test_legacy_and_custom_rerank_thresholds(self):
        self.data.mkdir()
        (self.data / "settings.json").write_text('{"rerank":{"model":"old"}}', encoding="utf-8")
        cfg = load_settings(self.data)
        self.assertEqual(cfg.rerank, RerankProfile(model="old", min_score=.5, relative_factor=.65))
        self.assertEqual(cfg.min_cosine, .45)
        self.assertEqual(cfg.vector_gap, .15)
        self.assertEqual(cfg.rerank.passage_limit("window"), 3)
        cfg.rerank = RerankProfile(model="old", min_score=.42, relative_factor=.76,
                                   passage_limits={"paragraph": 5, "window": 2})
        cfg.min_cosine = .28
        cfg.vector_gap = .25
        save_settings(self.data, cfg)
        self.assertEqual(load_settings(self.data), cfg)
        for invalid in (-.01, 1.01, float("inf"), float("nan"), True, "1"):
            with self.assertRaises(ValueError):
                Settings(min_cosine=invalid)
            with self.assertRaises(ValueError):
                Settings(vector_gap=invalid)
            for key in ("min_score", "relative_factor"):
                with self.assertRaises(ValueError):
                    RerankProfile(**{key: invalid})

    def test_settings_roundtrip_and_rerank_protocol(self):
        self.data.mkdir()
        cfg = RerankProfile("generic", "https://rerank.example/v2/rerank", "custom", False)
        settings = Settings(rerank=cfg, applications={".txt":"notepad"}, layout={"left":210})
        save_settings(self.data, settings)
        self.assertEqual(settings, load_settings(self.data))
        def transport(request):
            self.assertEqual(request.headers["authorization"], "Bearer separate")
            self.assertEqual(json.loads(request.content), dict(model="custom", query="hi",
                                                              documents=["test"], top_n=1))
            return httpx.Response(200, json={"results":[{"index":0, "relevance_score":0.72}]})
        with EmbeddingClient(self.profile, "private", cfg, "separate") as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(transport),
                                      headers={"Authorization":"Bearer private"})
            self.assertEqual(api.rerank("hi", ["test"]), [.72])
            api.rerank_profile = RerankProfile("generic", cfg.url, "test", True)
            with self.assertRaises(EmbeddingError):
                api.rerank("hi", ["test"])

    def test_word_heading_styles(self):
        from zipfile import ZipFile

        path = self.parent / "段落.docx"
        ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        with ZipFile(path, "w") as doc:
            doc.writestr("word/styles.xml", f'<w:styles xmlns:w="{ns}"><w:style w:styleId="s1">'
                         '<w:name w:val="标题 1"/></w:style></w:styles>')
            parts = []
            for style, text in [("s1","一"), ("Normal","第一部分"), ("Heading2","二"), ("Normal","第二部分")]:
                parts.append(f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>'
                             f'<w:r><w:t>{text}</w:t></w:r></w:p>')
            doc.writestr("word/document.xml", f'<w:document xmlns:w="{ns}"><w:body>'
                         + "".join(parts) + "</w:body></w:document>")
        self.assertEqual(list(document_chunks(path, ChunkPolicy(mode="heading"))),
                         ["一\n第一部分", "一 / 二\n第二部分"])

    def test_partial_cancel_reports_only_committed_batches(self):
        self.sample.write_bytes("\n".join(f"row{i}" for i in range(45)).encode())
        child = self.idx(self.child)
        def cancel(event):
            self.events.append(event)
            if event.phase == "embed" and event.done:
                self.stop.set()
        with closing(child.prepare(self.profile, self.stop, cancel)) as stage:
            update = child.update(stage, self.profile, self.api, self.stop, cancel)
        self.assertTrue(update.issue)
        self.assertEqual(update.pending+update.completed, 45)
        self.assertEqual(self.events[-1].done, update.completed)
        self.stop.clear()
        self.assertEqual(self.update(child).completed, update.pending)

    def test_new_model_and_new_key_do_not_mix_vectors(self):
        child = self.idx(self.child)
        self.update(child)
        self.profile = Profile(model="second", dimensions=2)
        self.assertFalse(child.has_vectors(self.profile))
        self.assertEqual(self.update(child).completed, 2)
        self.profile = Profile(dimensions=2)
        self.assertEqual(self.update(child).completed, 0)
        self.assertTrue(child.has_vectors(self.profile))

    def test_remove_parent_does_not_drop_child_vectors(self):
        parent = self.idx(self.parent)
        self.update(parent)
        child = self.idx(self.child, explicit=True)
        parent.remove_root(self.parent)
        self.assertEqual(child.count(), 1)
        self.assertEqual(self.update(child).completed, 0)
        self.assertEqual(child.roots(), [self.child])

    def test_broken_legacy_keeps_original_and_rolls_back(self):
        self.data.mkdir()
        key = hashlib.sha256(canonical(self.child).encode()).hexdigest()
        path = self.data / f"index-v1-{key}.sqlite"
        path.write_bytes(b"not a database")
        idx = self.idx(self.child)
        self.assertTrue(idx.warnings)
        self.assertEqual(idx.count(), 0)
        self.assertEqual(path.read_bytes(), b"not a database")
