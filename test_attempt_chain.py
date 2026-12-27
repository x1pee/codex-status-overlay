import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from telemetry import Reader,select_attempt_chain

F=("input_tokens","cached_input_tokens","output_tokens","reasoning_output_tokens","total_tokens")
def u(n,c=0,o=0):return dict(zip(F,(n,c,o,0,n+o)))
def event(t,kind,**kw):return dict(type="event_msg",timestamp=t,payload=dict(type=kind,**kw))
def token(t,total,last):return event(t,"token_count",info=dict(total_token_usage=total,last_token_usage=last))
def context(t):return dict(type="turn_context",timestamp=t,payload=dict(model="gpt-6.1-sol"))

class AttemptChainTests(unittest.TestCase):
    def fixture(self,folder):
        path=Path(folder)/"rollout.jsonl";offsets={};blob=b""
        groups=[("base",10,30,u(100,0,10),u(100,0,10)),("a",100,110,u(150,40,15),u(50,40,5)),("b",1000,1010,u(200,80,20),u(50,40,5)),("c",2000,None,u(240,100,25),u(40,20,5))]
        for turn,start,end,total,last in groups:
            offsets[turn]=len(blob);events=[event(start,"task_started",turn_id=turn),context(start),token(start+1,total,last)]
            if end:events.append(event(end,"turn_aborted" if turn=="a" else "task_complete",turn_id=turn))
            blob+=("\n".join(json.dumps(e) for e in events)+"\n").encode()
        path.write_bytes(blob)
        rows=[dict(turn_id=t,status=s,started_at=a,completed_at=b,duration_ms=d,rollout_byte_offset=offsets[t]) for t,s,a,b,d in [("c","inProgress",2000,None,None),("b","completed",1000,1010,10000),("a","failed",100,110,10000),("base","completed",10,30,20000)]]
        return path,rows

    def response(self,turn,status,started,ended,duration,usage):
        return dict(turn_id=turn,turn_status=status,started_at=started,completed_at=ended,duration_ms=duration,turn_usage=usage,turn_usage_by_model={"gpt-6.1-sol":usage})

    def test_long_retry_chain_advances_in_bounded_slices(self):
        with tempfile.TemporaryDirectory() as folder:
            path,rows=self.fixture(folder)
            data=path.read_bytes()
            # A large tool response follows the failed attempt. Include only
            # this attempt and its retry, exactly as on an active last turn.
            boundary=rows[1]["rollout_byte_offset"]
            padding=json.dumps(dict(type="response_item",payload={"output":"a"*(17*1024*1024)})).encode()+b"\n"
            path.write_bytes(data[:boundary]+padding+data[boundary:rows[0]["rollout_byte_offset"]])
            rows[1]["rollout_byte_offset"]+=len(padding)
            r=Reader(folder)
            response=self.response("b","completed",1000,1010,10000,u(50,40,5))
            result=r.chain(path,response,rows[1:])
            self.assertFalse(result["task_chain_usage_complete"])
            for i in range(4):
                result=r.chain(path,response,rows[1:])
                if result["task_chain_usage_complete"]:break
            self.assertTrue(result["task_chain_usage_complete"])
            self.assertEqual(result["task_elapsed_ms"],20000)
            self.assertEqual(result["root_task_usage"],u(100,80,10))

    def test_failed_retry_completed_chain_and_idle_gap_excluded(self):
        with tempfile.TemporaryDirectory() as folder:
            path,rows=self.fixture(folder);r=Reader(folder)
            response=self.response("b","completed",1000,1010,10000,u(50,40,5))
            result=r.chain(path,response,rows[1:])
            self.assertEqual(result["task_attempt_ids"],["a","b"])
            self.assertEqual(result["task_elapsed_ms"],20000)
            self.assertEqual(result["root_task_usage"],u(100,80,10))
            self.assertTrue(result["task_chain_usage_complete"])
            self.assertEqual(r.chain(path,response,rows[1:]),result)

    def test_retry_in_progress_includes_failed_then_new_task_resets_after_done(self):
        with tempfile.TemporaryDirectory() as folder:
            path,rows=self.fixture(folder);r=Reader(folder)
            retry=dict(rows[1],status="inProgress",completed_at=None,duration_ms=None)
            response=self.response("b","in_progress",1000,None,3000,u(50,40,5))
            result=r.chain(path,response,[retry]+rows[2:])
            self.assertEqual(result["task_elapsed_ms"],13000)
            self.assertEqual(result["task_attempt_count"],2)
            fresh=r.chain(path,self.response("c","in_progress",2000,None,2000,u(40,20,5)),rows)
            self.assertEqual(fresh["task_attempt_ids"],["c"])
            self.assertEqual(fresh["task_elapsed_ms"],2000)
            self.assertEqual(fresh["root_task_usage"],u(40,20,5))

    def test_interrupted_failed_chain_and_missing_prior_duration_are_unknown(self):
        rows=[dict(turn_id="b",status="failed",started_at=1000,completed_at=1010,duration_ms=10000),dict(turn_id="a",status="interrupted",started_at=100,completed_at=110,duration_ms=10000),dict(turn_id="base",status="completed")]
        chain,error=select_attempt_chain(rows,{"turn_id":"b"})
        self.assertEqual([r["turn_id"] for r in chain],["a","b"])
        self.assertIsNone(error)
        with tempfile.TemporaryDirectory() as folder:
            path,fixture=self.fixture(folder);fixture[2]["duration_ms"]=None;fixture[2]["completed_at"]=None
            result=Reader(folder).chain(path,self.response("b","completed",1000,1010,10000,u(50,40,5)),fixture[1:])
            self.assertIsNone(result["task_elapsed_ms"])

    def test_missing_earlier_usage_never_discards_failed_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"x.jsonl"
            events=[event(100,"task_started",turn_id="a"),context(100),token(101,u(150),u(50)),event(110,"turn_aborted",turn_id="a"),event(1000,"task_started",turn_id="b"),context(1000),token(1001,u(200),u(50))]
            path.write_text("\n".join(json.dumps(e) for e in events)+"\n")
            rows=[dict(turn_id="b",status="inProgress",started_at=1000,duration_ms=None),dict(turn_id="a",status="failed",started_at=100,completed_at=110,duration_ms=10000,rollout_byte_offset=0)]
            result=Reader(folder).chain(path,self.response("b","in_progress",1000,None,2000,u(50)),rows)
            self.assertFalse(result["task_chain_usage_complete"])
            self.assertIsNone(result["root_task_usage"])
            self.assertEqual(result["task_attempt_count"],2)

    def test_reader_pipeline_aggregates_retry_chain_with_quota_family_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            path,rows=self.fixture(folder)
            # Keep latest completed b; the next independent c has not started yet.
            path.write_bytes(path.read_bytes()[:rows[0]["rollout_byte_offset"]])
            c=sqlite3.connect(str(Path(folder)/"state_5.sqlite"))
            c.execute("CREATE TABLE threads(id,name,title,model,rollout_path,tokens_used,archived,created_at,updated_at)")
            c.execute("INSERT INTO threads VALUES('root','Root','Root','gpt-6.1-sol',?,220,0,0,1010)",(str(path),))
            c.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id,status)");c.commit();c.close()
            c=sqlite3.connect(str(Path(folder)/"thread_history_1.sqlite"))
            c.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,started_at,completed_at,duration_ms,rollout_byte_offset,rollout_ordinal)")
            for ordinal,row in enumerate(reversed(rows[1:])):
                c.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?)",("root",row["turn_id"],row["status"],row["started_at"],row["completed_at"],row["duration_ms"],row["rollout_byte_offset"],ordinal))
            c.commit();c.close()
            result=Reader(folder).query({"thread_id":"root"})
            self.assertIsNone(result["error"])
            self.assertEqual(result["turn_status"],"completed")
            self.assertEqual(result["turn_usage"],u(50,40,5))
            self.assertEqual(result["task_usage"],u(100,80,10))
            self.assertEqual(result["task_elapsed_ms"],20000)
            self.assertEqual(result["task_attempt_ids"],["a","b"])

if __name__=="__main__":unittest.main()
