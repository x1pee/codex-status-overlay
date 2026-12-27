"""Bounded, read-only historical HUD telemetry; only numeric data/fingerprints cached.

Projected byte offsets delimit each historical turn. Never read from an old turn
through the current EOF or associate an answer by its ordinal position in the UI.
"""
from collections import OrderedDict
from contextlib import closing
import copy
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from quota_estimator import Samples, effort_from_context, effort_key, merge_models

FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
          "reasoning_output_tokens", "total_tokens")
TERMINAL = {"completed", "failed", "interrupted"}
PAGE_SIZE = 64
NEW_ROWS_PER_QUERY = 4
REQUEST_BYTES = 16 * 1024 * 1024
FULL_READ_BYTES = 2 * 1024 * 1024
TAIL_BYTES = 1024 * 1024
BASELINE_BYTES = 64 * 1024
MAX_BASELINE_BYTES = 8 * 1024 * 1024
HEAD_BYTES = 128 * 1024
MAX_RECORD = 256 * 1024
MAX_CACHE = 256
MAX_PERSISTED = 2048
MAX_PERSISTED_BYTES = 4 * 1024 * 1024
MAX_PROJECTED_ROWS = 4096
MAX_PROJECTED_BYTES = 4 * 1024 * 1024
CACHE_VERSION = 2  # Keep unaffected rows. Version worker-family signatures separately.


def normalized_status(value):
    return {"inProgress": "in_progress", "aborted": "interrupted"}.get(value, value)


def epoch(value):
    if isinstance(value, (int, float)):
        return value / 1000 if value > 10_000_000_000 else value
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def iso(value):
    stamp = epoch(value)
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).isoformat().replace("+00:00", "Z") if stamp is not None else None


def normalize_rendered_text(text):
    """The UI exposes rendered link labels/list content, not Markdown targets."""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"(?m)^\s*(?:`{3,}|~{3,})[^\n]*$", "", text)
    text = re.sub(r"(?m)^ {0,3}\[[^\]\n]+\]:\s+\S+[^\n]*$", "", text)
    # Codex exposes a file chip's line number as part of its accessible label.
    # Match that rendered suffix without including the local path itself.
    text = re.sub(
        r"(?<!!)\[([^\]\n]+)\]\((?:<((?:[A-Za-z]:[/\\]|/)[^<>\n]+)>|((?:[A-Za-z]:[/\\]|/)[^()<>\s]+))\)",
        lambda m: m[1] + (f" (line {line[1]})" if (line := re.search(r":([1-9]\d*)$", m[2] or m[3])) else ""),
        text,
    )
    text = re.sub(r"!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)", r"\1", text)
    text = re.sub(r"!?\[([^\]]+)\]\[[^\]]*\]", r"\1", text)
    text = re.sub(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+", "", text)
    return "".join(c.lower() for c in text if c.isalnum())


def fingerprint(text):
    value = normalize_rendered_text(text)
    return dict(match_prefix=value[:160], match_suffix=value[-160:],
                match_length=len(value), match_sha256=hashlib.sha256(value.encode("utf-8")).hexdigest() if value else None)


def counts(value):
    return dict(value) if isinstance(value, dict) and all(isinstance(value.get(k), int) and not isinstance(value[k], bool) and value[k] >= 0 for k in FIELDS) else None


def zero():
    return {k: 0 for k in FIELDS}


def add(a, b):
    return {k: a[k] + b[k] for k in FIELDS}


class BudgetExhausted(Exception):
    pass


class Budget:
    def __init__(self, size=REQUEST_BYTES):
        self.remaining = size
        self.read = 0

    def bytes(self, path, start, end):
        n = max(0, end - start)
        if n > self.remaining:
            raise BudgetExhausted()
        with Path(path).open("rb") as stream:
            stream.seek(start)
            data = stream.read(n)
        self.remaining -= len(data)
        self.read += len(data)
        return data


def records(data, start=0):
    # The first byte is only a known JSONL boundary when the segment begins at 0
    # or at a projected task_started offset. Callers explicitly discard fragments.
    for line in data.splitlines(keepends=True):
        if not line.endswith(b"\n") or len(line) > MAX_RECORD:
            continue
        if not any(k in line for k in (b'"token_count"', b'"token_usage_record"', b'"turn_context"', b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"assistant"')):
            continue
        try:
            value = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(value, dict) and isinstance(value.get("payload"), dict):
            yield value


class HistoricalTelemetry:
    def __init__(self, reader, rollout_factory):
        self.reader = reader
        self.rollout_factory = rollout_factory
        self.attempt_cache = OrderedDict()
        self.row_cache = OrderedDict()
        self.interval_cache = OrderedDict()
        self.replays = OrderedDict()
        self.baseline_cache = OrderedDict()
        self.projected_cache = OrderedDict()
        self.projection_states = OrderedDict()
        self.persisted = OrderedDict()
        self._family_stamps = {}
        self._history_columns = None
        default_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        self.cache_path = (Path(__file__).resolve().parent / "cache" / "history-v1.json"
                           if Path(reader.home).resolve() == default_home
                           else Path(reader.home) / "overlay-history-v1.json")
        self._persist_dirty = False
        self._last_flush = 0
        self._calibration_stat = None
        self._calibration_hash = None
        self._load_persistent()
        self.bytes_read = 0

    def _load_persistent(self):
        try:
            if self.cache_path.stat().st_size > MAX_PERSISTED_BYTES:
                return
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
                return
            for entry in data.get("rows", [])[-MAX_PERSISTED:]:
                if not isinstance(entry, dict) or not isinstance(entry.get("key"), list) or len(entry["key"]) != 9:
                    continue
                value = entry.get("value")
                if not isinstance(entry["key"][-1], int) or not isinstance(entry["key"][-2], int):
                    continue
                if not isinstance(value, dict) or value.get("task_usage_complete") is not True or counts(value.get("task_usage")) is None:
                    continue
                if not all(isinstance(value.get(k), str) and 0 < len(value[k]) <= 160 for k in ("match_prefix", "match_suffix")):
                    continue
                # Older caches folded Persistent into unknown. Re-index only
                # affected Astra entries once, retaining all other warm rows.
                if (not entry.get("effort_version") and
                        "gpt-6.3-astra|unknown" in (value.get("task_usage_by_effort_model") or {})):
                    continue
                self.persisted[tuple(entry["key"])] = entry
        except (OSError, ValueError, TypeError, RecursionError):
            self.persisted.clear()

    def _flush_persistent(self, force=False):
        if not self._persist_dirty or not force and time.monotonic() - self._last_flush < 3:
            return
        try:
            values = list(self.persisted.values())[-MAX_PERSISTED:]
            encoded = json.dumps(dict(version=CACHE_VERSION, rows=values), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            while values and len(encoded) > MAX_PERSISTED_BYTES:
                values = values[max(1, len(values) // 8):]
                encoded = json.dumps(dict(version=CACHE_VERSION, rows=values), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.persisted = OrderedDict((tuple(v["key"]), v) for v in values)
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.cache_path.with_suffix(".tmp")
            temporary.write_bytes(encoded)
            temporary.replace(self.cache_path)
            self._persist_dirty = False
            self._last_flush = time.monotonic()
        except (OSError, ValueError, TypeError):
            pass  # Cache failure cannot disable the live HUD.

    def _family_stamp(self, thread, start, end):
        cache_key = (thread, start, end)
        if cache_key in self._family_stamps:
            return self._family_stamps[cache_key]
        with closing(self.reader.connect("state_5.sqlite")) as c:
            family = [dict(r) for r in c.execute("WITH RECURSIVE family(id) AS (SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? UNION SELECT e.child_thread_id FROM thread_spawn_edges e JOIN family f ON e.parent_thread_id=f.id) SELECT t.id,t.rollout_path FROM family f LEFT JOIN threads t ON t.id=f.id WHERE t.id IS NULL OR (t.created_at<=? AND t.updated_at>=?) ORDER BY t.id LIMIT 65", (thread, end, int(start)))]
        signature = []
        if not family:
            # Hash of the same empty signature used by older caches.
            stamp=hashlib.sha256(b"[]").hexdigest()
            self._family_stamps[cache_key]=stamp
            return stamp
        with closing(self.reader.connect("thread_history_1.sqlite")) as c:
            columns = self._columns(c)
            end_field = "rollout_end_byte_offset" if "rollout_end_byte_offset" in columns else "NULL"
            for child in family:
                try:
                    stat = Path(child["rollout_path"]).stat()
                    turns = [dict(v) for v in c.execute("SELECT turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset,rollout_ordinal," + end_field + " AS projected_end_offset FROM thread_turns WHERE thread_id=? AND started_at<=? AND (completed_at IS NULL OR completed_at>=?) ORDER BY rollout_ordinal LIMIT 65", (child["id"], end, start))]
                    if len(turns) > 64 or any(normalized_status(v["status"]) not in TERMINAL or v["completed_at"] is None for v in turns):
                        return None  # Do not freeze a still-flushing child.
                    for turn in turns:
                        bound = turn.pop("projected_end_offset")
                        if not isinstance(bound, int):
                            newer = c.execute("SELECT rollout_byte_offset FROM thread_turns WHERE thread_id=? AND rollout_ordinal>? ORDER BY rollout_ordinal LIMIT 1", (child["id"], turn["rollout_ordinal"])).fetchone()
                            bound = newer[0] if newer else stat.st_size
                        if stat.st_size < bound:
                            return None
                        turn["sealed_end"] = bound
                    signature.append((child["id"], child["rollout_path"], stat.st_dev, stat.st_ino, turns))
                except (OSError, TypeError):
                    return None
        # Reindex only worker families that predate root-turn filtering.
        if signature:signature.insert(0,"per-root-worker-usage-v1")
        stamp = hashlib.sha256(json.dumps(signature, separators=(",", ":")).encode()).hexdigest()
        self._family_stamps[cache_key] = stamp
        return stamp

    def _persist_row(self, thread, selected, key, value, model):
        completed = epoch(selected.get("completed_at"))
        if (value.get("task_usage_complete") is not True or counts(value.get("task_usage")) is None
                or not isinstance(selected.get("end_offset"), int) or completed is None
                or time.time() - completed < 5 or not value.get("match_prefix") or not value.get("match_suffix")):
            return
        # The cache stores no raw messages, tool outputs or quota calibration.
        fields = ("thread_id", "turn_id", "turn_status", "started_at", "completed_at", "duration_ms",
                  "task_elapsed_ms", "task_first_started_at", "task_attempt_ids", "task_attempt_count",
                  "task_usage", "task_usage_lower_bound", "task_usage_complete", "task_usage_by_model", "task_usage_by_effort_model",
                  "_meters", "subagent_count", "rollout_ordinal", "match_prefix", "match_suffix", "match_length",
                  "match_sha256", "match_source", "warnings")
        stored = {k: value.get(k) for k in fields}
        if value.get("history_proof_source") == "current_snapshot_exact_match":
            stored["history_proof_source"] = value["history_proof_source"]
            stored.update({k: copy.deepcopy(v) for k, v in value.items() if k.startswith("quota_estimate_")})
        stamp = self._family_stamp(thread["id"], epoch(value["task_first_started_at"]), completed)
        if stamp is None:
            return
        entry = dict(key=list(key), value=stored, model=model, family=stamp, effort_version=1, meter_version=5)
        if stored.get("history_proof_source"):
            entry["calibration"] = self._calibration_stamp()
        if self.persisted.get(key) == entry:
            return
        self.persisted[key] = entry
        self.persisted.move_to_end(key)
        while len(self.persisted) > MAX_PERSISTED:
            self.persisted.popitem(last=False)
        self._persist_dirty = True

    def _calibration_stamp(self):
        """No repeated calibration reads for unchanged cache snapshots."""
        try:
            path = Path(__file__).with_name("quota-calibration.json")
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if self._calibration_stat != identity:
                self._calibration_hash = hashlib.sha256(path.read_bytes()).hexdigest() if stat.st_size <= 16384 else None
                self._calibration_stat = identity
            return self._calibration_hash
        except OSError:
            return None

    def _restore_row(self, thread, key, confidence):
        entry = self.persisted.get(key)
        if entry is None:
            return None
        raw = entry["value"]
        if thread.get("model_provider") in ("openai","token88"):
            version=entry.get("meter_version")
            if version not in (3,4,5):
                return None
            if version<5 and thread.get("model_provider")=="openai" and any(
                    not isinstance(m,dict) or m.get("plan") in (None,"unknown")
                    for m in raw.get("_meters") or [{}]):
                return None
            # v3 conflated a moving reset timestamp with all other failures.
            # Re-read just these affected rows and retain healthy cached answers.
            if version==3 and any(isinstance(m,dict) and m.get("invalid") for m in raw.get("_meters") or []):
                return None
        stamp = self._family_stamp(thread["id"], epoch(raw.get("task_first_started_at")), epoch(raw.get("completed_at")))
        if stamp is None or entry.get("family") != stamp:
            return None
        # A sealed interval may survive append growth, but never a truncation.
        if Path(thread["rollout_path"]).stat().st_size < key[-1]:
            return None
        value = dict(entry["value"], source_confidence=confidence, error=None, running=False,
                     title=thread.get("name") or thread.get("title"))
        if value.get("history_proof_source") and (entry.get("calibration") is None or entry["calibration"] != self._calibration_stamp()):
            value = {k: v for k, v in value.items() if not k.startswith("quota_estimate_")}
        value = self.reader.quota.prior(value, entry.get("model"))
        self._remember(self.row_cache, key, value)
        return value

    @staticmethod
    def _current_proof(value, current):
        """Use an observed complete snapshot only for this exact final task.

        Bounded historical ranges can lose a middle model context while an
        incremental current reader has already proved it. Equal counters and
        active elapsed time are mandatory; another turn can never donate data.
        """
        if not isinstance(current, dict) or value.get("match_projected") is not True:
            return value
        if (current.get("thread_id") != value.get("thread_id") or current.get("turn_id") != value.get("turn_id")
                or normalized_status(current.get("turn_status")) not in TERMINAL
                or normalized_status(current.get("turn_status")) != normalized_status(value.get("turn_status"))
                or current.get("error") or current.get("source_confidence") == "unknown"
                or current.get("task_usage_complete") is not True or current.get("task_chain_usage_complete") is not True
                or value.get("task_usage_complete") is not True):
            return value
        known = counts(value.get("task_usage"))
        observed = counts(current.get("task_usage"))
        elapsed = current.get("task_elapsed_ms")
        if (known is None or observed != known or not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool)
                or not math.isfinite(elapsed) or elapsed < 0 or elapsed != value.get("task_elapsed_ms")):
            return value
        for key in ("match_prefix", "match_suffix"):
            if not value.get(key) or current.get(key) is not None and current.get(key) != value.get(key):
                return value
        if isinstance(current.get("task_attempt_ids"), list) and current["task_attempt_ids"] != value.get("task_attempt_ids"):
            return value
        models = current.get("task_usage_by_model")
        if not isinstance(models, dict) or models.get("unknown") or len(models) > 64 or any(counts(v) is None for v in models.values()):
            return value
        total = zero()
        for part in models.values():
            total = add(total, part)
        if total != known:
            return value
        percent = current.get("quota_estimate_percent")
        if percent is not None and (not isinstance(percent, (int, float)) or isinstance(percent, bool) or not math.isfinite(percent) or percent < 0):
            return value
        result = dict(value)
        result.update(task_usage_by_model=copy.deepcopy(models), history_proof_source="current_snapshot_exact_match")
        if (current.get("task_attempt_ids") == value.get("task_attempt_ids")
                and current.get("_meters") and all(isinstance(m,dict) for m in current["_meters"])):
            result["_meters"]=copy.deepcopy(current["_meters"])
        if current.get("task_usage_by_effort_model"):
            result["task_usage_by_effort_model"]=copy.deepcopy(current["task_usage_by_effort_model"])
            if current.get("effort_breakdown"):result["effort_breakdown"]=copy.deepcopy(current["effort_breakdown"])
        result.update({k: copy.deepcopy(v) for k, v in current.items() if k.startswith("quota_estimate_")})
        return result

    @staticmethod
    def _remember(cache, key, value):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > MAX_CACHE:
            cache.popitem(last=False)
        return value

    @staticmethod
    def _row_key(thread, row):
        path = Path(thread["rollout_path"])
        stat = path.stat()
        return (thread["id"], str(path), stat.st_dev, stat.st_ino, row["turn_id"],
                row.get("status"), row.get("duration_ms"),
                row.get("rollout_byte_offset"), row.get("end_offset"))

    def _columns(self, connection):
        if self._history_columns is None:
            self._history_columns = {r[1] for r in connection.execute("PRAGMA table_info(thread_turns)")}
        return self._history_columns

    def _metadata(self, thread, before=None, limit=PAGE_SIZE):
        """A single newer boundary is included even on a historical page."""
        with closing(self.reader.connect("thread_history_1.sqlite")) as c:
            end_field = "rollout_end_byte_offset" if "rollout_end_byte_offset" in self._columns(c) else "NULL"
            root_field = "root_turn_id" if "root_turn_id" in self._columns(c) else "NULL"
            where = "thread_id=?"
            args = [thread]
            if before is not None:
                where += " AND rollout_ordinal<?"
                args.append(before)
            rows = [dict(r) for r in c.execute("SELECT turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset,rollout_ordinal," + end_field + " AS projected_end_offset," + root_field + " AS root_turn_id FROM thread_turns WHERE " + where + " ORDER BY rollout_ordinal DESC LIMIT ?", args + [limit + 66])]
            newer = c.execute("SELECT rollout_byte_offset FROM thread_turns WHERE thread_id=? AND rollout_ordinal>=? ORDER BY rollout_ordinal LIMIT 1", (thread, before)).fetchone() if before is not None else None
        following = newer[0] if newer else None
        for row in rows:
            projected = row.get("projected_end_offset")
            row["end_offset"] = projected if isinstance(projected, int) and projected >= row["rollout_byte_offset"] and (following is None or projected <= following) else following
            following = row["rollout_byte_offset"]
        return rows

    @staticmethod
    def _wanted_matches(request):
        values = request.get("history_matches")
        if not isinstance(values, list):
            return set()
        pairs = set()
        for value in values[:8]:
            if not isinstance(value, dict):
                continue
            a, b = value.get("match_prefix"), value.get("match_suffix")
            if isinstance(a, str) and isinstance(b, str) and 0 < len(a) <= 160 and 0 < len(b) <= 160:
                pairs.add((a, b))
        return pairs

    def _projected_matches(self, thread, request):
        """Find the visible final item directly in SQLite, before numeric paging.

        Only the selected chat is indexed. Raw text is never retained in caches;
        a changed final-item revision invalidates its rendered-text fingerprint.
        """
        wanted = self._wanted_matches(request)
        if not wanted:
            return [], False, 0
        scanned = 0
        pending = False
        try:
            with closing(self.reader.connect("thread_history_1.sqlite")) as c:
                if "final_agent_item_id" not in self._columns(c):
                    return [], False, 0
                # The item primary key includes turn_id. Without it SQLite can
                # rescan the whole chat's items for every completed turn.
                signature = tuple(c.execute("SELECT COUNT(*),MAX(i.updated_at_ordinal) FROM thread_turns t JOIN thread_items i ON i.thread_id=t.thread_id AND i.turn_id=t.turn_id AND i.item_id=t.final_agent_item_id WHERE t.thread_id=? AND t.status IN ('completed','failed','interrupted')", (thread,)).fetchone())
                cached = self.projection_states.get(thread)
                if cached is not None and cached[0] == signature:
                    rows = cached[1]
                else:
                    rows = [dict(r) for r in c.execute("SELECT t.turn_id,t.rollout_ordinal,i.item_id,i.updated_at_ordinal,length(CAST(i.item_json AS BLOB)) AS item_bytes FROM thread_turns t JOIN thread_items i ON i.thread_id=t.thread_id AND i.turn_id=t.turn_id AND i.item_id=t.final_agent_item_id WHERE t.thread_id=? AND t.status IN ('completed','failed','interrupted') ORDER BY t.rollout_ordinal DESC LIMIT ?", (thread, MAX_PROJECTED_ROWS))]
                    self.projection_states[thread] = (signature, rows)
                    self.projection_states.move_to_end(thread)
                    while len(self.projection_states) > 4:
                        self.projection_states.popitem(last=False)
                matches = []
                for row in rows:
                    key = (thread, row["turn_id"], row["item_id"], row["updated_at_ordinal"])
                    value = self.projected_cache.get(key)
                    if value is None:
                        size = row["item_bytes"]
                        if not isinstance(size, int) or size > MAX_RECORD:
                            value = {}
                        elif scanned + size > MAX_PROJECTED_BYTES:
                            pending = True
                            continue
                        else:
                            item = c.execute("SELECT item_json FROM thread_items WHERE thread_id=? AND turn_id=? AND item_id=? AND updated_at_ordinal IS ?", key).fetchone()
                            if item is None:
                                pending = True
                                continue
                            scanned += size
                            try:
                                message = json.loads(item[0])
                                value = fingerprint(message.get("text")) if isinstance(message, dict) and message.get("type") == "agentMessage" else {}
                            except (ValueError, TypeError):
                                value = {}
                        self.projected_cache[key] = value
                        self.projected_cache.move_to_end(key)
                        while len(self.projected_cache) > MAX_PROJECTED_ROWS:
                            self.projected_cache.popitem(last=False)
                    if (value.get("match_prefix"), value.get("match_suffix")) in wanted:
                        matches.append(dict(row, **value))
                # All duplicates are labelled before bounding the response.
                for row in matches:
                    pair = row["match_prefix"], row["match_suffix"]
                    row["match_ambiguous"] = sum((v["match_prefix"], v["match_suffix"]) == pair for v in matches) > 1
                return matches[:8], pending, scanned
        except (sqlite3.Error, ValueError, TypeError):
            return [], False, scanned

    def _baseline(self, path, start, budget):
        stat = Path(path).stat()
        key = (str(path), stat.st_dev, stat.st_ino, start)
        cached = self.baseline_cache.get(key)
        if cached is not None:
            return cached
        if not start:
            # File offset zero is not proof of a fresh counter: imported or
            # truncated histories can begin with an already accumulated total.
            # A matching first generation is the same proof used by Rollout.
            head = budget.bytes(path, 0, min(Path(path).stat().st_size, HEAD_BYTES))
            for e in records(head):
                p = e["payload"]
                if e.get("type") == "event_msg" and p.get("type") == "token_count":
                    info = p.get("info")
                    current = counts(info.get("total_token_usage")) if isinstance(info, dict) else None
                    last = counts(info.get("last_token_usage")) if isinstance(info, dict) else None
                    result = (zero() if current is not None and current == last else None), None
                    return self._remember(self.baseline_cache, key, result)
            return None, None
        # Match the live reader's quick path, charging each byte only once.
        # Keep the seam until a complete counter line is available.
        floor=max(0,start-MAX_BASELINE_BYTES)
        pos=start
        size=BASELINE_BYTES
        recent=b""
        while pos>floor:
            lo=max(floor,pos-size)
            chunk=budget.bytes(path,lo,pos)
            if len(chunk)!=pos-lo:raise BudgetExhausted()
            recent=chunk+recent
            data=recent.partition(b"\n")[2] if lo else recent
            for line in reversed(data.split(b"\n")):
                if len(line)>MAX_RECORD or b'"token_count"' not in line:continue
                for e in records(line+b"\n"):
                    p=e["payload"]
                    if e.get("type")!="event_msg" or p.get("type")!="token_count":continue
                    info=p.get("info")
                    u=counts(info.get("total_token_usage")) if isinstance(info,dict) else None
                    if u is not None:
                        return self._remember(self.baseline_cache,key,(u,epoch(e.get("timestamp"))))
            pos=lo
            size*=4
        return self._remember(self.baseline_cache, key, (None, None))

    def _segments(self, path, row, budget):
        size = Path(path).stat().st_size
        start = row.get("rollout_byte_offset")
        end = row.get("end_offset")
        if not isinstance(start, int) or start < 0 or start > size:
            raise ValueError("historical_offset_unavailable")
        end = min(end, size) if isinstance(end, int) and end >= start else size
        # A normal completed task can exceed the tail window by a small amount.
        # Read modest intervals completely so their model mix is proven, while
        # retaining the same per-request budget and warm zero-read cache.
        full = end - start <= FULL_READ_BYTES
        if full:
            return start, end, list(records(budget.bytes(path, start, end))), True
        head = budget.bytes(path, start, min(end, start + HEAD_BYTES))
        lo = max(start, end - TAIL_BYTES)
        tail = budget.bytes(path, lo, end)
        if lo > start:
            tail = tail.partition(b"\n")[2]
        # Prefix supplies model/lifecycle only; numeric endpoints are from the
        # tail, preventing duplicated overlapping generations.
        prefix = [e for e in records(head) if e.get("type") == "turn_context"]
        return start, end, prefix + list(records(tail)), False

    def _attempt(self, path, row, budget):
        stat = Path(path).stat()
        key = (str(path), stat.st_dev, stat.st_ino, row["turn_id"], row.get("rollout_byte_offset"), row.get("end_offset"), row.get("status"), row.get("duration_ms"))
        cached = self.attempt_cache.get(key)
        if cached is not None:
            return cached
        start, end, events, full = self._segments(path, row, budget)
        baseline, _ = self._baseline(path, start, budget)
        r = self.rollout_factory(path)
        r.session_usage = baseline
        r.initial_baseline = baseline
        r.turn_id = row["turn_id"]
        r._turn_countable = baseline is not None
        r.coverage_partial = not full
        text = ""
        text_source = None
        for e in events:
            p = e["payload"]
            kind = p.get("type")
            if e.get("type") == "event_msg" and kind in ("task_started", "task_complete", "turn_aborted") and p.get("turn_id") not in (None, row["turn_id"]):
                continue
            if e.get("type") == "event_msg" and kind == "task_started":
                # Rollout's duplicate-start guard intentionally preserves the
                # baseline set above, while normal lifecycle comes from SQLite.
                continue
            r.consume(e)
            if e.get("type") == "event_msg" and kind == "task_complete" and isinstance(p.get("last_agent_message"), str):
                text = p["last_agent_message"]
                text_source = "task_complete"
            elif text_source != "task_complete" and e.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "assistant" and p.get("phase") == "final_answer":
                text = "".join(part.get("text", "") for part in p.get("content", []) if isinstance(part, dict) and isinstance(part.get("text"), str))
                text_source = "final_answer"
        exact = r.endpoint_usage()
        if not full and not any(e.get("type") == "event_msg" and e["payload"].get("type") == "token_count"
                                and isinstance(e["payload"].get("info"), dict)
                                and counts(e["payload"]["info"].get("total_token_usage")) is not None for e in events):
            # The unchanged baseline is not a terminal endpoint. A large tool
            # record may leave all actual token events before the bounded tail.
            exact = None
            r.warn("historical_endpoint_outside_bounded_range")
        lower = exact or r.lower_bound()
        models = dict(r.model_usage()) if exact is not None and full else {"unknown": exact} if exact is not None else None
        efforts=dict(r.effort_usage()) if exact is not None and full else {"unknown|unknown":exact} if exact is not None else None
        result = dict(usage=exact, lower_bound=lower, models=models, efforts=efforts, model=r.model,
                      meter=r.meter.value() if full else None,
                      silent=r.silent_baseline() if full else None,
                      confirmed=r.confirmed_before if full else None,
                      warnings=list(r.warnings), range_complete=full,
                      match_source=text_source, **fingerprint(text))
        if not full:
            result["warnings"].append("historical_cumulative_contract_assumed_for_unread_middle; model_breakdown_unknown")
        # Terminal projections sometimes precede the final record flush. Missing
        # text on a just-finished turn gets a short retry instead of a stale cache.
        completed = epoch(row.get("completed_at"))
        if text or completed is not None and time.time() - completed > 30:
            self._remember(self.attempt_cache, key, result)
        return result

    def _recover_attempt(self,path,row,old,budget):
        """Refine a visible long answer in slices. Never infer its model from the chat."""
        if old.get("range_complete"):return old
        start=row.get("rollout_byte_offset")
        stat=Path(path).stat()
        end=row.get("end_offset") or stat.st_size
        key=(str(path),stat.st_dev,stat.st_ino,row["turn_id"],start,end)
        if key not in self.replays:
            probe=self.rollout_factory(path)
            probe.turn_id=row["turn_id"]
            probe.initial_baseline,_=self._baseline(path,start,budget)
            self._remember(self.replays,key,probe)
        probe=self.replays[key]
        if isinstance(probe,dict):return probe
        if budget.remaining<MAX_RECORD:raise BudgetExhausted()
        before=probe.bytes_read
        ok=probe.recover(start,end,min(8*1024*1024,budget.remaining))
        used=probe.bytes_read-before
        budget.read+=used
        budget.remaining-=used
        if not ok and used and probe.replay and probe.replay.offset<end:raise BudgetExhausted()
        result=old
        if (ok and (old["usage"] is None or probe.turn_usage==old["usage"] or probe.endpoint_usage()==old["usage"])
                and probe.model_usage() and "unknown" not in probe.model_usage()):
            result=dict(old,usage=probe.endpoint_usage(),lower_bound=probe.endpoint_usage(),
                        models=probe.model_usage(),efforts=probe.effort_usage(),
                        meter=probe.meter.value(),confirmed=probe.confirmed_before,model=probe.model,
                        range_complete=True,warnings=list(probe.warnings))
        return self._remember(self.replays,key,result)

    def _family_interval(self, row, start, end, budget, roots):
        """Count child deltas inside the selected root interval, never lifetime."""
        key = (row["id"], start, end, tuple(sorted(roots)))
        cached = self.interval_cache.get(key)
        if cached is not None:
            return cached
        with closing(self.reader.connect("thread_history_1.sqlite")) as c:
            turns = [dict(r) for r in c.execute("SELECT turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset,rollout_ordinal FROM thread_turns WHERE thread_id=? AND started_at<=? AND (completed_at IS NULL OR completed_at>=?) ORDER BY rollout_ordinal LIMIT 65", (row["id"], end, start))]
            if not turns:
                # No projected activity during this root turn is positive
                # evidence of no overlap only for fully covered child history.
                count = c.execute("SELECT COUNT(*) FROM thread_turns WHERE thread_id=?", (row["id"],)).fetchone()[0]
                if count:
                    return zero(), {}, {}, None
                return None, None, None, "child_history_unavailable"
            if len(turns) > 64:
                return None, None, None, "child_interval_too_many_turns"
            next_row = c.execute("SELECT rollout_byte_offset FROM thread_turns WHERE thread_id=? AND rollout_ordinal>? ORDER BY rollout_ordinal LIMIT 1", (row["id"], turns[-1]["rollout_ordinal"])).fetchone()
        # The same delta and root filtering rules serve both live and old
        # workers. Store only numeric events and continue with the next budget.
        path=row["rollout_path"]
        stat=Path(path).stat()
        first=turns[0]["rollout_byte_offset"]
        stop=min(next_row[0],stat.st_size) if next_row else stat.st_size
        if not isinstance(first,int) or first<0 or first>stop:
            return None,None,None,"child_offset_unavailable"
        replay_key=("child",key,stat.st_dev,stat.st_ino,first,stop)
        reader=self.replays.get(replay_key)
        if reader is None:
            reader=Samples(path,start)
            reader.offset=first
            reader.from_beginning=not first or row["created_at"]>=start
            if first and row["created_at"]<start:
                base,stamp=self._baseline(path,first,budget)
                if base is not None and stamp is not None:
                    reader.samples.append(dict(usage=base,time=stamp,last=None,limit=None))
            self._remember(self.replays,replay_key,reader)
        before=reader.bytes_read
        reader.scan(stop,budget.remaining)
        used=reader.bytes_read-before
        budget.remaining-=used
        budget.read+=used
        if reader.pending:
            if used or budget.remaining<MAX_RECORD:raise BudgetExhausted()
            return None,None,None,"child_unsealed_record"
        efforts={}
        value,models,error=reader.interval_details(start,end,row["created_at"],efforts,roots)
        self.replays.pop(replay_key,None)
        return self._remember(self.interval_cache,key,(value,models,efforts,error))

    @staticmethod
    def _needs_replay(value):
        # A first turn may have no previous counter or no usage event in its
        # tail. A projected match can also prove the model but lack the meter.
        return (value is not None and not value.get("_replay_checked") and
                ((value.get("task_usage_by_model") or {}).get("unknown") is not None
                 or None in (value.get("_meters") or [])))

    def _row(self, thread, selected, rows, confidence, budget, visible=False):
        key = self._row_key(thread, selected)
        restored = self.row_cache.get(key)
        if restored is None:restored = self._restore_row(thread, key, confidence)
        refine = visible and self._needs_replay(restored)
        if restored is not None and not refine and (not visible or "task_usage_by_effort_model" in restored):
            return restored
        index = next(i for i, r in enumerate(rows) if r["turn_id"] == selected["turn_id"])
        attempts = [selected]
        chain_truncated = False
        for previous in rows[index + 1:]:
            if normalized_status(previous["status"]) not in ("failed", "interrupted"):
                break
            if len(attempts) >= 64:
                chain_truncated = True
                break
            attempts.append(previous)
        attempts.reverse()
        snapshots = [self._attempt(thread["rollout_path"], row, budget) for row in attempts]
        if refine:
            snapshots=[self._recover_attempt(thread["rollout_path"],a,snapshot,budget) for a,snapshot in zip(attempts,snapshots)]
        latest = snapshots[-1]
        durations = []
        for row in attempts:
            duration = row.get("duration_ms")
            if not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration < 0:
                a, b = epoch(row.get("started_at")), epoch(row.get("completed_at"))
                duration = max(0, round((b - a) * 1000)) if a is not None and b is not None else None
            durations.append(duration)
        aggregate = zero()
        lower = zero()
        models = {}
        efforts = {}
        complete = not chain_truncated
        from telemetry import proven_empty_attempts
        silent=proven_empty_attempts(attempts,
            {a["turn_id"]:s.get("silent") for a,s in zip(attempts,snapshots)},
            {a["turn_id"]:s.get("confirmed") for a,s in zip(attempts,snapshots)})
        for attempt,snapshot in zip(attempts,snapshots):
            if attempt["turn_id"] in silent:continue
            if snapshot["usage"] is None:
                complete = False
            else:
                aggregate = add(aggregate, snapshot["usage"])
            if snapshot["lower_bound"] is not None:
                lower = add(lower, snapshot["lower_bound"])
            for name, value in (snapshot["models"] or {}).items():
                models[name] = add(models.get(name, zero()), value)
            merge_models(efforts,snapshot["efforts"] or {})
        warnings = [w for snapshot in snapshots for w in snapshot["warnings"]]
        if chain_truncated:
            warnings.append("historical_retry_chain_exceeds_bound")
        start = epoch(attempts[0].get("started_at"))
        end = epoch(selected.get("completed_at"))
        family_count = 0
        if start is not None and end is not None:
            with closing(self.reader.connect("state_5.sqlite")) as c:
                family = [dict(r) for r in c.execute("WITH RECURSIVE family(id) AS (SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? UNION SELECT e.child_thread_id FROM thread_spawn_edges e JOIN family f ON e.parent_thread_id=f.id) SELECT t.id,t.rollout_path,t.created_at,t.updated_at FROM family f LEFT JOIN threads t ON t.id=f.id WHERE t.id IS NULL OR (t.created_at<=? AND t.updated_at>=?) LIMIT 65", (thread["id"], end, int(start)))]
            if len(family) > 64 or any(r["id"] is None for r in family):
                complete = False
                warnings.append("historical_family_metadata_incomplete_or_bound_exceeded")
            else:
                roots={a["turn_id"] for a in attempts}|{a.get("root_turn_id") for a in attempts if a.get("root_turn_id")}
                for child in family:
                    if child["id"]==thread["id"] or child["created_at"] > end or child["updated_at"] < int(start):
                        continue
                    try:
                        value, child_models, child_efforts, error = self._family_interval(child, start, end, budget, roots)
                    except (OSError, ValueError, TypeError) as exc:
                        value, child_models, child_efforts, error = None, None, None, type(exc).__name__
                    if value is None:
                        complete = False
                        warnings.append("historical_family_usage_incomplete:" + str(error))
                    else:
                        aggregate = add(aggregate, value)
                        lower = add(lower, value)
                        for name, usage in child_models.items():
                            models[name] = add(models.get(name, zero()), usage)
                        merge_models(efforts,child_efforts)
                        if value["total_tokens"]:
                            family_count += 1
        else:
            complete = False
            warnings.append("historical_task_interval_unknown")
        result = dict(thread_id=thread["id"], turn_id=selected["turn_id"], title=thread.get("name") or thread.get("title"),
                      turn_status=normalized_status(selected["status"]), running=False,
                      started_at=iso(selected.get("started_at")), completed_at=iso(selected.get("completed_at")),
                      duration_ms=durations[-1], task_elapsed_ms=sum(durations) if not chain_truncated and all(d is not None for d in durations) else None,
                      task_first_started_at=iso(attempts[0].get("started_at")),
                      task_attempt_ids=[a["turn_id"] for a in attempts], task_attempt_count=len(attempts),
                      task_usage=aggregate if complete else None,
                      task_usage_lower_bound=lower if any(lower.values()) or complete else None,
                      task_usage_complete=complete, task_usage_by_model=models if complete else None,
                      task_usage_by_effort_model=efforts if complete else None,
                      _meters=[s.get("meter") for a,s in zip(attempts,snapshots) if a["turn_id"] not in silent] if not chain_truncated else [],
                      subagent_count=family_count, quota_estimate_percent=None,
                      source_confidence=confidence, error=None, warnings=list(dict.fromkeys(warnings)),
                      rollout_ordinal=selected["rollout_ordinal"],
                      **{k: latest[k] for k in ("match_prefix", "match_suffix", "match_length", "match_sha256", "match_source")})
        if restored is not None and not complete:
            result=dict(restored,task_usage_by_effort_model=None)
        if refine:result["_replay_checked"]=True
        result = self.reader.quota.prior(result, latest["model"])
        completed = epoch(selected.get("completed_at"))
        budget_incomplete = any("BudgetExhausted" in warning for warning in warnings)
        if not budget_incomplete and (latest["match_prefix"] or completed is not None and time.time() - completed > 30):
            self._remember(self.row_cache, key, result)
            self._persist_row(thread, selected, key, result, latest["model"])
        return result

    def query(self, thread, request, confidence, current=None):
        self._family_stamps = {}
        budget = Budget()
        before = request.get("history_before_ordinal")
        before = before if isinstance(before, int) and not isinstance(before, bool) and before >= 0 else None
        limit = request.get("history_limit", PAGE_SIZE)
        limit = min(PAGE_SIZE, max(1, limit)) if isinstance(limit, int) and not isinstance(limit, bool) else PAGE_SIZE
        result = dict(history_rows=[], history_pending=False, history_next_before_ordinal=None, history_error=None,
                      history_projection_pending=False, history_projection_bytes_read=0)
        try:
            matched, projection_pending, projected_bytes = self._projected_matches(thread["id"], request)
            result.update(history_projection_pending=projection_pending, history_projection_bytes_read=projected_bytes)
            wanted_pairs = self._wanted_matches(request)
            # Legacy hosts may lack final-agent projections. Previously indexed
            # disk entries can still resolve a visible answer outside this page.
            if wanted_pairs:
                existing = {v["turn_id"] for v in matched}
                path = Path(thread["rollout_path"])
                stat = path.stat()
                identity = (thread["id"], str(path), stat.st_dev, stat.st_ino)
                ambiguities = {}
                for entry in self.persisted.values():
                    v = entry["value"]
                    pair = v.get("match_prefix"), v.get("match_suffix")
                    if tuple(entry["key"][:4]) == identity and pair in wanted_pairs:
                        ambiguities.setdefault(pair, set()).add(v.get("turn_id"))
                for entry in self.persisted.values():
                    v = entry["value"]
                    if tuple(entry["key"][:4]) == identity and v.get("thread_id") == thread["id"] and (v.get("match_prefix"), v.get("match_suffix")) in wanted_pairs and v.get("turn_id") not in existing:
                        matched.append(dict(v, match_projected=False, persisted_key=entry["key"]))
                        existing.add(v["turn_id"])
                        if len(matched) >= 8:
                            break
                for value in matched:
                    pair = value["match_prefix"], value["match_suffix"]
                    if len(ambiguities.get(pair, ())) > 1 or sum((v["match_prefix"], v["match_suffix"]) == pair for v in matched) > 1:
                        value["match_ambiguous"] = True
            loaded = 0
            returned = set()
            for projected in matched[:8]:
                scope = self._metadata(thread["id"], before=projected["rollout_ordinal"] + 1, limit=1)
                if not scope or scope[0]["turn_id"] != projected["turn_id"] or normalized_status(scope[0]["status"]) not in TERMINAL:
                    continue
                selected = scope[0]
                key = self._row_key(thread, selected)
                if "persisted_key" in projected and tuple(projected["persisted_key"]) != key:
                    continue
                if key not in self.row_cache:
                    self._restore_row(thread, key, confidence)
                cached_value = self.row_cache.get(key)
                needs_read = cached_value is None or "task_usage_by_effort_model" not in cached_value
                if needs_read and loaded >= NEW_ROWS_PER_QUERY:
                    result["history_pending"] = True
                    if cached_value is None:continue
                    value = cached_value
                else:
                    loaded += int(needs_read)
                    try:
                        value = self._row(thread, selected, scope, confidence, budget, visible=True)
                    except BudgetExhausted:
                        result["history_pending"] = True
                        if cached_value is None:break
                        value = cached_value
                stable = key in self.row_cache
                # SQLite final_agent_item_id is an independent exact identity
                # proof, including final text absent from a bounded JSONL tail.
                updates = {k: projected[k] for k in ("match_prefix", "match_suffix", "match_length", "match_sha256") if k in projected}
                value = dict(value, **updates)
                value["match_projected"] = projected.get("match_projected", True)
                value["match_ambiguous"] = projected.get("match_ambiguous", False)
                value["match_projection_complete"] = not projection_pending
                if value["match_projected"]:
                    value["match_source"] = "sqlite_final_agent_item"
                value = self._current_proof(value, current)
                if stable:
                    self._remember(self.row_cache, key, value)
                models = value.get("task_usage_by_model") or {}
                proven = [m for m, u in models.items() if m != "unknown" and u.get("total_tokens")]
                model = proven[0] if len(proven) == 1 and not models.get("unknown") else None
                if stable:self._persist_row(thread, selected, key, value, model)
                result["history_rows"].append(value)
                returned.add(selected["turn_id"])
                if not stable or self._needs_replay(value):
                    result["history_pending"] = True
            # For a HUD request only the visible answers matter. A proven
            # match must not trigger dozens of unrelated family-cache lookups.
            targeted = request.get("history_visible_only") is True and bool(wanted_pairs)
            resolved = {(v["match_prefix"], v["match_suffix"]) for v in result["history_rows"]
                        if v.get("match_projected") and v.get("match_projection_complete")}
            all_visible = targeted and wanted_pairs <= resolved
            defer_page = bool(returned) and (not targeted or projection_pending or loaded > 0)
            rows = [] if all_visible else self._metadata(thread["id"], before, limit)
            page = [r for r in rows[:limit] if normalized_status(r["status"]) in TERMINAL]
            wanted = request.get("history_turn_ids")
            if isinstance(wanted, list):
                wanted = {v for v in wanted[:PAGE_SIZE] if isinstance(v, str)}
                page.sort(key=lambda r: r["turn_id"] not in wanted)
            for row in page:
                if row["turn_id"] in returned:
                    continue
                key = self._row_key(thread, row)
                if key not in self.row_cache:
                    self._restore_row(thread, key, confidence)
                if key not in self.row_cache:
                    if defer_page:
                        # Deliver already resolved visible answers immediately;
                        # unrelated page prefetch must not add a cold-log stall.
                        result["history_pending"] = True
                        continue
                    if loaded >= NEW_ROWS_PER_QUERY:
                        result["history_pending"] = True
                        continue
                    loaded += 1
                try:
                    value = self._row(thread, row, rows, confidence, budget)
                except BudgetExhausted:
                    result["history_pending"] = True
                    break
                result["history_rows"].append(value)
                if key not in self.row_cache:
                    result["history_pending"] = True
            if len(rows) > limit and rows:
                result["history_next_before_ordinal"] = rows[limit - 1]["rollout_ordinal"]
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            result["history_error"] = "historical_telemetry_unavailable:" + type(exc).__name__
        self.bytes_read += budget.read
        result["history_bytes_read"] = budget.read
        self._flush_persistent()
        return result

    def cached_fingerprint(self, thread, turn):
        for value in reversed(self.row_cache.values()):
            if value["thread_id"] == thread and value["turn_id"] == turn:
                return {k: value[k] for k in ("match_prefix", "match_suffix", "match_length", "match_sha256", "match_source")}
        return {}
