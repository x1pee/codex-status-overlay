import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from telemetry import FIELDS, Reader, Rollout


def counts(n):
    return dict(input_tokens=n, cached_input_tokens=0, output_tokens=n,
                reasoning_output_tokens=0, total_tokens=2*n)


def start(turn):
    return dict(type="event_msg", timestamp="2026-11-13T12:00:00Z",
                payload=dict(type="task_started", turn_id=turn, started_at=1794571200))


def tokens(n, last=None):
    return dict(type="event_msg", timestamp="2026-11-13T12:00:01Z",
                payload=dict(type="token_count", info=dict(
                    total_token_usage=counts(n), last_token_usage=counts(last if last is not None else n))))


class RolloutTests(unittest.TestCase):
    def test_partial_line_retry_and_duplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"rollout.jsonl"
            path.write_bytes((json.dumps(start("a"))+"\n").encode())
            tail = json.dumps(tokens(10)).encode()
            with path.open("ab") as f:
                f.write(tail[:20])
            reader = Rollout(path)
            reader.initialize()
            self.assertIsNone(reader.session_usage)
            with path.open("ab") as f:
                f.write(tail[20:]+b"\n"+tail+b"\n")
            reader.poll()
            self.assertEqual(reader.turn_usage, counts(10))
            self.assertEqual(reader.session_usage, counts(10))

    def test_turn_baseline_and_duplicate_start(self):
        r = Rollout("unused")
        r.consume(start("a")); r.consume(tokens(10))
        r.consume(start("b")); r.consume(tokens(16, 6))
        r.consume(start("b")); r.consume(tokens(20, 4))
        self.assertEqual(r.turn_usage, counts(10))
        self.assertEqual(r.session_usage, counts(20))

    def test_regression_unknown_until_new_turn(self):
        r = Rollout("unused")
        r.consume(start("a")); r.consume(tokens(10)); r.consume(tokens(5))
        self.assertIsNone(r.turn_usage)
        self.assertIn("token_counter_reset_or_regression", r.warnings)
        r.consume(start("b")); r.consume(tokens(8, 3))
        self.assertEqual(r.turn_usage, counts(3))

    def test_missing_baseline_not_assumed_zero(self):
        r = Rollout("unused")
        r.consume(start("a")); r.consume(tokens(100, 10))
        self.assertIsNone(r.turn_usage)
        self.assertEqual(r.session_usage, counts(100))

    def test_initialization_uses_preceding_token(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)/"r.jsonl"
            prefix = (json.dumps(start("a"))+"\n"+json.dumps(tokens(10))+"\n").encode()
            p.write_bytes(prefix+(json.dumps(start("b"))+"\n"+json.dumps(tokens(16,6))+"\n").encode())
            r = Rollout(p); r.initialize(len(prefix))
            self.assertEqual(r.turn_usage, counts(6))

    def test_truncation_does_not_mix_usage(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"r.jsonl"
            p.write_text(json.dumps(start("a"))+"\n"+json.dumps(tokens(100))+"\n",encoding="utf-8")
            r=Rollout(p);r.initialize()
            p.write_text(json.dumps(start("b"))+"\n",encoding="utf-8")
            r.poll()
            self.assertEqual(r.turn_id,"b")
            self.assertIsNone(r.session_usage)


class ResolutionTests(unittest.TestCase):
    def test_title_ambiguity_and_exact_id(self):
        with tempfile.TemporaryDirectory() as folder:
            c=sqlite3.connect(str(Path(folder)/"state_5.sqlite"))
            c.execute("CREATE TABLE threads(id TEXT,name TEXT,title TEXT,model TEXT,rollout_path TEXT,tokens_used INTEGER,archived INTEGER)")
            c.executemany("INSERT INTO threads VALUES(?,?,?,?,?,?,?)",[("a","Same","original a","m","x",0,0),("b","Same","original b","m","y",0,0)])
            c.commit();c.close()
            reader=Reader(folder)
            self.assertEqual(reader.query({"title":"Same"})["error"],"ambiguous_title")
            row,conf,error=reader.resolve({"thread_id":"a"})
            self.assertEqual((row["id"],conf,error),("a","exact_id",None))
            self.assertEqual(reader.query({})["error"],"active_thread_not_identified")
            self.assertIsNone(reader.query({})["turn_usage"])


class StatusTests(unittest.TestCase):
    def fixture_query(self, status, history_turn="a", kind="task_complete", busy=None):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"rollout.jsonl"
            end=dict(type="event_msg",timestamp="2026-11-13T12:00:05Z",
                     payload=dict(type=kind,turn_id="a"))
            path.write_text("\n".join(json.dumps(x) for x in (start("a"),tokens(10),end))+"\n",encoding="utf-8")
            c=sqlite3.connect(str(Path(folder)/"state_5.sqlite"))
            c.execute("CREATE TABLE threads(id TEXT,name TEXT,title TEXT,model TEXT,rollout_path TEXT,tokens_used INTEGER,archived INTEGER)")
            c.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?)",("thread","Name","Title","m",str(path),20,0));c.commit();c.close()
            c=sqlite3.connect(str(Path(folder)/"thread_history_1.sqlite"))
            c.execute("CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,status TEXT,started_at INTEGER,completed_at INTEGER,duration_ms INTEGER,rollout_byte_offset INTEGER,rollout_ordinal INTEGER)")
            c.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?)",("thread",history_turn,status,1794571200,1794571205,None,0,1));c.commit();c.close()
            return Reader(folder).query({"thread_id":"thread","busy":busy})

    def test_completed_duration_fallback_is_frozen(self):
        result=self.fixture_query("completed")
        self.assertEqual(result["turn_status"],"completed")
        self.assertFalse(result["running"])
        self.assertEqual(result["duration_ms"],5000)
        self.assertEqual(result["turn_usage"],counts(10))

    def test_matching_failed_status_is_authoritative(self):
        result=self.fixture_query("failed")
        self.assertEqual(result["turn_status"],"failed")
        self.assertFalse(result["running"])
        self.assertEqual(result["duration_ms"],5000)

    def test_another_turn_status_cannot_override_rollout(self):
        result=self.fixture_query("failed",history_turn="different")
        self.assertEqual(result["turn_status"],"completed")
        self.assertEqual(result["duration_ms"],5000)

    def test_abort_and_unknown_are_distinct_from_completed(self):
        result=self.fixture_query("interrupted",kind="turn_aborted")
        self.assertEqual(result["turn_status"],"interrupted")
        self.assertEqual(Reader("unused").query({})["turn_status"],None)

    def test_account_limit_without_usage_is_numeric_only(self):
        r=Rollout("unused")
        r.consume(dict(type="event_msg",payload=dict(type="token_count",info=None,rate_limits={"primary":{"window_minutes":10080,"used_percent":33.0,"resets_at":1795106848,"other":"discard"},"credits":"discard"})))
        self.assertEqual(r.account_rate_limit,{"window_minutes":10080,"used_percent":33.0,"resets_at":1795106848})
        self.assertIsNone(r.session_usage)
        self.assertIsNone(r.turn_status)


if __name__ == "__main__":
    unittest.main()
