import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import telemetry
import quota_estimator

F=telemetry.FIELDS
def u(n):return dict(zip(F,(n,0,n,0,2*n)))
def ev(t,kind,**p):return dict(type="event_msg",timestamp=t,payload=dict(type=kind,**p))
def token(t,n,last):return ev(t,"token_count",info=dict(total_token_usage=u(n),last_token_usage=u(last)))
def line(e):return (json.dumps(e)+"\n").encode()

class BoundedTests(unittest.TestCase):
    def test_native_count_before_first_legacy_sample_is_not_added_twice(self):
        thread="11111111-1111-7111-b111-111111111111"
        r=telemetry.Rollout(thread+".jsonl")
        r.consume(ev(100,"task_started",turn_id="a"))
        row=dict(type="token_usage_record",payload=dict(turn_id="a",thread_id=thread,
                 response_id="r",model="gpt-6.3-astra",turn_token_usage=u(18),usage=u(18)))
        r.consume(row)
        self.assertEqual(r.lower_bound(),u(18))
        r.consume(token(110,18,18))
        r.consume(row)
        self.assertEqual(r.endpoint_usage(),u(18))

    def test_history_baseline_skips_adjacent_large_tool_output(self):
        import history_telemetry as history
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"x.jsonl"
            prefix=b"x"*3000000+b"\n"+line(token(90,100,100))+b"x"*80000+b"\n"
            p.write_bytes(prefix)
            budget=history.Budget(400000)
            reader=history.HistoricalTelemetry(telemetry.Reader(Path(folder)),telemetry.Rollout)
            self.assertEqual(reader._baseline(p,len(prefix),budget)[0],u(100))
            self.assertLessEqual(budget.read,330000)

    def test_no_partial_json_after_giant_unfinished_line(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"x.jsonl"
            p.write_bytes(b"y"*10000)
            with patch.object(telemetry,"MAX_INITIAL_BYTES",4096):
                r=telemetry.Rollout(p)
                r.initialize(0,dict(turn_id="a",started_at=100,status="inProgress"))
            with p.open("ab") as f:f.write(line(token(110,999,999))+line(token(111,50,5)))
            r.poll()
            self.assertFalse(r.known_counter_regression)
            self.assertEqual(r.lower_bound(),u(5))

    def test_adjacent_counter_does_not_read_megabytes(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"x.jsonl"
            prefix=b"x"*2000000+b"\n"+line(token(90,100,100))
            p.write_bytes(prefix+line(ev(100,"task_started",turn_id="a"))+line(token(110,120,20)))
            r=telemetry.Rollout(p)
            r.initialize(len(prefix))
            self.assertEqual(r.endpoint_usage(),u(20))
            self.assertLess(r.bytes_read,70000)

    def test_split_counter_and_giant_turn_use_disjoint_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"x.jsonl"
            prefix=b"x"*2000000+b"\n"+line(token(90,100,100))+b"x"*65480+b"\n"
            p.write_bytes(prefix+line(ev(100,"task_started",turn_id="a"))+
                          b"y"*9000000+b"\n"+line(token(110,120,20)))
            r=telemetry.Rollout(p)
            r.initialize(len(prefix),dict(turn_id="a",started_at=100,status="inProgress"))
            self.assertEqual(r.endpoint_usage(),u(20))
            self.assertLess(r.bytes_read,500000)

    def test_native_tail_is_only_a_bound_for_the_matching_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            thread="11111111-1111-7111-b111-111111111111"
            p=Path(folder)/(thread+".jsonl")
            def native(turn,n):
                return line(dict(type="token_usage_record",payload=dict(turn_id=turn,
                    thread_id=thread,response_id="r",model="gpt-6.3-astra",
                    turn_token_usage=u(n),usage=u(3))))
            p.write_bytes(b"y"*10000+b"\n"+native("a",120)+native("b",400))
            with patch.object(telemetry,"MAX_INITIAL_BYTES",4096):
                r=telemetry.Rollout(p)
                r.initialize(0,dict(turn_id="a",started_at=100,status="inProgress"))
            self.assertIsNone(r.endpoint_usage())
            self.assertEqual(r.lower_bound(),u(120))
            r.initial_baseline=u(1000)
            r.session_usage=u(1100)
            # A cumulative endpoint that missed a generation must not take
            # precedence over a larger verified turn snapshot.
            self.assertIsNone(r.endpoint_usage())
            self.assertEqual(r.lower_bound(),u(120))
            r.session_usage=u(1120)
            self.assertEqual(r.endpoint_usage(),u(120))

    def test_giant_tool_record_uses_bounded_endpoints_and_never_parses_middle(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"x.jsonl";prefix=line(token(90,100,100));offset=len(prefix)
            p.write_bytes(prefix+line(ev(100,"task_started",turn_id="a"))+line(dict(type="response_item",payload="x"*200000))+line(dict(type="turn_context",payload=dict(model="gpt-6.1-sol")))+line(token(110,200,50)))
            with patch.multiple(telemetry,MAX_INITIAL_BYTES=4096,MAX_BACKTRACK=4096,MAX_LINE_BYTES=1024):
                r=telemetry.Rollout(p);r.initialize(offset,dict(turn_id="a",started_at=100,status="inProgress"))
            self.assertTrue(r.coverage_partial)
            self.assertLessEqual(r.bytes_read,8192)
            self.assertEqual(r.endpoint_usage(),u(100))
            self.assertEqual(r.turn_usage,u(50))

    def test_missing_baseline_exposes_only_observed_generation_lower_bound(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"x.jsonl";offset=200000
            p.write_bytes(b"x"*offset+line(ev(100,"task_started",turn_id="a"))+line(dict(type="response_item",payload="y"*200000))+line(token(110,200,50)))
            with patch.multiple(telemetry,MAX_INITIAL_BYTES=4096,MAX_BACKTRACK=4096,MAX_LINE_BYTES=1024):
                r=telemetry.Rollout(p);r.initialize(offset,dict(turn_id="a",started_at=100,status="inProgress"))
            self.assertIsNone(r.endpoint_usage())
            self.assertEqual(r.turn_usage,u(50))
            self.assertLessEqual(r.bytes_read,8192)

    def test_incomplete_family_is_explicit_and_known_root_updates_lower_bound(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder);p=home/"child.jsonl"
            p.write_bytes(line(token(90,100,100))+line(dict(type="response_item",payload="x"*200000))+line(token(110,150,50)))
            c=sqlite3.connect(str(home/"state_5.sqlite"));c.execute("CREATE TABLE threads(id,rollout_path,model,created_at,updated_at)");c.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id,status)")
            c.execute("INSERT INTO threads VALUES('child',?,'gpt-6.1-sol',80,110)",(str(p),));c.execute("INSERT INTO thread_spawn_edges VALUES('root','child','open')");c.commit();c.close()
            est=quota_estimator.QuotaEstimator(home);est.personal_enabled=lambda:False;est.prior=lambda r,m:r
            response=dict(thread_id="root",turn_id="a",started_at=100,completed_at=None,model="gpt-6.1-sol",turn_usage=u(100),turn_usage_by_model={"gpt-6.1-sol":u(100)})
            with patch.object(quota_estimator,"MAX_TAIL",4096):result=est.enrich(response)
            self.assertFalse(result["task_usage_complete"])
            self.assertIsNone(result["task_usage"])
            self.assertIsNone(result["quota_estimate_percent"])
            self.assertEqual(result["task_usage_lower_bound"],u(150))
            hot=est.enrich(dict(response,turn_usage=u(110),turn_usage_by_model={"gpt-6.1-sol":u(110)}))
            self.assertEqual(hot["task_usage_lower_bound"],u(160))

if __name__=="__main__":unittest.main()
