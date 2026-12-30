import hashlib
import os
import re
import sqlite3
import stat
import struct
import tempfile
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from pathlib import Path
from uuid import uuid4

import numpy as np

from .media import ImageInput, is_image, decode, digest
from .documents import (CHUNK_VERSION, HAN, PDF_CHUNK_VERSION, SUPPORTED, WHOLE_SIGNATURE,
                        DocumentError, document_chunks)
from .library import (CATALOG, Library, add_passages, canonical, collect_vectors, effective,
                      scope_filter, subtree_ranges)
from .embedding import (Cancelled, EmbeddingError, EmbeddingLengthError, RerankLengthError,
                        RerankProfile, rerank_excerpts)
from .ranking import (CANDIDATES, MAX_GAP, MIN_COSINE, PASSAGE_CANDIDATES,
                      Match, distinct_passages, fuse, search_terms)


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
    parent TEXT NOT NULL, signature TEXT NOT NULL,
    modified INTEGER NOT NULL, size INTEGER NOT NULL,
    chunk_version INTEGER NOT NULL DEFAULT 0,
    vector_disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS passages (
    id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    digest BLOB NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS passages_file ON passages(file_id);
CREATE INDEX IF NOT EXISTS passages_digest ON passages(digest);
CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
    title, body, tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS passages_delete AFTER DELETE ON passages BEGIN
    DELETE FROM terms WHERE rowid=old.id;
END;
CREATE TABLE IF NOT EXISTS vectors (
    profile TEXT NOT NULL, digest BLOB NOT NULL, vector BLOB NOT NULL,
    PRIMARY KEY(profile, digest)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
"""


def content_digest(text, *, whole=False):
    digest = hashlib.sha256(b"whole:direct-v1\0" if whole else b"")
    digest.update(text.encode("utf-8"))
    return digest.digest()


def check_cancel(stop):
    if stop.is_set():
        raise Cancelled()


@dataclass(frozen=True)
class Progress:
    phase: str
    message: str
    done: int = 0
    total: int = 0
    reused: int = 0
    seconds: float = 0


@dataclass
class Prepared:
    stage: sqlite3.Connection
    scope: tuple = ()
    profile: str = ""
    files: int = 0
    added: int = 0
    changed: int = 0
    skipped: int = 0
    reused: int = 0
    characters: int = 0
    pending: int = 0
    images: int = 0
    image_signature: str = ""
    issues: list = field(default_factory=list)
    restore_disabled: bool = True
    disabled: int = 0

    def skip(self, path, reason):
        self.skipped += 1
        if len(self.issues) < 250:
            self.issues.append((str(path), reason))

    def close(self):
        self.stage.close()


@dataclass
class Update:
    indexed: int
    pending: int
    tokens: int
    usage_missing: bool
    issue: str = ""
    completed: int = 0
    failed: int = 0
    oversized: tuple = ()


class VectorSnapshot:
    @staticmethod
    def dtype(dimensions):
        return np.dtype([("passage", "<i8"), ("file", "<i8"), ("vector", "<f4", (dimensions,))])

    def __init__(self, records):
        self.records = records
        self.parts = records["passage"]
        self.files = records["file"]
        self.matrix = records["vector"]
        self.starts = np.r_[0, np.flatnonzero(self.files[1:] != self.files[:-1]) + 1]

    @classmethod
    def load(cls, path, dimensions):
        try:
            records = np.load(path, mmap_mode="r", allow_pickle=False)
        except (FileNotFoundError, ValueError, EOFError):
            return None
        if (isinstance(records, np.memmap) and records.dtype == cls.dtype(dimensions)
                and records.ndim == 1 and len(records)):
            return cls(records)
        if isinstance(records, np.lib.npyio.NpzFile):
            records.close()
        return None

    @classmethod
    def publish(cls, path, rows, count, dimensions, stop=None):
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix="pending-", delete=False) as output:
            temporary = Path(output.name)
        try:
            with temporary.open("wb") as output:
                np.lib.format.write_array_header_2_0(output, {
                    "descr": cls.dtype(dimensions).descr,
                    "fortran_order": False,
                    "shape": (count,),
                })
                for passage, file_id, vector in rows:
                    if stop is not None:
                        check_cancel(stop)
                    output.write(struct.pack("<qq", passage, file_id))
                    output.write(vector)
                output.flush()
                os.fsync(output.fileno())
            try:
                temporary.replace(path)
            except PermissionError:
                # On Windows another process may have published and mapped this revision.
                existing = cls.load(path, dimensions)
                if existing is not None:
                    return existing
                raise
            return cls.load(path, dimensions)
        finally:
            temporary.unlink(missing_ok=True)

    def scoped(self, db, ranges):
        clause, args = scope_filter(ranges, "key")
        ids = np.fromiter((row[0] for row in db.execute(
            f"SELECT id FROM files WHERE {clause}", args)), dtype=np.int64)
        selected = np.flatnonzero(np.isin(self.files[self.starts], ids))
        if not len(selected):
            return None
        if len(selected) == len(self.starts):
            return self
        # Each contiguous run keeps the mmap slice for its full set of files.
        offsets = np.r_[self.starts, len(self.files)]
        runs = np.split(selected, np.flatnonzero(np.diff(selected) != 1) + 1)
        slices = [self.records[offsets[run[0]]:offsets[run[-1] + 1]] for run in runs]
        return VectorSnapshot(slices[0] if len(slices) == 1 else np.concatenate(slices))

    def candidates(self, query, limit, *, min_cosine=MIN_COSINE, vector_gap=MAX_GAP,
                   passage_limit=PASSAGE_CANDIDATES):
        scores = np.einsum("ij,j->i", self.matrix, query, optimize=False)
        maxima = np.maximum.reduceat(scores, self.starts)
        threshold = max(min_cosine, float(maxima.max()) - vector_gap)
        eligible = np.flatnonzero(maxima >= threshold)
        choices = eligible[np.argsort(-maxima[eligible], kind="stable")[:limit]]
        candidates = {}
        for i in choices:
            start = self.starts[i]
            end = self.starts[i + 1] if i + 1 < len(self.starts) else len(scores)
            # Extra slots let the scorer ignore duplicate passages without a full file read.
            best = np.argsort(-scores[start:end], kind="stable")[:passage_limit] + start
            candidates[int(self.files[start])] = [
                Match(int(self.parts[row]), float(scores[row])) for row in best
            ]
        return candidates


class Index(Library):
    def __init__(self, directory, data, *, explicit=False):
        self.directory = Path(directory).resolve()
        self.data = Path(data).resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        self.db = self.data / "library-v2.sqlite"
        self.vector_directory = self.db.with_suffix(".vectors")
        self.snapshot_key = None
        self.snapshot = None
        self.queries = OrderedDict()
        self.rerank_cache = OrderedDict()
        with closing(self.connect()) as db:
            with db:
                db.executescript(SCHEMA + CATALOG)
                # A legacy index stays searchable until the user approves an update.
                db.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in db.execute("PRAGMA table_info(files)")}
                if "chunk_version" not in columns:
                    db.execute("ALTER TABLE files ADD COLUMN chunk_version INTEGER NOT NULL DEFAULT 0")
                if "vector_disabled" not in columns:
                    db.execute("ALTER TABLE files ADD COLUMN vector_disabled INTEGER NOT NULL DEFAULT 0")
                db.execute("INSERT OR IGNORE INTO metadata VALUES ('storage_id',?)", (uuid4().hex,))
                migrated = db.execute("INSERT OR IGNORE INTO metadata VALUES ('whole-direct-v1','1')").rowcount
                if migrated and db.execute("SELECT 1 FROM files WHERE signature='whole' LIMIT 1").fetchone():
                    self.bump(db)

            self.register(db, explicit)

    def connect(self):
        db = sqlite3.connect(self.db, timeout=15)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=FILE")
        return db

    def count(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM files WHERE key>=? AND key<?", self.scope).fetchone()[0]

    def needs_rechunk(self):
        rule, own = self.policy()
        return bool(self.affected(rule if own else None))

    def vectors_available(self, db, profile, ranges=None):
        clause, args = scope_filter(ranges or (self.scope,), "f.key")
        return db.execute(f"""SELECT 1 FROM files f JOIN passages p ON p.file_id=f.id
            JOIN vectors v ON v.digest=p.digest AND v.profile=?
            WHERE {clause} AND f.signature<>'whole' AND NOT f.vector_disabled
            LIMIT 1""", (profile.identity, *args)).fetchone() is not None

    def has_vectors(self, profile):
        with closing(self.connect()) as db:
            return self.vectors_available(db, profile)

    def local_refresh_needed(self, items):
        """Check a reopened folder for supported files missing from the local index."""
        with closing(self.connect()) as db:
            for item in items:
                suffix = Path(item.path).suffix.lower()
                if item.is_dir or suffix not in SUPPORTED:
                    continue
                key = canonical(self.directory / item.path)
                saved = db.execute("SELECT modified,size,chunk_version FROM files WHERE key=?", (key,)).fetchone()
                version = PDF_CHUNK_VERSION if suffix == ".pdf" else CHUNK_VERSION
                if saved != (item.modified, item.size, version):
                    return True
        return False

    def prepare(self, profile, stop, progress, *, vision=None, exclusions=(), activity=None,
                restore_disabled=True):
        stage = sqlite3.connect("")
        prepared = Prepared(stage, self.scope, profile.identity, restore_disabled=restore_disabled)
        if vision and vision.key:
            prepared.image_signature = vision.signature
        try:
            stage.executescript("""
                CREATE TABLE staged(path TEXT PRIMARY KEY, modified INTEGER, size INTEGER,
                                    refresh INTEGER NOT NULL, purge INTEGER NOT NULL DEFAULT 0, signature TEXT, key TEXT);
                CREATE TABLE body(path TEXT NOT NULL, digest BLOB NOT NULL, text TEXT NOT NULL);
                CREATE INDEX by_path ON body(path);
                CREATE TABLE protected(path TEXT PRIMARY KEY);
            """)
            with closing(self.connect()) as db:
                policies = self.policies(db)
                previous = {key: (modified, size, signature) for key, modified, size, signature in db.execute(
                    """SELECT key,modified,size,signature FROM files WHERE key>=? AND key<?
                       AND chunk_version=CASE WHEN path LIKE '%.pdf' THEN ? ELSE ? END""",
                    (*self.scope, PDF_CHUNK_VERSION, CHUNK_VERSION))}
            progress(Progress("scan", "正在扫描文件…"))

            def walk_error(exc):
                try:
                    relative = Path(exc.filename)
                except (TypeError, ValueError):
                    relative = self.directory
                stage.execute("INSERT OR IGNORE INTO protected VALUES (?)", (str(relative),))
                prepared.skip(relative, "无法读取目录")

            if not self.directory.is_dir():
                raise OSError("所选目录无法访问")
            stage.executemany("INSERT OR IGNORE INTO protected VALUES (?)", ((path,) for path in exclusions))
            scanned = 0
            last_report = 0
            for root, dirs, files in os.walk(self.directory, onerror=walk_error):
                check_cancel(stop)
                parent = Path(root)
                dirs[:] = [
                    name for name in dirs
                    if canonical(parent / name) not in exclusions
                    and not self.is_link(parent / name) and parent / name != self.data
                ]
                if parent == self.data:
                    break
                policy = effective(parent, policies)
                for name in files:
                    check_cancel(stop)
                    path = parent / name
                    relative = str(path)
                    scanned += 1
                    if scanned % 25 == 1:
                        progress(Progress("scan", f"已检查 {scanned:,} 个文件", scanned))
                    if path.suffix.lower() not in SUPPORTED or self.is_link(path):
                        prepared.skip(relative, "格式不支持或为链接")
                        continue
                    try:
                        info = path.stat()
                        if not path.is_file():
                            prepared.skip(relative, "不是普通文件")
                            continue
                        fingerprint = (info.st_mtime_ns, info.st_size)
                        signature = policy.signature
                        if is_image(path):
                            old = previous.get(canonical(path))
                            signature = prepared.image_signature or "image-pending"
                            if not prepared.image_signature and old and old[:2] == fingerprint:
                                signature = old[2]
                        needs_refresh = previous.get(canonical(path)) != (*fingerprint, signature)
                        if needs_refresh:
                            if scanned == 1 or time.monotonic() - last_report > .08:
                                progress(Progress("parse", f"已处理 {prepared.files:,} 个文件  ·  {path.name}"))
                                last_report = time.monotonic()
                            if activity:
                                activity((path,))
                            try:
                                self.stage_file(stage, path, relative, fingerprint, stop, policy, signature)
                            finally:
                                if activity:
                                    activity(())
                        stage.execute(
                            "INSERT INTO staged(path, modified, size, refresh, signature, key) VALUES (?,?,?,?,?,?)",
                            (relative, *fingerprint, int(needs_refresh), signature, canonical(path)),
                        )
                        if needs_refresh:
                            if canonical(path) in previous:
                                prepared.changed += 1
                            else:
                                prepared.added += 1
                        prepared.files += 1
                    except (Cancelled, sqlite3.Error):
                        raise
                    except Exception as exc:
                        stage.execute("DELETE FROM body WHERE path=?", (relative,))
                        permanent = not isinstance(exc, (OSError, ImportError))
                        stage.execute(
                            "INSERT OR IGNORE INTO staged(path, refresh, purge,key) VALUES (?,0,?,?)",
                            (relative, int(permanent), canonical(path)),
                        )
                        prepared.skip(relative, str(exc) if isinstance(exc, DocumentError) else
                                      f"读取失败（{type(exc).__name__}）")
            progress(Progress("reuse", "正在检查可复用的向量…"))
            stage.execute("CREATE INDEX staged_key ON staged(key)")
            stage.execute("CREATE INDEX staged_image_digest ON body(digest) WHERE text=''")
            # Calculate distinct content that would be sent for this model.
            stage.execute("ATTACH DATABASE ? AS live", (str(self.db),))
            # Reuse descriptions for renamed, copied or re-scanned images, even
            # if their embedding profile changed. Image digests include the caption version.
            stage.execute("""UPDATE body SET text=coalesce((SELECT p.body FROM live.passages p
                WHERE p.digest=body.digest AND p.body<>'' LIMIT 1),'') WHERE text=''""")
            query = """
                WITH planned(digest, text) AS (
                    SELECT b.digest, b.text FROM body b JOIN staged s ON s.path=b.path
                    LEFT JOIN live.files f ON f.key=s.key WHERE ? OR NOT coalesce(f.vector_disabled,0)
                    UNION
                    SELECT p.digest, p.body FROM live.passages p
                    JOIN live.files f ON f.id=p.file_id
                    JOIN staged s ON s.key=f.key
                    WHERE s.refresh=0 AND s.modified=f.modified AND s.size=f.size
                      AND (? OR NOT f.vector_disabled)
                )
                SELECT count(*)-count(v.digest),
                       coalesce(sum(CASE WHEN v.digest IS NULL THEN length(text) ELSE 0 END),0),
                       count(v.digest), count(CASE WHEN text='' AND v.digest IS NULL THEN 1 END)
                FROM planned LEFT JOIN live.vectors v ON v.profile=? AND v.digest=planned.digest
                WHERE text<>'' OR ?
            """
            prepared.pending, prepared.characters, prepared.reused, prepared.images = stage.execute(
                query, (restore_disabled, restore_disabled, profile.identity, bool(prepared.image_signature))).fetchone()
            if restore_disabled:
                prepared.disabled = stage.execute("""SELECT count(*) FROM staged s JOIN live.files f ON f.key=s.key
                    WHERE s.modified IS NOT NULL AND f.vector_disabled""").fetchone()[0]
            stage.commit()
            stage.execute("DETACH DATABASE live")
            return prepared
        except BaseException:
            prepared.close()
            raise

    @staticmethod
    def is_link(path):
        if path.is_symlink():
            return True
        if os.name != "nt":
            return False
        try:
            return path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        except OSError:
            return False

    @staticmethod
    def stage_file(stage, path, relative, fingerprint, stop, policy, signature="image-pending"):
        if fingerprint[1] > 128 * 1024 * 1024:
            raise DocumentError("文件体积超过 128 MiB")

        def checkpoint():
            check_cancel(stop)

        if is_image(path):
            data = path.read_bytes()
            with decode(data) as image:
                image.load()
            stage.execute("INSERT INTO body VALUES (?,?,?)", (relative, digest(data, signature), ""))
        else:
            texts = document_chunks(path, policy, checkpoint)
            stage.executemany("INSERT INTO body VALUES (?,?,?)",
                              ((relative, content_digest(text, whole=policy.mode == "whole"), text) for text in texts))
        if not stage.execute("SELECT 1 FROM body WHERE path=? LIMIT 1", (relative,)).fetchone():
            if path.suffix.lower() == ".pdf":
                raise DocumentError("PDF 无可提取的文字层，扫描件需先进行 OCR 识别")
            raise DocumentError("无可提取正文，可能是扫描件或空文件")
        info = path.stat()
        if (info.st_mtime_ns, info.st_size) != fingerprint:
            raise OSError("文件在读取期间发生变化")

    def update(self, prepared, profile, api, stop, progress, *, activity=None):
        with closing(self.connect()) as db:
            if prepared.scope != self.scope or prepared.profile != profile.identity:
                raise ValueError("目录或向量配置已变更，请重新检查索引。")
            tokens = completed = failed = 0
            oversized = []
            usage_missing = False
            issue = ""
            if prepared.images:
                failed, issue = self.describe_images(db, prepared, api, stop, progress, activity)
            self.apply_changes(db, prepared.stage, stop, progress)
            if api is not None:
                try:
                    approved_files = prepared.stage.execute(
                        "SELECT key,modified,size,signature FROM staged WHERE modified IS NOT NULL"
                    )
                    started = time.monotonic()
                    self.approve_files(db, approved_files)
                    if prepared.restore_disabled and prepared.disabled:
                        with db:
                            restored = db.execute("""UPDATE files AS f SET vector_disabled=0
                                WHERE f.vector_disabled AND EXISTS (
                                    SELECT 1 FROM approved a WHERE a.key=f.key AND a.modified=f.modified
                                    AND a.size=f.size AND a.signature=f.signature)""").rowcount
                            if restored:
                                self.bump(db)
                    for completed, total, usage in self.fill_vectors(db, profile, api, stop, activity, oversized):
                        if usage is None:
                            usage_missing = True
                        else:
                            tokens += usage
                        progress(Progress("embed", "正在生成向量", completed, total, prepared.reused,
                                          time.monotonic() - started))
                except Cancelled:
                    issue = "已取消，已完成的内容会在下次更新时复用。"
                except EmbeddingError as exc:
                    failed += getattr(exc, "failed_blocks", 0)
                    issue = f"{exc}。已完成的向量已保存，可再次更新。"
            self.snapshot_key = None
            self.snapshot = None
            if not stop.is_set():
                progress(Progress("save", "正在保存本地检索文件…"))
                db.commit()
                with db:
                    db.execute("BEGIN")
                    try:
                        self.vector_snapshot(db, profile, stop)
                    except Cancelled:
                        issue = "已取消，已保存的文件向量会在下次搜索或更新时复用。"
                    except OSError:
                        issue = issue or "本地向量检索文件写入失败，下次语义搜索时会重试。"
            return Update(self.count(), self.missing(db, profile, bool(prepared.image_signature)),
                          tokens, usage_missing, issue, completed, failed + len(oversized), tuple(oversized))

    def apply_changes(self, db, stage, stop, progress):
        protected = [Path(row[0]) for row in stage.execute("SELECT path FROM protected")]
        changes = stage.execute("SELECT path,modified,size,signature FROM staged WHERE refresh=1")
        with db:
            db.execute("BEGIN IMMEDIATE")
            check_cancel(stop)
            changed = 0
            for relative, modified, size, signature in changes:
                check_cancel(stop)
                try:
                    path = self.directory / relative
                    info = path.stat()
                    if self.is_link(path) or (info.st_mtime_ns, info.st_size) != (modified, size):
                        continue
                except OSError:
                    continue
                self.write_file(db, stage, relative, modified, size, signature)
                changed += 1
                if changed % 50 == 0:
                    progress(Progress("local", f"已更新本地关键词索引 · {changed:,}"))
            for key, relative in list(db.execute("SELECT key,path FROM files WHERE key>=? AND key<?", self.scope)):
                check_cancel(stop)
                active = stage.execute("SELECT purge FROM staged WHERE key=?", (key,)).fetchone()
                path = Path(relative)
                if active == (1,) or (active is None and not any(
                    path.is_relative_to(folder) for folder in protected
                ) and (not (self.directory / path).exists() or self.is_link(self.directory / path))):
                    db.execute("DELETE FROM files WHERE path=?", (relative,))
                    changed += 1
            if not protected:
                db.execute("UPDATE roots SET scanned=1 WHERE key=?", (canonical(self.directory),))
            if changed:
                collect_vectors(db)
                self.bump(db)

    @staticmethod
    def write_file(db, stage, relative, modified, size, signature):
        path = Path(relative)
        file_id = db.execute("""
            INSERT INTO files(key,path,parent,modified,size,chunk_version,signature) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET path=excluded.path, modified=excluded.modified, size=excluded.size,
                chunk_version=excluded.chunk_version, signature=excluded.signature
            RETURNING id
        """, (canonical(path), relative, canonical(path.parent), modified, size,
              PDF_CHUNK_VERSION if path.suffix.lower() == ".pdf" else CHUNK_VERSION, signature)).fetchone()[0]
        db.execute("DELETE FROM passages WHERE file_id=?", (file_id,))
        add_passages(db, file_id, path, stage.execute(
            "SELECT digest,text FROM body WHERE path=? ORDER BY rowid", (relative,)))

    def missing(self, db, profile, captions=False):
        return db.execute("""
            SELECT count(DISTINCT p.digest) FROM passages p JOIN files f ON f.id=p.file_id
            WHERE f.key>=? AND f.key<? AND NOT f.vector_disabled AND (p.body<>'' OR ?) AND NOT EXISTS (
                SELECT 1 FROM vectors v WHERE v.profile=? AND v.digest=p.digest)
        """, (*self.scope, captions, profile.identity)).fetchone()[0]

    @staticmethod
    def bump(db):
        db.execute("""
            INSERT INTO metadata VALUES ('revision',1)
            ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1
        """)

    @staticmethod
    def approve_files(db, approved_files):
        db.execute("CREATE TEMP TABLE approved(key TEXT PRIMARY KEY, modified INTEGER, size INTEGER, signature TEXT)")
        db.executemany("INSERT INTO approved VALUES (?,?,?,?)", approved_files)
        db.commit()

    def describe_images(self, db, prepared, api, stop, progress, activity):
        # Generate captions before swapping out the previous service's index.
        stage = prepared.stage
        groups = list(stage.execute("SELECT digest,min(path) FROM body WHERE text='' GROUP BY digest"))
        failed = 0
        reason = ""
        blocked = api is None
        for i, (raw, path) in enumerate(groups):
            check_cancel(stop)
            if not blocked:
                progress(Progress("caption", f"正在生成图片描述 · {i+1}/{len(groups)}", i, len(groups)))
                if activity:
                    activity((path,))
                try:
                    frames = ImageInput(Path(path), raw, prepared.image_signature).contents(stop)
                    text = api.describe(frames, stop)
                    stage.execute("UPDATE body SET text=? WHERE digest=? AND text=''", (text, raw))
                    continue
                except EmbeddingError as exc:
                    reason = str(exc)
                    blocked = failed >= 2 or "HTTP" in reason
                finally:
                    if activity:
                        activity(())
            failed += 1
            for (name,) in stage.execute("SELECT path FROM body WHERE digest=? AND text=''", (raw,)):
                key = canonical(name)
                old = db.execute("SELECT modified,size FROM files WHERE key=?", (key,)).fetchone()
                current = stage.execute("SELECT modified,size FROM staged WHERE key=?", (key,)).fetchone()
                if old and old == current:
                    # Keep the last good caption and vector if the source hasn't changed.
                    stage.execute("UPDATE staged SET refresh=0 WHERE key=?", (key,))
                else:
                    stage.execute("UPDATE staged SET signature='image-pending' WHERE key=?", (key,))
        return failed, (f"{failed} 个图片描述待重试 · {reason}" if failed else "")

    def fill_vectors(self, db, profile, api, stop, activity, oversized):
        # Build the queue only after descriptions and the keyword index are committed.
        db.execute("""
            CREATE TEMP TABLE queue AS SELECT p.digest, min(p.id) AS passage
            FROM passages p
            JOIN files f ON f.id=p.file_id
            JOIN approved a ON a.key=f.key AND a.modified=f.modified AND a.size=f.size AND a.signature=f.signature
            WHERE f.signature<>'whole' AND NOT f.vector_disabled AND p.body<>''
              AND NOT EXISTS (SELECT 1 FROM vectors v WHERE v.profile=? AND v.digest=p.digest)
            GROUP BY p.digest
        """, (profile.identity,))
        total = db.execute("SELECT count(*) FROM queue").fetchone()[0]
        if total:
            yield 0, total, 0
        last = 0
        completed = 0
        with ThreadPoolExecutor(max_workers=3) as pool:
            while not stop.is_set():
                rows = db.execute("""
                    SELECT q.rowid,q.digest,p.id,f.path,f.signature FROM queue q JOIN passages p ON p.id=q.passage
                    JOIN files f ON f.id=p.file_id
                    WHERE q.rowid>? AND p.digest=q.digest ORDER BY q.rowid LIMIT 30
                """, (last,)).fetchall()
                if not rows:
                    return
                last = rows[-1][0]
                whole_batches = [[row] for row in rows if row[4] == WHOLE_SIGNATURE]
                ordinary = [row for row in rows if row[4] != WHOLE_SIGNATURE]
                batches = [ordinary[i:i + 10] for i in range(0, len(ordinary), 10)] + whole_batches
                for offset in range(0, len(batches), 3):
                    check_cancel(stop)
                    current = batches[offset:offset + 3]
                    pending = {}
                    if activity:
                        activity(tuple(dict.fromkeys(row[3] for group in current for row in group)))
                    for batch in current:
                        texts = [db.execute("SELECT body FROM passages WHERE id=?", (row[2],)).fetchone()[0]
                                 for row in batch]
                        if batch[0][4] == WHOLE_SIGNATURE:
                            future = pool.submit(api.embed_whole, texts[0], stop)
                        else:
                            future = pool.submit(api.embed, texts, stop)
                        pending[future] = batch
                    error = None
                    failures = 0
                    for future in as_completed(pending):
                        batch = pending.pop(future)
                        try:
                            vectors, usage = future.result()
                        except (EmbeddingError, Cancelled) as exc:
                            if isinstance(exc, EmbeddingLengthError) and batch[0][4] == WHOLE_SIGNATURE:
                                paths = db.execute("""SELECT f.path FROM files f JOIN passages p ON p.file_id=f.id
                                    JOIN approved a ON a.key=f.key WHERE p.digest=? ORDER BY f.key""", (batch[0][1],))
                                oversized.append((tuple(path for path, in paths), str(exc)))
                            else:
                                if isinstance(exc, EmbeddingError):
                                    failures += len(batch)
                                if not isinstance(error, Cancelled):
                                    error = exc
                        else:
                            with db:
                                db.executemany("INSERT OR IGNORE INTO vectors VALUES (?,?,?)", (
                                    (profile.identity, row[1], vector.tobytes())
                                    for row, vector in zip(batch, vectors, strict=True)
                                ))
                                self.bump(db)
                            completed += len(vectors)
                            yield completed, total, usage
                        finally:
                            if activity:
                                activity(tuple(dict.fromkeys(row[3] for group in pending.values() for row in group)))
                    if error is not None:
                        error.failed_blocks = failures
                        raise error
        check_cancel(stop)

    def lexical(self, db, query, ranges=None, *, limit=CANDIDATES, passage_limit=PASSAGE_CANDIDATES):
        terms = search_terms(query, query=True)
        tokens = list(dict.fromkeys(terms))[:64]
        if not tokens:
            return {}
        expression = " OR ".join(f'"{term}"' for term in tokens)
        clause, args = scope_filter(ranges or (self.scope,), "f.key")
        row_limit = min(2**63 - 1, max(3000, limit * passage_limit))
        # Long PDF paragraphs can score below several short partial matches.
        # The FTS index stores consecutive Han bigrams in reading order. Prefer
        # their full phrase before applying the candidate and per-file caps.
        priority = ""
        params = [*args, expression]
        if len(terms) > 1 and re.fullmatch(rf"[{HAN}]+", query):
            priority = "p.id IN (SELECT rowid FROM terms WHERE terms MATCH ?) DESC,"
            params.append('"' + ' '.join(terms) + '"')
        rows = db.execute(f"""
            SELECT p.file_id,p.id,bm25(terms, 4.0, 1.0) FROM terms JOIN passages p ON p.id=terms.rowid
            JOIN files f ON f.id=p.file_id WHERE {clause} AND terms MATCH ?
            ORDER BY {priority} bm25(terms, 4.0, 1.0), terms.rowid LIMIT ?
        """, (*params, row_limit))
        ranked = {}
        for file_id, passage, score in rows:
            if file_id not in ranked and len(ranked) >= limit:
                continue
            hits = ranked.setdefault(file_id, [])
            if len(hits) < passage_limit:
                hits.append(Match(passage, -score))
        return ranked

    def vector_snapshot(self, db, profile, stop=None, *, ranges=None):
        metadata = dict(db.execute("SELECT key,value FROM metadata WHERE key IN ('storage_id','revision')"))
        revision = int(metadata.get("revision", 0))
        storage_id = metadata["storage_id"]
        key = (profile.identity, storage_id, revision, ranges)
        if self.snapshot_key == key:
            return self.snapshot
        self.snapshot_key, self.snapshot = None, None
        profile_id = hashlib.sha256(profile.identity.encode("utf-8")).hexdigest()
        path = self.vector_directory / f"{storage_id}-{profile_id}-{revision}.npy"
        snapshot = VectorSnapshot.load(path, profile.dimensions)
        if snapshot is None:
            snapshot = self.build_snapshot(db, profile, path, stop)
        if snapshot is not None:
            snapshot = snapshot.scoped(db, ranges or (self.scope,))
        self.snapshot = snapshot
        self.snapshot_key = key
        self.prune_snapshots(storage_id, revision)
        return snapshot

    def build_snapshot(self, db, profile, path, stop):
        sql = """
            FROM passages p JOIN files f ON p.file_id=f.id JOIN vectors v ON v.profile=? AND v.digest=p.digest
            WHERE length(v.vector)=? AND f.signature<>'whole' AND NOT f.vector_disabled
        """
        args = (profile.identity, profile.dimensions * 4)
        count = db.execute("SELECT count(*) " + sql, args).fetchone()[0]
        if count:
            self.vector_directory.mkdir(exist_ok=True)
            rows = db.execute("SELECT p.id,p.file_id,v.vector " + sql + " ORDER BY f.key,p.id", args)
            return VectorSnapshot.publish(path, rows, count, profile.dimensions, stop)
        return None

    def prune_snapshots(self, storage_id, revision):
        for path in self.vector_directory.glob(f"{storage_id}-*-*.npy"):
            old_revision = path.stem.rsplit("-", 1)[-1]
            if old_revision.isdecimal() and int(old_revision) < revision:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    # A reader on Windows can keep its prior revision mapped.
                    continue

    def search(self, query, profile, api, provisional, *, precise=True, refining=None, stop=None,
               waiting=None, report_error=None, directories=(), min_cosine=MIN_COSINE, vector_gap=MAX_GAP):
        query = query.strip()
        if not query:
            return [], ""
        ranges = subtree_ranges(directories) if directories else None
        directory = None if ranges else self.directory
        cfg = getattr(api, "rerank_profile", None) or RerankProfile()
        rerank = precise and api is not None
        recall_limit = max(CANDIDATES, cfg.candidate_count) if rerank else CANDIDATES
        passage_limit = max(PASSAGE_CANDIDATES, max(cfg.passage_limits.values(), default=0)) if rerank else PASSAGE_CANDIDATES
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            lexical = self.lexical(db, query, ranges, limit=recall_limit, passage_limit=passage_limit)
            plain = fuse(db, query, lexical, {}, directory)
            if api is not None:
                provisional(plain)
            cache_key = (profile.identity, query)
            try:
                if api is None:
                    return plain, "本地关键词搜索 · 未配置向量密钥"
                if not self.vectors_available(db, profile, ranges):
                    return plain, "本地关键词搜索 · 当前范围没有向量"
                if stop is not None:
                    check_cancel(stop)
                if waiting is not None:
                    waiting()
                if cache_key in self.queries:
                    self.queries.move_to_end(cache_key)
                else:
                    vectors, _ = api.embed([query], attempts=1, timeout=4, **({"stop": stop} if stop is not None else {}))
                    self.queries[cache_key] = vectors[0]
                    if len(self.queries) > 200:
                        self.queries.popitem(last=False)
                try:
                    options = {"ranges": ranges} if ranges else {}
                    if stop is not None:
                        options["stop"] = stop
                    snapshot = self.vector_snapshot(db, profile, **options)
                except OSError as exc:
                    if report_error is not None:
                        report_error(f"无法读取本地向量检索文件\n{exc}")
                    return plain, "关键词模式 · 暂时无法读取本地向量检索文件"
                if snapshot is None:
                    return plain, "关键词模式 · 当前模型没有可用向量"
                if stop is not None:
                    check_cancel(stop)
                query_vector = self.queries[cache_key]
                semantic = snapshot.candidates(query_vector, recall_limit, min_cosine=min_cosine,
                                               vector_gap=vector_gap, passage_limit=passage_limit)
                # A retained rerank exception keeps this frame alive. Only the index
                # should own the mapped file once candidate selection is complete.
                del snapshot
                evidence = {} if precise else None
                results = fuse(db, query, lexical, semantic, directory,
                               evidence=evidence, evidence_limit=cfg.candidate_count, vector_floor=min_cosine)
                context = (profile.identity, np.asarray(query_vector, dtype="<f4").tobytes())
                results = [replace(item, vector_context=context, vector_floor=min_cosine, vector_gap=vector_gap)
                           if item.cosine is not None else item
                           for item in results]
            except EmbeddingError as exc:
                if report_error is not None:
                    report_error(f"向量匹配失败\n{exc}")
                return plain, f"关键词模式 · {exc}"

        if stop is not None:
            check_cancel(stop)
        if not precise or not results or api is None:
            return results, ""
        if refining is not None:
            refining(results)
        try:
            ranked = self.rerank(api, cache_key, results, evidence, stop=stop)
            if stop is not None:
                check_cancel(stop)
            return ranked, ""
        except EmbeddingError as exc:
            if report_error is not None:
                report_error(f"结果精排失败，已显示相关度排序\n{exc}")
            return results, f"精排暂不可用，已按综合相关度排序 · {exc}"

    def preview_vectors(self, path, item, stop):
        if item.vector_context is None or item.cosine is None:
            return ()
        profile, query_bytes = item.vector_context
        query = np.frombuffer(query_bytes, dtype=np.float32)
        threshold = max(item.vector_floor, item.cosine - item.vector_gap)
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT p.body, v.vector FROM files f JOIN passages p ON p.file_id=f.id
                JOIN vectors v ON v.digest=p.digest AND v.profile=?
                WHERE f.key=? AND NOT f.vector_disabled AND length(v.vector)=? ORDER BY p.id
            """, (profile, canonical(path), len(query_bytes)))
            passages = []
            for text, vector in rows:
                check_cancel(stop)
                if float(np.dot(np.frombuffer(vector, dtype=np.float32), query)) >= threshold - 1e-6:
                    passages.append(text)
            return tuple(dict.fromkeys(passages))

    def rerank(self, api, cache_key, results, evidence=None, *, stop=None):
        if not results:
            return []
        cfg = getattr(api, "rerank_profile", None) or RerankProfile()
        query = cache_key[1]
        selected = results[:cfg.candidate_count]
        # Repeated passages need only one score, even if shared by multiple files.
        positions = {}
        by_file = []
        full_documents = set()
        for result in selected:
            if result.whole_file and result.text:
                position = positions.setdefault(result.text, len(positions))
                full_documents.add(position)
                by_file.append([(position, result.text)])
                continue
            texts = (evidence or {}).get(result.path, (result.text,))
            limit = cfg.passage_limit(result.chunk_mode)
            passages = (rerank_excerpts(text, query, limit) for text in texts)
            excerpts = ((part, text) for round_parts in zip_longest(*passages)
                        for text, part in zip(texts, round_parts) if part is not None)
            chosen = distinct_passages((((part, text), part) for part, text in excerpts), limit=limit)
            by_file.append([(positions.setdefault(part, len(positions)), text) for part, text in chosen])
        documents = list(positions)
        if not documents:
            return [item for item in results if item.exact]
        key = (cache_key, cfg.service, tuple(content_digest(text) for text in documents), tuple(sorted(full_documents)))
        if key not in self.rerank_cache:
            options = {"stop": stop} if stop is not None else {}
            if full_documents:
                options["full_documents"] = full_documents
            try:
                scores = api.rerank(query, documents, **options)
            except RerankLengthError as exc:
                rejected = full_documents.intersection(exc.document_indices)
                if not rejected:
                    raise
                paths = [item.path for item, pairs in zip(selected, by_file, strict=True)
                         if item.whole_file and any(position in rejected for position, _ in pairs)]
                summary = "\n".join(paths[:6])
                if len(paths) > 6:
                    summary += f"\n另有 {len(paths) - 6} 个文件。"
                raise EmbeddingError(f"{exc}\n\n被拒绝批次中的整文件候选：\n{summary}") from exc
            if len(scores) != len(documents):
                raise EmbeddingError("精排结果数量与输入不一致")
            self.rerank_cache[key] = scores
            if len(self.rerank_cache) > 200:
                self.rerank_cache.popitem(last=False)
        self.rerank_cache.move_to_end(key)
        scores = self.rerank_cache[key]
        floor = cfg.threshold(max(scores))
        refined = []
        for item, indices in zip(selected, by_file, strict=True):
            if not indices:
                if item.exact:
                    refined.append(item)
                continue
            best, block = max(indices, key=lambda pair: scores[pair[0]])
            if item.exact or scores[best] >= floor:
                refined.append(replace(item, rerank_score=scores[best], text=documents[best],
                                       block=block if block != documents[best] else ""))
        refined.sort(key=lambda item: item.rerank_score if item.rerank_score is not None else -1,
                     reverse=True)
        refined.extend(item for item in results[cfg.candidate_count:] if item.exact)
        return refined
