import json
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from history_telemetry import HistoricalTelemetry, REQUEST_BYTES, BASELINE_BYTES, fingerprint, normalize_rendered_text
from telemetry import Reader, Rollout
from quota_estimator import forum_prior


F = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")


def usage(n):
    return dict(zip(F, (n, 0, 0, 0, n)))


def event(t, kind, **kw):
    return dict(type="event_msg", timestamp=t, payload=dict(type=kind, **kw))


def turn(tid, start, end, total, last, status="completed", text=None, extra=None):
    records = [event(start, "task_started", turn_id=tid),
               dict(type="turn_context", timestamp=start, payload=dict(model="gpt-6.1-sol")),
               event(start + 1, "token_count", info=dict(total_token_usage=usage(total), last_token_usage=usage(last)))]
    if extra:
        records.extend(extra)
    records.append(event(end, "task_complete" if status == "completed" else "turn_aborted", turn_id=tid,
                         **({"last_agent_message": text or ("Answer " + tid)} if status == "completed" else {})))
    return records


class HistoricalTelemetryTests(unittest.TestCase):
    @contextmanager
    def db(self, name):
        c = sqlite3.connect(self.folder / name)
        try:
            with c:
                yield c
        finally:
            c.close()

    def setUp(self):
        root = Path(os.environ.get("HISTORY_TEST_ROOT", tempfile.gettempdir()))
        root.mkdir(parents=True, exist_ok=True)
        from unittest.mock import patch
        calibration=patch("quota_estimator.QuotaEstimator.configuration",return_value={
            "enabled":True,"plan":"pro_100","pro100_reference":{"source_url":"https://example.com/hud",
            "weekly_used_percent":100,"usage_by_model":{"gpt-6.2-sol":usage(10000000)}}})
        calibration.start()
        self.addCleanup(calibration.stop)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.folder = Path(self.temp.name)
        c = sqlite3.connect(self.folder / "state_5.sqlite")
        c.execute("CREATE TABLE threads(id,name,title,model,rollout_path,tokens_used,archived,created_at,updated_at)")
        c.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id,status)")
        c.commit(); c.close()
        c = sqlite3.connect(self.folder / "thread_history_1.sqlite")
        c.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset,rollout_ordinal)")
        c.commit(); c.close()

    def tearDown(self):
        self.temp.cleanup()

    def thread(self, tid, groups, created=0, updated=10000):
        path = self.folder / (tid + ".jsonl")
        blob = b""
        offsets = {}
        with self.db("thread_history_1.sqlite") as c:
            for ordinal, (turnid, start, end, total, last, status, text, extra) in enumerate(groups):
                offsets[turnid] = len(blob)
                events = turn(turnid, start, end, total, last, status, text, extra)
                blob += b"".join(json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n" for e in events)
                c.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?)", (tid, turnid, status, start, end, (end - start) * 1000, offsets[turnid], ordinal))
        path.write_bytes(blob)
        with self.db("state_5.sqlite") as c:
            c.execute("INSERT INTO threads(id,name,title,model,rollout_path,tokens_used,archived,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)", (tid, tid, tid, "gpt-6.1-sol", str(path), 0, 0, created, updated))
        return path, offsets

    def query(self, reader=None, **request):
        return (reader or Reader(self.folder)).query(dict(thread_id="root", history=True, **request))

    def projection(self, thread="root", end_offsets=True):
        """Native SQLite final-agent projection, independent of JSONL reads."""
        path = self.folder / (thread + ".jsonl")
        with self.db("thread_history_1.sqlite") as c:
            columns = {r[1] for r in c.execute("PRAGMA table_info(thread_turns)")}
            if "final_agent_item_id" not in columns:
                c.execute("ALTER TABLE thread_turns ADD COLUMN final_agent_item_id")
                c.execute("ALTER TABLE thread_turns ADD COLUMN rollout_end_byte_offset")
                c.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,item_json,item_type,updated_at_ordinal)")
            turns = c.execute("SELECT turn_id,rollout_byte_offset,rollout_ordinal FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal", (thread,)).fetchall()
            data = path.read_bytes()
            for index, (tid, start, ordinal) in enumerate(turns):
                end = turns[index + 1][1] if index + 1 < len(turns) else len(data)
                terminal = next((json.loads(line) for line in reversed(data[start:end].splitlines()) if b'"last_agent_message"' in line), None)
                if terminal is None:
                    continue
                text = terminal["payload"]["last_agent_message"]
                item = "final-" + tid
                c.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?)", (thread, tid, item, json.dumps(dict(type="agentMessage", text=text, phase="final_answer")), "agentMessage", ordinal))
                c.execute("UPDATE thread_turns SET final_agent_item_id=?,rollout_end_byte_offset=? WHERE thread_id=? AND turn_id=?", (item, end if end_offsets else None, thread, tid))

    @staticmethod
    def wanted(text):
        value = fingerprint(text)
        return [{k: value[k] for k in ("match_prefix", "match_suffix")}]

    def test_old_turn_range_never_absorbs_later_usage(self):
        self.thread("root", [("old", 10, 20, 100, 100, "completed", "Old answer", None),
                             ("new", 30, 40, 900, 800, "completed", "New answer", None)])
        r = Reader(self.folder)
        result = self.query(r)
        self.assertIsNone(result["history_error"])
        rows = {v["turn_id"]: v for v in result["history_rows"]}
        self.assertEqual(rows["old"]["task_usage"]["total_tokens"], 100)
        self.assertEqual(rows["new"]["task_usage"]["total_tokens"], 800)
        self.assertEqual(rows["old"]["task_elapsed_ms"], 10000)
        self.assertEqual(rows["old"]["match_prefix"], "oldanswer")
        self.assertEqual(result["match_prefix"], "newanswer")
        self.assertEqual(rows["old"]["source_confidence"], "exact_id")
        self.assertIsNone(rows["old"]["error"])

    def test_failed_stopped_done_accumulates_only_through_selected_turn(self):
        self.thread("root", [("a", 10, 20, 100, 100, "failed", None, None),
                             ("b", 100, 120, 180, 80, "interrupted", None, None),
                             ("c", 1000, 1030, 240, 60, "completed", "Done", None),
                             ("d", 2000, 2005, 250, 10, "completed", "Next", None)])
        rows = {v["turn_id"]: v for v in self.query()["history_rows"]}
        self.assertEqual(rows["a"]["task_usage"]["total_tokens"], 100)
        self.assertEqual(rows["b"]["task_usage"]["total_tokens"], 180)
        self.assertEqual(rows["c"]["task_usage"]["total_tokens"], 240)
        self.assertEqual(rows["c"]["task_elapsed_ms"], 60000)
        self.assertEqual(rows["d"]["task_usage"]["total_tokens"], 10)
        self.assertEqual(rows["c"]["task_attempt_ids"], ["a", "b", "c"])

    def test_subagent_history_is_interval_scoped_and_resumes_are_counted(self):
        self.thread("root", [("old", 10, 20, 100, 100, "completed", "Old", None),
                             ("new", 100, 120, 150, 50, "completed", "New", None)])
        self.thread("child", [("ca", 12, 18, 70, 70, "completed", "Child old", None),
                              ("cb", 105, 115, 100, 30, "completed", "Child resumed", None)], created=11)
        with self.db("state_5.sqlite") as c:
            c.execute("INSERT INTO thread_spawn_edges VALUES('root','child','completed')")
        rows = {v["turn_id"]: v for v in self.query()["history_rows"]}
        self.assertEqual(rows["old"]["task_usage"]["total_tokens"], 170)
        self.assertEqual(rows["new"]["task_usage"]["total_tokens"], 80)
        self.assertEqual(rows["new"]["subagent_count"], 1)

    def test_nested_workers_count_own_modes_and_exclude_other_root_turn(self):
        self.thread("root",[("a",10,90,100,100,"completed","root answer",None)])
        for name,amount,mode,root in (("job",40,"low","a"),("nested",20,"high","a"),("other",60,"ultra","b")):
            path,_=self.thread(name,[("worker",20,70,amount,amount,"completed","job",None)],created=15,updated=70)
            content=path.read_text().replace('"model": "gpt-6.1-sol"', '"model": "gpt-6.3-astra", "root_turn_id": "'+root+'", "effort": "'+mode+'"')
            path.write_bytes(content.encode())
        with self.db("state_5.sqlite") as c:
            c.executemany("INSERT INTO thread_spawn_edges VALUES(?,?,'completed')",[("root","job"),("job","nested"),("root","nested"),("root","other")])
        result=self.query()
        for row in (result,result["history_rows"][0]):
            self.assertEqual(row["task_usage"],usage(160))
            self.assertEqual(row["subagent_count"],2)
            self.assertEqual(row["effort_breakdown"]["low"]["total_tokens"],40)
            self.assertEqual(row["effort_breakdown"]["high"]["total_tokens"],20)
            self.assertNotIn("ultra",row["effort_breakdown"])
            self.assertGreater(row["quota_estimate_percent"],0)

    def test_reopened_large_turn_recovers_mode_and_midstream_switch(self):
        padding=dict(type="compacted",payload=dict(replacement_history=["z"*(9*1024*1024)]))
        mode=dict(type="turn_context",payload=dict(turn_id="b",model="gpt-6.3-astra",effort="ultra"))
        endpoint=event(35,"token_count",info=dict(total_token_usage=usage(160),last_token_usage=usage(40)))
        path,_=self.thread("root",[("a",10,20,20,20,"completed","start",None),
                                  ("b",30,40,120,100,"completed","big answer",[padding,mode,endpoint])])
        self.projection()
        r=Reader(self.folder)
        for i in range(5):
            result=self.query(r,history_matches=self.wanted("big answer"))
            self.assertLessEqual(result["history_bytes_read"],REQUEST_BYTES)
        for row in (result,next(x for x in result["history_rows"] if x["turn_id"]=="b")):
            self.assertEqual(row["task_usage"],usage(140))
            self.assertEqual(row["task_usage_by_model"],{"gpt-6.1-sol":usage(100),"gpt-6.3-astra":usage(40)})
            self.assertEqual(row["effort_breakdown"]["ultra"]["total_tokens"],40)
            self.assertGreater(row["quota_estimate_percent"],0)

    def test_large_worker_index_resumes_without_losing_its_root_or_effort(self):
        self.thread("root",[("a",10,90,100,100,"completed","root answer",None)])
        padding=dict(type="compacted",payload=dict(replacement_history=["q"*(17*1024*1024)]))
        ctx=dict(type="turn_context",payload=dict(model="gpt-6.3-astra",root_turn_id="a",effort="low"))
        end=event(55,"token_count",info=dict(total_token_usage=usage(70),last_token_usage=usage(30)))
        self.thread("nested",[("ca",20,60,40,40,"completed","nested",[padding,ctx,end])],created=15,updated=60)
        with self.db("state_5.sqlite") as db:
            db.execute("INSERT INTO thread_spawn_edges VALUES('root','nested','completed')")
        reader=Reader(self.folder)
        for i in range(4):
            reader.quota.result_cache.clear()
            result=self.query(reader)
            self.assertLessEqual(result["history_bytes_read"],REQUEST_BYTES)
        for row in (result,result["history_rows"][0]):
            self.assertEqual(row["subagent_count"],1)
            self.assertEqual(row["task_usage"]["total_tokens"],170)
            self.assertEqual(row["effort_breakdown"]["low"]["total_tokens"],30)
            self.assertGreater(row["quota_estimate_percent"],0)

    def test_missing_cumulative_baseline_is_unknown_not_zero(self):
        self.thread("root", [("a", 10, 20, 100, 20, "completed", "Unproven", None)])
        path = self.folder / "root.jsonl"
        # Projected start is not the beginning of the session, but its bounded
        # predecessor contains no numeric baseline.
        prefix = b'{"type":"response_item","payload":{"type":"message"}}\n'
        path.write_bytes(prefix + path.read_bytes())
        with self.db("thread_history_1.sqlite") as c:
            c.execute("UPDATE thread_turns SET rollout_byte_offset=?", (len(prefix),))
        row = self.query()["history_rows"][0]
        self.assertIsNone(row["task_usage"])
        self.assertIsNone(row["task_usage_lower_bound"])
        self.assertFalse(row["task_usage_complete"])

    def test_offset_zero_does_not_make_inherited_cumulative_usage_task_usage(self):
        self.thread("root", [("a", 10, 20, 100, 20, "completed", "Inherited baseline", None)])
        result = self.query()
        row = result["history_rows"][0]
        # The latest and historical readers must both decline an unproven
        # cumulative total, even when its projected start is byte zero.
        self.assertIsNone(result["turn_usage"])
        self.assertIsNone(row["task_usage"])
        self.assertIsNone(row["task_usage_lower_bound"])
        self.assertFalse(row["task_usage_complete"])

    def test_baseline_beyond_small_window_is_found_once_within_bounded_backtrack(self):
        padding = dict(type="response_item", payload=dict(type="message", role="user", content="x" * (700 * 1024)))
        self.thread("root", [("a", 10, 20, 100, 100, "completed", "Previous", [padding]),
                             ("b", 30, 40, 150, 50, "completed", "After image", None)])
        r = Reader(self.folder)
        result = self.query(r)
        row = next(v for v in result["history_rows"] if v["turn_id"] == "b")
        self.assertEqual(result["turn_usage"]["total_tokens"], 50)
        self.assertEqual(row["task_usage"]["total_tokens"], 50)
        self.assertTrue(row["task_usage_complete"])
        self.assertLessEqual(result["history_bytes_read"], REQUEST_BYTES)
        self.assertEqual(self.query(r)["history_bytes_read"], 0)

    def test_baseline_record_crossing_small_window_boundary_is_not_lost(self):
        padding = dict(type="response_item", payload=dict(type="message", role="user", content="x" * BASELINE_BYTES))
        path, offsets = self.thread("root", [("a", 10, 20, 100, 100, "completed", "Previous", [padding]),
                                            ("b", 30, 40, 150, 50, "completed", "After boundary", None)])
        data = path.read_bytes()
        token = data.index(b'"token_count"')
        line_start = data.rfind(b"\n", 0, token) + 1
        line_end = data.index(b"\n", token) + 1
        target = line_start + (line_end - line_start) // 2 + BASELINE_BYTES
        trim = offsets["b"] - target
        self.assertGreater(trim, 0)
        path.write_bytes(data.replace(b"x" * BASELINE_BYTES, b"x" * (BASELINE_BYTES - trim), 1))
        with self.db("thread_history_1.sqlite") as c:
            c.execute("UPDATE thread_turns SET rollout_byte_offset=? WHERE turn_id='b'", (target,))
        result = self.query()
        row = next(v for v in result["history_rows"] if v["turn_id"] == "b")
        self.assertEqual(result["turn_usage"]["total_tokens"], 50)
        self.assertEqual(row["task_usage"]["total_tokens"], 50)

    def test_cold_page_load_is_bounded_and_warm_page_does_no_log_reads(self):
        groups = [(str(i), 10 + i * 10, 15 + i * 10, (i + 1) * 10, 10, "completed", "Answer " + str(i), None) for i in range(9)]
        self.thread("root", groups)
        r = Reader(self.folder)
        first = self.query(r)
        self.assertEqual(len(first["history_rows"]), 4)
        self.assertTrue(first["history_pending"])
        second = self.query(r)
        self.assertEqual(len(second["history_rows"]), 8)
        third = self.query(r)
        self.assertEqual(len(third["history_rows"]), 9)
        self.assertFalse(third["history_pending"])
        warm = self.query(r)
        self.assertEqual(warm["history_bytes_read"], 0)
        self.assertLessEqual(first["history_bytes_read"], REQUEST_BYTES)

    def test_cursor_ends_old_page_at_newer_turn_boundary(self):
        self.thread("root", [(str(i), 10 + i * 10, 15 + i * 10, (i + 1) * 100, 100, "completed", "Answer " + str(i), None) for i in range(6)])
        r = Reader(self.folder)
        page = self.query(r, history_limit=2)
        self.assertEqual({v["turn_id"] for v in page["history_rows"]}, {"5", "4"})
        self.assertEqual(page["history_next_before_ordinal"], 4)
        page = self.query(r, history_limit=2, history_before_ordinal=4)
        self.assertEqual({v["turn_id"] for v in page["history_rows"]}, {"3", "2"})
        self.assertTrue(all(v["task_usage"]["total_tokens"] == 100 for v in page["history_rows"]))

    def test_large_turn_is_bounded_and_endpoint_delta_does_not_include_next(self):
        huge = dict(type="response_item", payload=dict(type="message", role="user", content="x" * (3 * 1024 * 1024)))
        middle_token = event(15, "token_count", info=dict(total_token_usage=usage(150), last_token_usage=usage(50)))
        self.thread("root", [("a", 10, 20, 100, 100, "completed", "Long task", [huge, middle_token]),
                             ("b", 30, 40, 250, 100, "completed", "After long task", None)])
        row = next(v for v in self.query()["history_rows"] if v["turn_id"] == "a")
        self.assertEqual(row["task_usage"]["total_tokens"], 150)
        self.assertIn("unknown", row["task_usage_by_model"])
        self.assertIsNone(row["quota_estimate_percent"])

    def test_modest_turn_above_tail_size_retains_proven_model_and_quota(self):
        # Regression: a real 1.3 MiB task had complete token endpoints but its
        # entire root usage became model=unknown solely at the 1 MiB threshold.
        padding = dict(type="response_item", payload=dict(type="message", role="user", content="x" * (1300 * 1024)))
        self.thread("root", [("a", 10, 20, 100, 100, "completed", "Modest task", [padding]),
                             ("b", 30, 40, 250, 150, "completed", "Next task", None)])
        r = Reader(self.folder)
        config = dict(enabled=True, model="gpt-6.1-sol", plan="pro_200", raw_weekly_tokens=10000,
                      source_url="https://example.com/empirical-test")
        r.quota.prior = lambda result, model: forum_prior(result, model, config)
        result = self.query(r)
        row = next(v for v in result["history_rows"] if v["turn_id"] == "a")
        self.assertTrue(row["task_usage_complete"])
        self.assertEqual(set(row["task_usage_by_model"]), {"gpt-6.1-sol"})
        self.assertEqual(row["quota_estimate_percent"], 1)
        self.assertEqual(row["quota_estimate_method"], "forum_prior_low_confidence")
        self.assertLessEqual(result["history_bytes_read"], REQUEST_BYTES)
        self.assertEqual(self.query(r)["history_bytes_read"], 0)

    def test_rendered_fingerprint_removes_markdown_only_content(self):
        markdown = "**Ready**\n1. [Docs](https://example.com)\n```python\nprint(1)\n```\nLast."
        rendered = "Ready\nDocs\nprint(1)\nLast."
        self.assertEqual(normalize_rendered_text(markdown), normalize_rendered_text(rendered))
        self.assertEqual(fingerprint("Привет! 123")["match_prefix"], "привет123")

    def test_cold_visible_sql_projection_skips_page_queue_and_unrelated_logs(self):
        self.thread("root", [(str(i), 10 + i * 10, 15 + i * 10, (i + 1) * 10, 10, "completed", "Projected answer " + str(i) + " [Notes](<D:/Local files/README.md:384>)", None) for i in range(100)])
        self.projection()
        r = Reader(self.folder)
        r.historical = HistoricalTelemetry(r, Rollout)
        called = []
        original = r.historical._attempt
        def attempt(path, row, budget):
            called.append(row["turn_id"])
            return original(path, row, budget)
        r.historical._attempt = attempt
        result = self.query(r, history_matches=self.wanted("Projected answer 0 Notes (line 384)"))
        self.assertIsNone(result["history_error"])
        old = next(v for v in result["history_rows"] if v["turn_id"] == "0")
        self.assertEqual(old["task_usage"]["total_tokens"], 10)
        self.assertTrue(old["match_projected"])
        self.assertTrue(old["match_projection_complete"])
        self.assertFalse(old["match_ambiguous"])
        self.assertEqual(called, ["0"])
        self.assertLess(result["history_bytes_read"], 256 * 1024)

    def test_hud_resolved_visible_row_does_not_read_unrelated_history_page(self):
        self.thread("root", [(str(i), 10+i*10, 15+i*10, (i+1)*10, 10, "completed", "Answer "+str(i), None) for i in range(100)])
        self.projection()
        r = Reader(self.folder)
        r.historical = HistoricalTelemetry(r, Rollout)
        calls = []
        original = r.historical._row_key
        def tracked(thread, row):
            calls.append(row["turn_id"])
            return original(thread, row)
        r.historical._row_key = tracked
        for _ in range(2):
            result = self.query(r, history_matches=self.wanted("Answer 0"), history_visible_only=True)
            self.assertIsNone(result["history_error"])
            self.assertEqual([x["turn_id"] for x in result["history_rows"]], ["0"])
            self.assertFalse(result["history_pending"])
            self.assertIsNone(result["history_next_before_ordinal"])
            self.assertEqual(set(calls), {"0"})
        # Legacy titles without a projection must still make progress on the page.
        fallback = self.query(r, history_matches=self.wanted("Answer 0")+self.wanted("Missing"), history_visible_only=True)
        self.assertIn("99", [v["turn_id"] for v in fallback["history_rows"]])
        self.assertIsNone(fallback["history_error"])
        self.assertIn("99", calls)

    def test_projected_duplicate_final_text_is_explicitly_ambiguous(self):
        self.thread("root", [("a", 10, 20, 100, 100, "completed", "Same", None),
                             ("b", 30, 40, 300, 200, "completed", "Same", None)])
        self.projection()
        result = self.query(history_matches=self.wanted("Same"))
        self.assertEqual({v["turn_id"] for v in result["history_rows"]}, {"a", "b"})
        self.assertTrue(all(v["match_ambiguous"] for v in result["history_rows"]))

    def test_sealed_latest_native_end_survives_restart_without_log_reads(self):
        path, _ = self.thread("root", [("done", 10, 20, 100, 100, "completed", "Final native item", None)])
        self.projection()
        # A later unrelated record is outside the native terminal byte boundary.
        with path.open("ab") as stream:
            stream.write(json.dumps(event(25, "token_count", info=dict(total_token_usage=usage(900), last_token_usage=usage(800)))).encode() + b"\n")
        r = Reader(self.folder)
        first = self.query(r)
        self.assertEqual(first["history_rows"][0]["task_usage"]["total_tokens"], 100)
        r.historical._flush_persistent(force=True)
        cache = r.historical.cache_path
        self.assertTrue(cache.exists())
        self.assertLess(cache.stat().st_size, 4 * 1024 * 1024)
        restored = self.query(Reader(self.folder), history_matches=self.wanted("Final native item"))
        self.assertEqual(restored["history_rows"][0]["task_usage"]["total_tokens"], 100)
        self.assertEqual(restored["history_bytes_read"], 0)

    def test_cached_old_match_outside_page_is_immediate_on_legacy_restart(self):
        self.thread("root", [(str(i), 10 + i * 10, 15 + i * 10, (i + 1) * 10, 10, "completed", "Legacy answer " + str(i), None) for i in range(100)])
        r = Reader(self.folder)
        first = self.query(r, history_before_ordinal=1, history_limit=1)
        self.assertEqual(first["history_rows"][0]["turn_id"], "0")
        r.historical._flush_persistent(force=True)
        restored = self.query(Reader(self.folder), history_matches=self.wanted("Legacy answer 0"))
        self.assertEqual(restored["history_rows"][0]["turn_id"], "0")
        self.assertEqual(restored["history_bytes_read"], 0)

    def test_persisted_rows_are_invalidated_by_rollout_rotation(self):
        path, _ = self.thread("root", [("old", 10, 20, 100, 100, "completed", "Old", None),
                                       ("new", 30, 40, 200, 100, "completed", "New", None)])
        r = Reader(self.folder)
        self.query(r)
        r.historical._flush_persistent(force=True)
        replacement = path.with_suffix(".replacement")
        events = [json.loads(line) for line in path.read_bytes().splitlines()]
        for value in events:
            info = value.get("payload", {}).get("info")
            if info:
                info["total_token_usage"]["input_tokens"] += 200
                info["total_token_usage"]["total_tokens"] += 200
                if info["last_token_usage"]["total_tokens"] == 100 and value["timestamp"] == 11:
                    info["last_token_usage"] = usage(300)
        replacement.write_bytes(b"".join(json.dumps(v).encode() + b"\n" for v in events))
        replacement.replace(path)
        restored = self.query(Reader(self.folder), history_before_ordinal=1, history_limit=1)
        self.assertEqual(restored["history_rows"][0]["task_usage"]["total_tokens"], 300)
        self.assertGreater(restored["history_bytes_read"], 0)

    def test_corrupt_disk_cache_is_ignored_and_partial_usage_is_not_persisted(self):
        self.thread("root", [("bad", 10, 20, 100, 20, "completed", "Unproven", None)])
        self.projection()
        (self.folder / "overlay-history-v1.json").write_text('{"version":1,"rows":[', encoding="utf-8")
        r = Reader(self.folder)
        result = self.query(r, history_matches=self.wanted("Unproven"))
        self.assertIsNone(result["history_error"])
        self.assertIsNone(result["history_rows"][0]["task_usage"])
        self.assertEqual(len(r.historical.persisted), 0)

    def proof_fixture(self):
        huge = dict(type="response_item", payload=dict(type="message", role="user", content="x" * (3 * 1024 * 1024)))
        endpoint = event(15, "token_count", info=dict(total_token_usage=usage(100), last_token_usage=usage(100)))
        self.thread("root", [("done", 10, 20, 100, 100, "completed", "Projected complete answer", [huge, endpoint])])
        self.projection()
        reader = Reader(self.folder)
        history = HistoricalTelemetry(reader, Rollout)
        thread, confidence, _ = reader.resolve(dict(thread_id="root"))
        request = dict(history_matches=self.wanted("Projected complete answer"))
        original = history.query(thread, request, confidence)["history_rows"][0]
        self.assertEqual(set(original["task_usage_by_model"]), {"unknown"})
        self.assertIsNone(original["quota_estimate_percent"])
        current = dict(original, task_chain_usage_complete=True, task_usage_by_model={"gpt-6.1-sol": usage(100)},
                       quota_estimate_percent=.25, quota_estimate_method="observed_current_fixture", quota_estimate_error=None)
        return reader, history, thread, confidence, request, current

    def test_exact_complete_current_snapshot_restores_quota_and_persists_model_proof(self):
        reader, history, thread, confidence, request, current = self.proof_fixture()
        accepted = history.query(thread, request, confidence, current=current)["history_rows"][0]
        self.assertEqual(accepted["quota_estimate_percent"], .25)
        self.assertEqual(accepted["task_usage_by_model"], {"gpt-6.1-sol": usage(100)})
        self.assertEqual(accepted["history_proof_source"], "current_snapshot_exact_match")
        history._flush_persistent(force=True)
        restored = HistoricalTelemetry(reader, Rollout).query(thread, request, confidence)
        self.assertEqual(restored["history_bytes_read"], 0)
        self.assertEqual(restored["history_rows"][0]["quota_estimate_percent"], .25)
        self.assertEqual(restored["history_rows"][0]["history_proof_source"], "current_snapshot_exact_match")
        # Repeated unchanged matches must not trigger periodic cache rewrites.
        history.query(thread, request, confidence, current=current)
        self.assertFalse(history._persist_dirty)

    def test_other_turn_or_mismatched_current_counts_cannot_donate_quota(self):
        reader, history, thread, confidence, request, current = self.proof_fixture()
        for change in (dict(turn_id="other"), dict(thread_id="other"), dict(task_usage=usage(101)),
                       dict(task_elapsed_ms=9999), dict(match_prefix="wrong"), dict(task_chain_usage_complete=False)):
            with self.subTest(change=change):
                # A second pass may prove the model from the old answer's own
                # journal. A mismatched live row must never donate its 0.25%.
                source=history.query(thread,request,confidence)["history_rows"][0]
                rejected = history.query(thread, request, confidence, current=dict(current, **change))["history_rows"][0]
                self.assertEqual(rejected["quota_estimate_percent"],source["quota_estimate_percent"])
                self.assertNotEqual(rejected["quota_estimate_percent"],current["quota_estimate_percent"])
                unknown=dict(source,quota_estimate_percent=None)
                self.assertIsNone(history._current_proof(unknown,dict(current,**change))["quota_estimate_percent"])
                self.assertNotIn("history_proof_source", rejected)

    def test_giant_tool_after_last_usage_cannot_turn_unread_endpoint_into_zero(self):
        huge = dict(type="response_item", payload=dict(type="message", role="user", content="x" * (3 * 1024 * 1024)))
        self.thread("root", [("done", 10, 20, 100, 100, "completed", "Final after giant tool", [huge])])
        self.projection()
        result = self.query(history_matches=self.wanted("Final after giant tool"))
        row = result["history_rows"][0]
        self.assertIsNone(row["task_usage"])
        self.assertIsNone(row["task_usage_lower_bound"])
        self.assertFalse(row["task_usage_complete"])
        self.assertIn("historical_endpoint_outside_bounded_range", row["warnings"])


if __name__ == "__main__":
    unittest.main()
