"""Local-time schedules and the single serialized index writer."""
import json
import time
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from .index import Index, check_cancel
from .library import canonical
from .embedding import EmbeddingClient, Cancelled


def next_run(plan, now):
    if plan["kind"] == "interval":
        step = int(plan["minutes"]) * 60
        if step < 60:
            raise ValueError("更新间隔至少为 1 分钟。")
        first = plan.get("next", 0) or now
        return first + max(1, int((now - first) // step) + 1) * step if first <= now else first
    clock = datetime.strptime(plan["time"], "%H:%M").time()
    today = datetime.fromtimestamp(now).date()
    for offset in range(8):
        day = today + timedelta(days=offset)
        if plan["kind"] == "weekly" and day.weekday() not in plan["days"]:
            continue
        stamp = datetime.combine(day, clock).timestamp()
        if stamp > now:
            return stamp
    raise ValueError("请选择至少一个星期几。")


def compact(paths):
    result = []
    for path in sorted(set(map(Path, paths)), key=lambda p: (len(p.parts), str(p))):
        if not any(path.is_relative_to(p) for p in result):
            result.append(path)
    return result


def roots(data):
    db = data / 'library-v2.sqlite'
    if not db.exists():
        return []
    with closing(sqlite3.connect(db)) as conn:
        return [Path(p) for p, in conn.execute("SELECT path FROM roots ORDER BY key")]


def root_paused(path, markers):
    key = Path(canonical(path))
    return next((markers[str(parent)] for parent in (key, *key.parents)
                 if str(parent) in markers), False)


def fmt(stamp):
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else "—"


class Schedule:
    def __init__(self, data):
        self.data = data
        self.path = data / 'schedules.json'
        self.plans, self.history, self.paused = [], [], False
        if self.path.exists():
            state = json.loads(self.path.read_text(encoding='utf-8'))
            self.plans = state["plans"]
            self.history = state["history"]
            self.paused = state["paused"]

    def save(self):
        with NamedTemporaryFile('w', encoding='utf-8', delete=False, dir=self.data) as out:
            json.dump(dict(plans=self.plans, history=self.history[:100], paused=self.paused),
                      out, ensure_ascii=False)
        Path(out.name).replace(self.path)

    def upcoming(self):
        if self.paused:
            return "定时更新已暂停"
        stamp = min((p["next"] for p in self.plans if p["enabled"]), default=None)
        return "下次更新  " + fmt(stamp) if stamp else ""

    def due(self, now):
        return [] if self.paused else [p for p in self.plans if p["enabled"] and p["next"] <= now]

    def paths(self, plans, markers=None):
        available = roots(self.data)
        markers = markers or {}
        candidates = {Path(p) for plan in plans for p in (available if plan["all"] else plan["paths"])
                      if not root_paused(p, markers)}
        result = []
        for path in sorted(candidates, key=lambda p: (len(p.parts), str(p))):
            if not any(path.is_relative_to(parent) and not any(
                    paused and path.is_relative_to(boundary) and Path(boundary).is_relative_to(parent)
                    for boundary, paused in markers.items()) for parent in result):
                result.append(path)
        return result

    def finish(self, plans, now):
        for plan in plans:
            if plan in self.plans:
                plan['last'] = now
                if plan['next'] <= now:
                    plan['next'] = next_run(plan, now)
        self.save()

    def record(self, entry):
        self.history = [entry, *self.history[:99]]
        self.save()


def update_folder(index, profile, key, stop, progress, confirm=None, vision=None, exclusions=(), *,
                  activity=None, on_oversized=None, restore_disabled=True):
    """Keep prepare/confirmation/commit on one writer thread (SQLite staging affinity)."""
    check_cancel(stop)
    started = time.monotonic()
    prepared = index.prepare(profile, stop, progress, vision=vision, exclusions=exclusions,
                             activity=activity, restore_disabled=restore_disabled)
    try:
        added, changed = prepared.added, prepared.changed
        if key and prepared.pending and confirm and not confirm(index.directory, profile, prepared):
            raise Cancelled()
        check_cancel(stop)
        with (EmbeddingClient(profile, key, vision=vision)
              if key and (prepared.pending or prepared.disabled) else nullcontext()) as api:
            result = index.update(prepared, profile, api, stop, progress, activity=activity)
        stats = (f"新增 {added} 文件 · 修改 {changed} 文件 · 生成 {result.completed:,} 块 · "
                 f"复用 {prepared.reused:,} 块 · 待生成 {result.pending:,} 块 · 失败 {result.failed:,} 块 · "
                 f"跳过 {prepared.skipped:,} 项 · {result.tokens:,} Token"
                 + ("（统计不完整）" if result.usage_missing else "") +
                 f" · {time.monotonic()-started:.1f} 秒")
        issues = [*index.warnings, *(f"{reason}    {path}" for path, reason in prepared.issues)]
        oversized = [(path, reason) for paths, reason in result.oversized for path in paths]
        issues.extend(f"整文件向量化失败 · {reason}    {path}" for path, reason in oversized)
        if oversized and on_oversized:
            on_oversized(oversized)
        if result.issue:
            issues.insert(0, result.issue)
        return stats, issues, result.issue
    finally:
        prepared.close()


def run_batch(data, paths, settings, mode, stop, progress, record, confirm=None, *,
              markers=None, activity=None, on_oversized=None):
    messages, issues = [], []
    profile = settings.profile
    allowed = (mode == 'manual' or (mode == 'schedule' and
               settings.options.get('authorized') == settings.authorization))
    key = settings.api_key if allowed else ''
    for path in compact(paths):
        check_cancel(stop)
        error = ""
        started = time.time()
        try:
            if not path.is_absolute() or not path.is_dir():
                raise OSError("目录无法访问，已保留原索引。")
            index = Index(path, data)
            vision = settings.vision if key and settings.vision.key else None
            exclusions = set() if not markers else {key for key, paused in markers.items()
                                                    if paused and Path(key).is_relative_to(path)}
            stats, details, error = update_folder(index, profile, key, stop, progress, confirm, vision, exclusions,
                                                  activity=activity, on_oversized=on_oversized,
                                                  restore_disabled=mode == "manual")
            issues.extend(details)
        except Cancelled:
            record([started, mode, str(path), "已取消"])
            raise
        except Exception as exc:
            error = str(exc) if isinstance(exc, (OSError, sqlite3.Error, ValueError)) else type(exc).__name__
            issues.append(f"{path}  {error}")
            stats = f"更新失败 · {time.time()-started:.1f} 秒"
        message = (error + "  " if error else "") + stats
        record([started, mode, str(path), message])
        messages.append(message)
    return messages, issues
