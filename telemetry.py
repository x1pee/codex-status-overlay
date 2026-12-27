"""Read-only Codex Desktop telemetry. No network or full chat text is retained.

Requested historical HUD rows retain only bounded normalized answer fingerprints
in memory, allowing exact UI matching without storing message text on disk.

Protocol: one request per stdin line, one JSON result per stdout line with --serve.
Use an exact thread_id, or an exact unique threads.name/title. All token counts
cover this thread only: cached input is part of input; reasoning is part of output.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import datetime as dt
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
from hud_billing import Meter, Billing
from quota_estimator import TurnRecords, QuotaEstimator, effort_from_context, effort_key, merge_models, model_id

FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
          "reasoning_output_tokens", "total_tokens")
MAX_BACKTRACK = 8 * 1024 * 1024
MAX_INITIAL_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 256 * 1024
READ_CHUNK = 1024 * 1024
USAGE_MARKERS=(b'"token_count"',b'"token_usage_record"',b'"turn_context"',b'"task_started"',b'"task_complete"',b'"turn_aborted"')


def usage(value):
    if not isinstance(value, dict):
        return None
    # Missing categories are unknown, rather than a fabricated zero.
    if any(type(value.get(k)) is not int or value[k] < 0 for k in FIELDS):
        return None
    return {k: value[k] for k in FIELDS}


def iso(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            if value > 10_000_000_000:
                value /= 1000
            return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat().replace("+00:00", "Z")
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def event(line):
    try:
        value = json.loads(line)
        return value if isinstance(value, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


def account_limit(payload):
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict) or not isinstance(limits.get("primary"), dict):
        return None
    primary = limits["primary"]
    keys = ("window_minutes", "used_percent", "resets_at")
    if any(isinstance(primary.get(k), bool) or not isinstance(primary.get(k), (int, float)) for k in keys):
        return None
    if primary["window_minutes"] <= 0 or primary["used_percent"] < 0 or primary["resets_at"] <= 0:
        return None
    return {k: primary[k] for k in keys}


def normalized_status(value):
    return {"inProgress": "in_progress", "in_progress": "in_progress",
            "completed": "completed", "failed": "failed",
            "interrupted": "interrupted", "aborted": "interrupted"}.get(value)


class Rollout:
    """Incremental complete-line reader and token/lifecycle accumulator."""
    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.identity = None
        self.session_usage = None
        self.turn_usage = None
        self.turn_usage_by_model = {}
        self.turn_usage_by_effort_model = {}
        self.turn_id = None
        self.turn_start_offset = None
        self.coverage_partial = False
        self._skip_line = False
        self.bytes_read = 0
        self.initial_baseline = None
        self.confirmed_before = None
        self.first_checked = False
        self.known_counter_regression = False
        self.started_at = self.completed_at = None
        self.duration_ms = None
        self.last_usage_at = self.activity_at = None
        self.running = None
        self.turn_status = None
        self.account_rate_limit = None
        self.meter = Meter()
        self.native = None
        self.native_bound = None
        self.model = None
        self.root_turn_id = None
        self.replay = None
        self.effort = "unknown"
        self.warnings = []
        self._turn_countable = False
        self._have_usage_in_turn = False

    def warn(self, value):
        if value not in self.warnings:
            self.warnings.append(value)

    def consume(self, value):
        if not isinstance(value, dict):
            return
        payload = value.get("payload")
        if not isinstance(payload, dict):
            return
        stamp = iso(value.get("timestamp"))
        if value.get("type") == "turn_context":
            if self.turn_id and payload.get("turn_id") not in (None,self.turn_id):return
            self.model = model_id(payload.get("model")) if payload.get("model") else None
            root = payload.get("root_turn_id")
            self.root_turn_id = root if isinstance(root,str) else None
            self.effort = effort_from_context(payload)
            return
        if value.get("type") == "token_usage_record":
            if self.turn_id and self.coverage_partial and payload.get("turn_id")==self.turn_id:
                # This is a per-turn snapshot, never an additional generation.
                # Only trust the matching rollout UUID, not a copied transcript.
                if self.native is None:self.native=TurnRecords(self.path)
                total=usage(payload.get("turn_token_usage"))
                delta=usage(payload.get("usage"))
                if (self.native.thread and payload.get("thread_id")==self.native.thread
                        and isinstance(payload.get("response_id"),str) and 0<len(payload["response_id"])<=256
                        and model_id(payload.get("model"))!="unknown" and total and delta
                        and all(u["input_tokens"]+u["output_tokens"]==u["total_tokens"]
                                and u["cached_input_tokens"]<=u["input_tokens"]
                                and u["reasoning_output_tokens"]<=u["output_tokens"] for u in (total,delta))
                        and all(total[k]>=delta[k] and total[k]>=(self.native_bound or delta)[k] for k in FIELDS)):
                    self.native_bound=total
            elif self.turn_id:
                if self.native is None:self.native=TurnRecords(self.path)
                self.native.add(payload,self.turn_id,self.effort)
            return
        if value.get("type") != "event_msg":
            return
        kind = payload.get("type")
        if kind == "task_started":
            turn_id = payload.get("turn_id")
            if turn_id and turn_id == self.turn_id:
                return  # Duplicate start is not another turn.
            self.coverage_partial = False
            self.initial_baseline = dict(self.session_usage) if self.session_usage is not None else None
            self.known_counter_regression = False
            self.turn_id = turn_id
            self.confirmed_before = None
            self.first_checked = False
            self.meter = Meter()
            self.native = None
            self.native_bound = None
            self.model = self.root_turn_id = None
            self.replay = None
            self.started_at = iso(payload.get("started_at")) or stamp
            self.completed_at = None
            self.duration_ms = None
            self.running = True
            self.turn_status = "in_progress"
            self.activity_at = stamp or self.started_at
            self.turn_usage = None
            self.turn_usage_by_model = {}
            self.turn_usage_by_effort_model = {}
            self.effort = "unknown"
            self._turn_countable = self.session_usage is not None
            self._have_usage_in_turn = False
            self.warnings = []
        elif kind in ("task_complete", "turn_aborted"):
            completed_id = payload.get("turn_id")
            if completed_id and self.turn_id and completed_id != self.turn_id:
                return
            self.running = False
            self.turn_status = "completed" if kind == "task_complete" else "interrupted"
            self.completed_at = iso(payload.get("completed_at")) or stamp
            self.duration_ms = payload.get("duration_ms")
            self.activity_at = stamp or self.completed_at
        elif kind == "token_count":
            self.account_rate_limit = account_limit(payload) or self.account_rate_limit
            self.meter.observe(payload.get("rate_limits"),stamp)
            info = payload.get("info")
            if not isinstance(info, dict):
                return
            current = usage(info.get("total_token_usage"))
            if current is None:
                return
            previous = self.session_usage
            last = usage(info.get("last_token_usage"))
            if not self.first_checked:
                self.first_checked=True
                if (previous is not None and last and last["total_tokens"]>0
                        and all(current[k]-previous[k]==last[k] for k in FIELDS)):
                    self.confirmed_before=previous
            self.session_usage = current
            self.last_usage_at = stamp
            self.activity_at = stamp or self.activity_at
            if previous == current:
                return  # token_count is frequently duplicated with rate limits.
            if previous is None:
                # A brand-new session's first generation can be proven complete.
                if self.turn_id and self.coverage_partial and last is not None:
                    delta = last  # Only this observed generation is a proven lower bound.
                    self._turn_countable = True
                elif self.turn_id and current == last:
                    delta = current
                    self.initial_baseline = {k:0 for k in FIELDS}
                    self._turn_countable = True
                else:
                    self.warn("turn_usage_baseline_unavailable")
                    return
            elif any(current[k] < previous[k] for k in FIELDS):
                # Could be a reset, replay, or out-of-order data. Do not guess.
                self._turn_countable = False
                self.known_counter_regression = True
                self.turn_usage = None
                self.turn_usage_by_model = {}
                self.turn_usage_by_effort_model = {}
                self.warn("token_counter_reset_or_regression")
                return
            else:
                delta = {k: current[k] - previous[k] for k in FIELDS}
            if not self.turn_id or not self._turn_countable:
                return
            if self.turn_usage is None:
                self.turn_usage = {k: 0 for k in FIELDS}
            self.turn_usage = {k: self.turn_usage[k] + delta[k] for k in FIELDS}
            model = self.model or "unknown"
            self.meter.claude_usage(self.model,self.effort,delta,info)
            model_usage = self.turn_usage_by_model.setdefault(model, {k: 0 for k in FIELDS})
            self.turn_usage_by_model[model] = {k: model_usage[k] + delta[k] for k in FIELDS}
            merge_models(self.turn_usage_by_effort_model, {effort_key(model,self.effort):delta})
            self._have_usage_in_turn = True

    def _recent(self, end, budget):
        """Grow backwards with disjoint reads. Rejoin a record across chunks."""
        low=max(0,end-budget)
        size=65536
        data=b""
        with self.path.open("rb") as stream:
            pos=end
            while pos>low:
                start=max(low,pos-size)
                stream.seek(start)
                chunk=stream.read(pos-start)
                self.bytes_read+=len(chunk)
                if len(chunk)!=pos-start:return
                data=chunk+data
                first=0 if not start else data.find(b"\n")+1
                if first or not start:
                    yield start+first,data[first:]
                pos=start
                size*=4

    def _previous_count(self):
        for _,data in self._recent(self.offset,MAX_BACKTRACK):
            for line in reversed(data.split(b"\n")):
                if len(line)>MAX_LINE_BYTES or b'"token_count"' not in line:continue
                value=event(line) or {}
                payload=value.get("payload")
                if (value.get("type")!="event_msg" or not isinstance(payload,dict)
                        or payload.get("type")!="token_count"):continue
                if self.account_rate_limit is None:
                    self.account_rate_limit=account_limit(payload)
                info=payload.get("info")
                found=usage(info.get("total_token_usage")) if isinstance(info,dict) else None
                if found is not None:
                    self.last_usage_at=iso(value.get("timestamp"))
                    return found
        return None

    def _tail(self,end):
        # Do not publish a fragment of a JSON record. The original turn will
        # be reconciled in bounded slices after this quick first result.
        pos=end
        events=[]
        aligned=False
        for start,data in self._recent(end,MAX_INITIAL_BYTES):
            aligned=True
            events=[]
            pos=start
            found=False
            for line in data.splitlines(keepends=True):
                if not line.endswith(b"\n"):break
                pos+=len(line)
                if len(line)>MAX_LINE_BYTES or not any(m in line for m in USAGE_MARKERS):continue
                item=event(line)
                if not item:continue
                events.append(item)
                payload=item.get("payload")
                if not isinstance(payload,dict):continue
                info=payload.get("info")
                if (item.get("type")=="event_msg" and payload.get("type")=="token_count"
                        and isinstance(info,dict) and usage(info.get("total_token_usage")) is not None):
                    found=True
            if found:break
        if not aligned and end:
            # A giant unflushed tool row spans the whole window. Ignore its
            # eventual suffix before interpreting any subsequently appended JSON.
            self._skip_line=True
        for item in events:self.consume(item)
        self.offset=pos

    def initialize(self, start_offset=0, projected=None, *, replay_chain=False):
        """Start at latest projected turn, finding its preceding cumulative count."""
        stat = self.path.stat()
        self.identity = (stat.st_dev, stat.st_ino)
        self.offset = min(max(0, start_offset or 0), stat.st_size)
        if not replay_chain and stat.st_size-self.offset>MAX_INITIAL_BYTES:
            self.coverage_partial=True
            self.warn("turn_usage_recent_tail_only")
            if self.offset:self.initial_baseline=self._previous_count()
            if projected:
                self.turn_id=projected.get("turn_id")
                self.started_at=iso(projected.get("started_at"))
                self.completed_at=iso(projected.get("completed_at"))
                self.duration_ms=projected.get("duration_ms")
                self.turn_status=normalized_status(projected.get("status"))
                self.running=self.turn_status=="in_progress" if self.turn_status else None
            self._tail(stat.st_size)
            return
        if self.offset:
            self.session_usage=self._previous_count()
            if self.session_usage is None:self.warn("turn_usage_baseline_unavailable")
        self.poll()

    def recover(self, start, end, budget=MAX_INITIAL_BYTES):
        """One bounded slice per poll. Discard text and adopt only a reconciled replay."""
        if start is None or end<=start or not self.turn_id or self.known_counter_regression:return False
        if self.replay is None:
            self.replay=Rollout(self.path)
            self.replay.offset=start
            self.replay.identity=self.identity
            self.replay.session_usage=self.initial_baseline
        r=self.replay
        before=r.bytes_read
        r.poll(end,budget)
        self.bytes_read+=r.bytes_read-before
        if r.offset<end:return False
        if (r.turn_id==self.turn_id and r.turn_usage is not None and not r.coverage_partial
                and not r.known_counter_regression and not r._skip_line
                and (self.session_usage is None or r.session_usage==self.session_usage)
                and (self.endpoint_usage() is None or self.endpoint_usage()==r.turn_usage)):
            for name in ("model","effort","root_turn_id","turn_usage","turn_usage_by_model",
                         "turn_usage_by_effort_model","_turn_countable","initial_baseline","session_usage",
                         "turn_start_offset","last_usage_at","meter","native","confirmed_before","first_checked"):
                setattr(self,name,getattr(r,name))
            self.coverage_partial=False
            self.warnings=[w for w in self.warnings if w!="turn_usage_recent_tail_only"]
            self.replay=None
            return True
        return False

    def poll(self, stop=None, budget=MAX_INITIAL_BYTES):
        stat = self.path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if (self.identity is not None and self.identity != identity) or stat.st_size < self.offset:
            # Rotation/truncation must not mix counters with the previous file.
            path = self.path
            self.__init__(path)
            self.identity = identity
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            if stop is not None:budget=min(budget,max(0,stop-self.offset))
            while True:
                if budget<=0:break
                # A budget boundary is not a record boundary. Leave space to
                # read the next header without classifying a short fragment.
                if budget<MAX_LINE_BYTES and not self._skip_line and stream.tell()+budget<(stat.st_size if stop is None else stop):break
                position = stream.tell()
                line = stream.readline(min(MAX_LINE_BYTES,budget))
                budget-=len(line);self.bytes_read+=len(line)
                if self._skip_line:
                    if not line:self.offset=stream.tell();break
                    self._skip_line=not line.endswith(b"\n")
                    self.offset=stream.tell()
                    if not line:break
                    continue
                if line and not line.endswith(b"\n") and len(line)>=min(MAX_LINE_BYTES,budget+len(line)):
                    kind=re.search(rb'(?<!\\)"type"\s*:\s*"([^"\\]+)"',line[:512])
                    if kind is None or (kind.group(1) not in (b"response_item",b"session_meta",b"compacted") and
                            not (kind.group(1)==b"event_msg" and re.search(rb'"payload"\s*:\s*\{\s*"type"\s*:\s*"(?:user_message|agent_message|agent_reasoning|exec_command_end|patch_apply_end|function_call_output|item_completed|item_started)"',line[:512]))):
                        self.coverage_partial=True;self.warn("oversized_record_skipped")
                    self._skip_line=True;self.offset=stream.tell();continue
                if not line or not line.endswith(b"\n"):
                    self.offset = position  # Retry incomplete final line next poll.
                    break
                self.offset = stream.tell()
                # Avoid parsing prompt, tool output and transcript JSON that the
                # numeric/lifecycle accumulator never consumes.
                parsed = event(line) if any(marker in line for marker in USAGE_MARKERS) else None
                if parsed:
                    payload=parsed.get("payload",{})
                    if parsed.get("type")=="event_msg" and isinstance(payload,dict) and payload.get("type")=="task_started" and payload.get("turn_id")!=self.turn_id:
                        self.turn_start_offset=position
                    self.consume(parsed)

    def silent_baseline(self):
        if (self.completed_at and not self.coverage_partial and not self.first_checked
                and self.native is None and not self.known_counter_regression):
            return self.initial_baseline
        return None

    def native_complete(self):
        return (not self.coverage_partial and not self.known_counter_regression
                and self.native is not None and self.native.covers(self.turn_usage))

    def model_usage(self):
        return self.native.models if self.native_complete() else self.turn_usage_by_model

    def effort_usage(self):
        return self.native.efforts if self.native_complete() else self.turn_usage_by_effort_model

    def endpoint_usage(self):
        if self.native_complete():return self.native.total
        if not self.coverage_partial:return self.turn_usage
        if self.initial_baseline is None or self.session_usage is None or self.known_counter_regression:return None
        if any(self.session_usage[k]<self.initial_baseline[k] for k in FIELDS):return None
        delta={k:self.session_usage[k]-self.initial_baseline[k] for k in FIELDS}
        if (self.native_bound and self.native_bound["total_tokens"]>delta["total_tokens"]
                and all(self.native_bound[k]>=delta[k] for k in FIELDS)):
            return None
        return delta

    def lower_bound(self):
        if (not self.coverage_partial and not self.known_counter_regression
                and self.native and self.native.valid and self.native.seen
                and self.turn_usage is None):
            return self.native.total
        bound=self.native_bound
        if (self.coverage_partial and bound and not self.known_counter_regression
                and (not self.turn_usage or all(bound[k]>=self.turn_usage[k] for k in FIELDS))):
            return bound
        return self.turn_usage


class ChainRollout(Rollout):
    """Same proven cumulative deltas, retained for a bounded consecutive retry chain."""
    def __init__(self,path):
        super().__init__(path)
        self.attempt_usage={}
        self.attempt_models={}
        self.attempt_efforts={}
        self.attempt_complete={}
        self.attempt_roots={}
        self.attempt_meters={}
        self.silent={}
        self.confirmations={}

    def consume(self,value):
        super().consume(value)
        if self.turn_id:
            self.attempt_meters[self.turn_id]=self.meter.value()
            self.silent[self.turn_id]=self.silent_baseline()
            self.confirmations[self.turn_id]=self.confirmed_before
            if self.root_turn_id:self.attempt_roots[self.turn_id]=self.root_turn_id
            proven=self.endpoint_usage()
            value=proven if proven is not None else dict(self.turn_usage) if self.turn_usage is not None else {k:0 for k in FIELDS} if self._turn_countable else None
            self.attempt_usage[self.turn_id]=value
            self.attempt_models[self.turn_id]=({"unknown":dict(value)} if self.coverage_partial and value is not None else {m:dict(u) for m,u in self.model_usage().items()})
            self.attempt_efforts[self.turn_id]=({"unknown|unknown":dict(value)} if self.coverage_partial and value is not None else dict(self.effort_usage()))
            self.attempt_complete[self.turn_id]=proven is not None or self._turn_countable and not self.coverage_partial


def proven_empty_attempts(attempts, baselines, confirmations):
    """A silent failure is zero only when the following first delta proves it."""
    empty=set()
    proof=None
    for attempt in reversed(attempts):
        key=attempt["turn_id"]
        previous=baselines.get(key)
        if (previous is not None and proof==previous
                and normalized_status(attempt.get("status")) in ("failed","interrupted")):
            empty.add(key)
        else:
            proof=confirmations.get(key)
    return empty


def select_attempt_chain(rows,current):
    latest=current.get("turn_id")
    if not latest:return [],"latest_attempt_unknown"
    index=next((i for i,r in enumerate(rows) if r["turn_id"]==latest),None)
    if index is None:
        first=dict(turn_id=latest,status=current.get("turn_status"),started_at=current.get("started_at"),completed_at=current.get("completed_at"),duration_ms=current.get("duration_ms"),rollout_byte_offset=current.get("latest_offset"))
        following=rows
    else:first=rows[index];following=rows[index+1:]
    chain=[first]
    for row in following:
        if normalized_status(row.get("status")) not in ("failed","interrupted"):break
        chain.append(row)
        if len(chain)>64:return [],"retry_chain_exceeds_bound"
    return list(reversed(chain)),None


def attempt_duration(row):
    value=row.get("duration_ms")
    if isinstance(value,(int,float)) and not isinstance(value,bool) and value>=0:return int(value)
    begin=iso(row.get("started_at"));end=iso(row.get("completed_at"))
    if begin and end:
        return max(0,int((dt.datetime.fromisoformat(end.replace("Z","+00:00"))-dt.datetime.fromisoformat(begin.replace("Z","+00:00"))).total_seconds()*1000))
    return None


class Reader:
    def __init__(self, codex_home=None):
        self.home = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self.cache = {}
        self.chain_cache = {}
        self.quota = QuotaEstimator(self.home)
        self.billing = Billing(self)
        self._provider_field = None

    def connect(self, filename):
        connection = sqlite3.connect((self.home / filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.8)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection

    def resolve(self, request):
        with closing(self.connect("state_5.sqlite")) as connection:
            if self._provider_field is None:
                self._provider_field = ",model_provider" if any(r[1]=="model_provider" for r in connection.execute("PRAGMA table_info(threads)")) else ""
            fields = "id,name,title,model,rollout_path,tokens_used" + self._provider_field
            if request.get("thread_id"):
                rows = connection.execute(f"SELECT {fields} FROM threads WHERE id=? LIMIT 2", (str(request["thread_id"]),)).fetchall()
                confidence = "exact_id"
            elif request.get("title"):
                title = str(request["title"])
                rows = connection.execute(f"SELECT {fields} FROM threads WHERE archived=0 AND (name=? OR title=?) LIMIT 2", (title, title)).fetchall()
                confidence = "exact_title"
            else:
                return None, "unknown", "active_thread_not_identified"
        if len(rows) != 1:
            return None, "unknown", "ambiguous_title" if len(rows) > 1 else "thread_not_found"
        return dict(rows[0]), confidence, None

    def history(self, thread_id):
        try:
            with closing(self.connect("thread_history_1.sqlite")) as connection:
                row = connection.execute("SELECT turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1", (thread_id,)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None

    def history_rows(self,thread_id):
        try:
            with closing(self.connect("thread_history_1.sqlite")) as connection:
                rows=connection.execute("SELECT turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset,rollout_ordinal FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 66",(thread_id,)).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error:return []

    def chain(self,path,response,rows,latest_offset=None):
        current=dict(response,latest_offset=latest_offset)
        attempts,error=select_attempt_chain(rows,current)
        result=dict(task_attempt_count=len(attempts) if attempts else None,
            task_first_started_at=iso(attempts[0].get("started_at")) if attempts else None,
            task_attempt_ids=[r["turn_id"] for r in attempts],task_elapsed_ms=None,
            root_task_usage=None,root_task_usage_lower_bound=None,root_task_usage_by_model=None,root_task_usage_by_effort_model=None,task_chain_usage_complete=False,
            task_chain_error=error)
        if not attempts:return result
        durations=[]
        for row in attempts:
            duration=attempt_duration(dict(row,duration_ms=response.get("duration_ms"))) if row["turn_id"]==response["turn_id"] else attempt_duration(row)
            if duration is None:break
            durations.append(duration)
        if len(durations)==len(attempts):result["task_elapsed_ms"]=sum(durations)
        if len(attempts)==1:
            result.update(root_task_usage=response.get("turn_usage"),root_task_usage_lower_bound=response.get("turn_usage_lower_bound") or response.get("turn_usage"),root_task_usage_by_model=response.get("turn_usage_by_model"),root_task_usage_by_effort_model=response.get("turn_usage_by_effort_model"),task_chain_usage_complete=response.get("turn_usage") is not None)
            return result
        offset=attempts[0].get("rollout_byte_offset")
        if not isinstance(offset,int) or offset<0:result["task_chain_error"]="retry_chain_offset_unavailable";return result
        key=(str(path),offset,tuple(result["task_attempt_ids"]))
        reader=self.chain_cache.get(key)
        try:
            stat=path.stat()
            if reader is None or reader.identity!=(stat.st_dev,stat.st_ino) or stat.st_size<reader.offset:
                reader=ChainRollout(path)
                reader.initialize(offset,replay_chain=True)
                self.chain_cache[key]=reader
                while len(self.chain_cache)>12:del self.chain_cache[next(iter(self.chain_cache))]
            else:
                reader.poll()
            # Keep the byte cursor over arbitrarily large failed attempts.
            # Do not expose a partial replay as the final per-model result.
            if reader.offset<stat.st_size or reader._skip_line:
                result["task_chain_error"]="retry_chain_index_in_progress"
                result["root_task_usage_lower_bound"]=response.get("turn_usage_lower_bound") or response.get("turn_usage")
                return result
            silent=proven_empty_attempts(attempts,reader.silent,reader.confirmations)
            result["_meters"]=[reader.attempt_meters.get(t) for t in result["task_attempt_ids"] if t not in silent]
            result["task_root_ids"]=sorted({reader.attempt_roots[t] for t in result["task_attempt_ids"] if t in reader.attempt_roots})
            total={k:0 for k in FIELDS};models={};efforts={};complete=True
            for turn in result["task_attempt_ids"]:
                value=reader.attempt_usage.get(turn)
                if turn in silent:continue
                if value is None or value["total_tokens"]==0 and reader.silent.get(turn) is not None:
                    complete=False;continue
                total={k:total[k]+value[k] for k in FIELDS}
                complete=complete and reader.attempt_complete.get(turn,False)
                merge_models(efforts,reader.attempt_efforts.get(turn,{}))
                for model,usage in reader.attempt_models.get(turn,{}).items():
                    before=models.setdefault(model,{k:0 for k in FIELDS});models[model]={k:before[k]+usage[k] for k in FIELDS}
            result["root_task_usage_lower_bound"]=total
            if complete:result.update(root_task_usage=total,root_task_usage_by_model=models,root_task_usage_by_effort_model=efforts,task_chain_usage_complete=True)
            else:result["task_chain_error"]="retry_chain_usage_baseline_unavailable"
        except (OSError,ValueError,TypeError):result["task_chain_error"]="retry_chain_read_unavailable"
        return result

    def query(self, request):
        response = dict(thread_id=None, title=None, model=None, turn_id=None,
                        turn_usage=None, turn_usage_by_model=None, session_usage=None, started_at=None,
                        completed_at=None, duration_ms=None, last_usage_at=None,
                        activity_at=None, running=None, source_confidence="unknown",
                        turn_status=None, account_rate_limit=None, error=None, warnings=[])
        try:
            if not isinstance(request, dict):
                response["error"] = "invalid_request"
                return response
            row, confidence, error = self.resolve(request)
            if error:
                response["error"] = error
                return response
            response.update(thread_id=row["id"], title=row["name"] or row["title"],
                            model=row["model"], source_confidence=confidence)
            history_rows = self.history_rows(row["id"])
            history = history_rows[0] if history_rows else None
            cache = self.cache.get(row["id"])
            path = Path(row["rollout_path"])
            cold=cache is None or cache.path != path
            if cold:
                cache = Rollout(path)
                if history and history.get("rollout_byte_offset") is not None:
                    start = history["rollout_byte_offset"]
                else:
                    start = max(0, path.stat().st_size - MAX_BACKTRACK)
                    if start:
                        # Align to a line boundary for bounded legacy tail reads.
                        with path.open("rb") as stream:
                            stream.seek(start)
                            stream.readline()
                            start = stream.tell()
                cache.initialize(start,history)
                self.cache[row["id"]] = cache
                # Bounded state: switching between chats cannot retain text/history.
                while len(self.cache) > 12:
                    del self.cache[next(iter(self.cache))]
            else:
                cache.poll()
            if cache.coverage_partial and history and cache.turn_id==history["turn_id"] and not cache._skip_line:
                before=cache.bytes_read
                defer=cold and (cache.endpoint_usage() is not None or cache.native_bound is not None)
                if not defer:cache.recover(history.get("rollout_byte_offset"),cache.offset)
                if defer or cache.bytes_read>before and cache.replay and cache.replay.offset<cache.offset:
                    response["usage_replay_pending"]=True
            endpoint=cache.endpoint_usage()
            response.update(turn_id=cache.turn_id, turn_usage=endpoint,
                            turn_usage_lower_bound=endpoint or cache.lower_bound(),turn_usage_complete=endpoint is not None,
                            usage_coverage="cumulative_endpoints" if cache.coverage_partial and endpoint is not None else "recent_tail_only" if cache.coverage_partial else "complete_attempt",
                            turn_usage_by_model={m: dict(u) for m,u in cache.model_usage().items()} if cache.turn_usage is not None and not cache.coverage_partial else None,
                            turn_usage_by_effort_model=dict(cache.effort_usage()) if cache.turn_usage is not None and not cache.coverage_partial else None,
                            session_usage=cache.session_usage,
                            model=cache.model or row["model"], started_at=cache.started_at,
                            completed_at=cache.completed_at, duration_ms=cache.duration_ms,
                            last_usage_at=cache.last_usage_at, activity_at=cache.activity_at,
                            running=cache.running, turn_status=cache.turn_status,
                            account_rate_limit=cache.account_rate_limit, warnings=list(cache.warnings))
            if cache.coverage_partial and endpoint is not None:response["warnings"].append("cumulative_contract_assumed_for_unread_middle; model_breakdown_unknown")
            # SQLite projection is useful if the last lifecycle event isn't flushed.
            # Never apply another turn's terminal status to these counters.
            if history and cache.turn_id == history["turn_id"]:
                response["started_at"] = iso(history.get("started_at")) or response["started_at"]
                response["completed_at"] = iso(history.get("completed_at")) or response["completed_at"]
                if history.get("duration_ms") is not None:
                    response["duration_ms"] = history["duration_ms"]
                status = normalized_status(history["status"])
                if status in ("completed", "interrupted", "failed"):
                    response["turn_status"] = status
                    response["running"] = False
                elif status == "in_progress" and response["completed_at"] is None:
                    response["turn_status"] = status
                    response["running"] = True
            if response["running"] is None and isinstance(request.get("busy"), bool):
                response["running"] = request["busy"]
            if response["turn_status"] in ("completed", "failed", "interrupted") and response["duration_ms"] is None and response["started_at"] and response["completed_at"]:
                started = dt.datetime.fromisoformat(response["started_at"].replace("Z", "+00:00"))
                completed = dt.datetime.fromisoformat(response["completed_at"].replace("Z", "+00:00"))
                response["duration_ms"] = max(0, int((completed - started).total_seconds() * 1000))
            elif response["running"] and response["started_at"]:
                started = dt.datetime.fromisoformat(response["started_at"].replace("Z", "+00:00"))
                response["duration_ms"] = max(0, int((dt.datetime.now(dt.timezone.utc) - started).total_seconds() * 1000))
            if response["session_usage"] is None:
                response["warnings"].append("token_usage_not_available_yet")
            response.update(self.chain(path,response,history_rows,cache.turn_start_offset))
            if response.get("task_chain_error")=="retry_chain_index_in_progress":
                response["usage_replay_pending"]=True
            if cache.root_turn_id and cache.root_turn_id not in response.get("task_root_ids",[]):
                response.setdefault("task_root_ids",[]).append(cache.root_turn_id)
            response.update(self.quota.enrich(response))
            if response.get("task_attempt_count")==1 and not cache.coverage_partial:
                response["_meters"]=[cache.meter.value()]
            if request.get("history") is True:
                if not hasattr(self, "historical"):
                    from history_telemetry import HistoricalTelemetry
                    self.historical = HistoricalTelemetry(self, Rollout)
                response.update(self.historical.cached_fingerprint(row["id"], response.get("turn_id")))
                response.update(self.historical.query(row, request, confidence, response))
            if hasattr(self, "historical") and response.get("turn_id"):
                response.update(self.historical.cached_fingerprint(row["id"], response["turn_id"]))
            provider = row.get("model_provider")
            response = self.billing.decorate(response,provider)
            if "history_rows" in response:
                response["history_rows"] = [self.billing.decorate(item,provider) for item in response["history_rows"]]
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
            # Never expose database content or the request in diagnostics.
            response["error"] = "telemetry_unavailable:" + type(exc).__name__
        return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--codex-home")
    parser.add_argument("--thread-id")
    parser.add_argument("--title")
    args = parser.parse_args()
    reader = Reader(args.codex_home)
    if args.thread_id or args.title:
        print(json.dumps(reader.query({"thread_id": args.thread_id, "title": args.title}), ensure_ascii=False))
        return
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            request = None
        print(json.dumps(reader.query(request), ensure_ascii=False), flush=True)
        if not args.serve:
            break


if __name__ == "__main__":
    # Explicit Unicode pipe output also works under a non-UTF8 Windows console.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    main()
