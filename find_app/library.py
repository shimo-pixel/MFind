"""Shared catalogue. File identity is independent of the active search root."""
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from .documents import CHUNK_VERSION, PDF_CHUNK_VERSION, ChunkPolicy
from .ranking import Result, search_terms

CATALOG = """
CREATE TABLE IF NOT EXISTS roots (
    key TEXT PRIMARY KEY, path TEXT NOT NULL, scanned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chunk_policies (key TEXT PRIMARY KEY, config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS imports (source TEXT PRIMARY KEY, linked INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS unlinked (
    source TEXT, digest BLOB, PRIMARY KEY(source,digest)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS unlinked_digest ON unlinked(digest);
CREATE INDEX IF NOT EXISTS files_parent ON files(parent);
"""


def canonical(path):
    return os.path.normcase(os.path.normpath(str(path)))


def bounds(directory):
    prefix = canonical(directory).rstrip(os.sep) + os.sep
    return prefix, prefix[:-1] + chr(ord(os.sep) + 1)


def subtree_ranges(directories):
    ranges = []
    for start, end in sorted({bounds(path) for path in directories}):
        if not ranges or start >= ranges[-1][1]:
            ranges.append((start, end))
    return tuple(ranges)


def scope_filter(ranges, column):
    if len(ranges) == 1:
        return f"{column}>=? AND {column}<?", ranges[0]
    values = ",".join("(?,?)" for _ in ranges)
    clause = (f"{column} IN (SELECT scoped.key FROM (VALUES {values}) AS ranges "
              "JOIN files AS scoped ON scoped.key>=ranges.column1 AND scoped.key<ranges.column2)")
    return clause, tuple(value for interval in ranges for value in interval)


def directory_entries(directory):
    try:
        with os.scandir(directory) as children:
            for child in children:
                try:
                    info = child.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode):
                    yield child.name, info
    except OSError:
        return


def browse_directory(directory, *, absolute=False):
    items = []
    for name, info in directory_entries(directory):
        folder = stat.S_ISDIR(info.st_mode)
        path = str(directory / name) if absolute else name
        items.append(Result(path, "", False, None, False, is_dir=folder, external=absolute,
                            modified=info.st_mtime_ns, size=None if folder else info.st_size))
    return sorted(items, key=lambda item: (not item.is_dir, item.path.casefold()))


def effective(directory, policies):
    for ancestor in (directory, *directory.parents):
        rule = policies.get(canonical(ancestor))
        if rule:
            return rule
    return ChunkPolicy()


def collect_vectors(db):
    db.execute("""DELETE FROM vectors WHERE NOT EXISTS (
        SELECT 1 FROM passages p JOIN files f ON f.id=p.file_id
        WHERE p.digest=vectors.digest AND NOT f.vector_disabled
    ) AND NOT EXISTS (SELECT 1 FROM unlinked u WHERE u.digest=vectors.digest)""")


def add_passages(db, file_id, path, rows):
    title = " ".join(search_terms(Path(path).name))
    for digest, text in rows:
        row = db.execute("INSERT INTO passages(file_id,digest,body) VALUES (?,?,?)",
                         (file_id, digest, text)).lastrowid
        db.execute("INSERT INTO terms(rowid,title,body) VALUES (?,?,?)",
                   (row, title, " ".join(search_terms(text))))


class Library:
    @property
    def scope(self):
        return bounds(self.directory)

    @staticmethod
    def policies(db):
        return {key: ChunkPolicy(**json.loads(config))
                for key, config in db.execute("SELECT key,config FROM chunk_policies")}

    def inherited_policy(self):
        with closing(self.connect()) as db:
            rules = self.policies(db)
            rules.pop(canonical(self.directory), None)
            return effective(self.directory, rules)

    def policy(self):
        with closing(self.connect()) as db:
            rules = self.policies(db)
            return effective(self.directory, rules), canonical(self.directory) in rules

    def set_policy(self, rule):
        key = canonical(self.directory)
        with closing(self.connect()) as db, db:
            if rule is None:
                db.execute("DELETE FROM chunk_policies WHERE key=?", (key,))
            else:
                db.execute("INSERT OR REPLACE INTO chunk_policies VALUES (?,?)",
                           (key, json.dumps(asdict(rule))))

    def affected(self, rule):
        with closing(self.connect()) as db:
            rules = self.policies(db)
            key = canonical(self.directory)
            if rule is None:
                rules.pop(key, None)
            else:
                rules[key] = rule
            rows = db.execute("""SELECT parent,signature,chunk_version,path LIKE '%.pdf' AS pdf,count(*)
                FROM files WHERE key>=? AND key<? GROUP BY parent,signature,chunk_version,pdf""", self.scope)
            return sum(n for parent, sig, version, pdf, n in rows
                       if version != (PDF_CHUNK_VERSION if pdf else CHUNK_VERSION)
                       or (not sig.startswith("image-") and sig != effective(Path(parent), rules).signature))

    def roots(self):
        with closing(self.connect()) as db:
            return [Path(row[0]) for row in db.execute("SELECT path FROM roots ORDER BY key")]

    def vector_folders(self):
        with closing(self.connect()) as db:
            parents = [(Path(path).parent, count) for path, count in db.execute("""
                SELECT min(f.path), count(*) FROM files f
                WHERE NOT f.vector_disabled AND f.signature<>'whole' AND EXISTS (
                    SELECT 1 FROM passages p JOIN vectors v ON v.digest=p.digest WHERE p.file_id=f.id)
                GROUP BY f.parent
            """)]
            directories = {Path(path): 0 for path, in db.execute("SELECT path FROM roots")}
        directories.update((path, 0) for path, _ in parents)
        for path, count in parents:
            for parent in (path, *path.parents):
                if parent in directories:
                    directories[parent] += count
        return sorted(((path, count) for path, count in directories.items() if count),
                      key=lambda item: canonical(item[0]))

    def delete_directory_vectors(self, directories):
        if not directories:
            return 0
        clause, args = scope_filter(subtree_ranges(directories), "f.key")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(f"""UPDATE files AS f SET vector_disabled=1
                WHERE {clause} AND NOT f.vector_disabled AND EXISTS (
                    SELECT 1 FROM passages p JOIN vectors v ON v.digest=p.digest WHERE p.file_id=f.id)
            """, args).rowcount
            if count:
                collect_vectors(db)
                self.bump(db)
                storage, revision = (db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()[0]
                                     for key in ("storage_id", "revision"))
        if count:
            self.snapshot = self.snapshot_key = None
            self.prune_snapshots(storage, int(revision))
        return count

    def covered(self):
        with closing(self.connect()) as db:
            return any(self.directory.is_relative_to(Path(path))
                       for path, in db.execute("SELECT path FROM roots WHERE scanned=1"))

    def remove_root(self, root):
        root = Path(root)
        with closing(self.connect()) as db, db:
            if not db.execute("DELETE FROM roots WHERE key=?", (canonical(root),)).rowcount:
                return
            others = [Path(row[0]) for row in db.execute("SELECT path FROM roots")]
            for table in ("files", "chunk_policies"):
                keys = list(db.execute(f"SELECT key FROM {table} WHERE key>=? AND key<? OR key=?",
                                       (*bounds(root), canonical(root))))
                db.executemany(f"DELETE FROM {table} WHERE key=?", (
                    (key,) for key, in keys if not any(Path(key).is_relative_to(p) for p in others)))
            collect_vectors(db)
            self.bump(db)
        self.snapshot = self.snapshot_key = None

    def forget_missing(self, path):
        """Remove catalog entries after the Shell has removed a file or directory."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            try:
                path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                return False
            scope = (canonical(path), *bounds(path))
            changed = False
            for table in ("files", "roots", "chunk_policies"):
                removed = db.execute(f"DELETE FROM {table} WHERE key=? OR (key>=? AND key<?)", scope)
                changed = changed or bool(removed.rowcount)
            if changed:
                collect_vectors(db)
                self.bump(db)
        if changed:
            self.snapshot = self.snapshot_key = None
        return changed

    def folders(self, directory=None):
        folder = Path(directory or self.directory)
        return sorted((name for name, info in directory_entries(folder) if stat.S_ISDIR(info.st_mode)),
                      key=str.casefold)

    def browse(self):
        return browse_directory(self.directory)

    def browse_selected(self, directories):
        items = []
        visited = set()
        for directory in directories:
            remaining = [directory]
            while remaining:
                folder = remaining.pop()
                key = canonical(folder)
                if key in visited or folder == self.data:
                    continue
                visited.add(key)
                for name, info in directory_entries(folder):
                    path = folder / name
                    if stat.S_ISDIR(info.st_mode):
                        attributes = getattr(info, "st_file_attributes", 0)
                        if not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            remaining.append(path)
                    else:
                        items.append(Result(str(path), "", False, None, False, modified=info.st_mtime_ns,
                                            size=info.st_size, external=True))
        return sorted(items, key=lambda item: canonical(item.path))

    def preview(self, relative):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT p.body FROM files f JOIN passages p ON p.file_id=f.id
                              WHERE f.key=? ORDER BY p.id""", (canonical(self.directory / relative),))
            return "\n\n".join(body for (body,) in rows)

    def register(self, db, explicit):
        self.warnings = []
        candidates = {hashlib.sha256(canonical(p).encode()).hexdigest(): p
                      for p in (self.directory, *self.directory.parents)}
        imported = dict(db.execute("SELECT source,linked FROM imports"))
        for old in self.data.glob("index-v1-*.sqlite"):
            parent = candidates.get(old.stem[len("index-v1-"):])
            if imported.get(old.name) or (old.name in imported and parent is None):
                continue
            try:
                with closing(sqlite3.connect(old.as_uri() + "?mode=ro", uri=True)) as legacy:
                    legacy.execute("BEGIN")
                    self.import_legacy(db, legacy, old.name, parent)
            except (sqlite3.Error, ValueError, TypeError, KeyError, OSError) as exc:
                self.warnings.append(f"旧索引导入失败，已保留原库：{old.name} ({exc})")
        with db:
            if explicit or not any(self.directory.is_relative_to(Path(path))
                                   for path, in db.execute("SELECT path FROM roots")):
                db.execute("INSERT OR IGNORE INTO roots(key,path) VALUES (?,?)",
                           (canonical(self.directory), str(self.directory)))

    def import_legacy(self, db, legacy, source, parent):
        # Until the hashed root can be matched, keep its vectors available for reuse.
        with db:
            db.execute("BEGIN IMMEDIATE")
            state = db.execute("SELECT linked FROM imports WHERE source=?", (source,)).fetchone()
            if state and state[0]:
                return
            if not state:
                sizes = {}
                vectors_read = 0
                for profile, digest, vector in legacy.execute("SELECT profile,digest,vector FROM vectors"):
                    vectors_read += 1
                    if profile not in sizes:
                        sizes[profile] = int(json.loads(profile)["dimensions"]) * 4
                    if len(digest) != 32 or len(vector) != sizes[profile]:
                        raise ValueError("向量格式异常")
                    db.execute("INSERT OR IGNORE INTO vectors VALUES (?,?,?)", (profile, digest, vector))
                    if parent is None:
                        db.execute("INSERT OR IGNORE INTO unlinked VALUES (?,?)", (source, digest))
                if vectors_read != legacy.execute("SELECT count(*) FROM vectors").fetchone()[0]:
                    raise ValueError("旧索引向量数量异常")
            if parent is not None:
                column = "chunk_version" if any(r[1] == "chunk_version" for r in
                          legacy.execute("PRAGMA table_info(files)")) else "0"
                files = legacy.execute(f"SELECT id,path,modified,size,{column} FROM files")
                total = file_count = 0
                for old_id, rel, modified, size, version in files:
                    file_count += 1
                    if Path(rel).anchor or ".." in Path(rel).parts:
                        raise ValueError("无效的旧索引路径")
                    path = parent / rel
                    new = db.execute("""INSERT OR IGNORE INTO files
                        (key,path,parent,modified,size,chunk_version,signature) VALUES (?,?,?,?,?,?,?)
                        RETURNING id""", (canonical(path), str(path), canonical(path.parent), modified,
                                          size, version, ChunkPolicy().signature)).fetchone()
                    if new:
                        def verified_rows():
                            for digest, body in legacy.execute(
                                    "SELECT digest, body FROM passages WHERE file_id=? ORDER BY id", (old_id,)):
                                if hashlib.sha256(body.encode()).digest() != digest:
                                    raise ValueError("分块校验失败")
                                yield digest, body
                        add_passages(db, new[0], path, verified_rows())
                        count = db.execute("SELECT count(*) FROM passages WHERE file_id=?", new).fetchone()[0]
                        if not count:
                            raise ValueError("文件缺少分块")
                        total += count
                    else:
                        total += legacy.execute("SELECT count(*) FROM passages WHERE file_id=?",
                                               (old_id,)).fetchone()[0]
                if file_count != legacy.execute("SELECT count(*) FROM files").fetchone()[0]:
                    raise ValueError("旧索引文件数量异常")
                if total != legacy.execute("SELECT count(*) FROM passages").fetchone()[0]:
                    raise ValueError("旧索引分块数量异常")
                if total:
                    db.execute("INSERT OR IGNORE INTO roots VALUES (?,?,1)", (canonical(parent), str(parent)))
                db.execute("DELETE FROM unlinked WHERE source=?", (source,))
            db.execute("INSERT OR REPLACE INTO imports VALUES (?,?)", (source, int(parent is not None)))
            self.bump(db)
