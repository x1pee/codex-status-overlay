import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from quota_estimator import Samples,QuotaEstimator,allocation,forum_prior


def usage(n):return dict(input_tokens=n,cached_input_tokens=0,output_tokens=n,reasoning_output_tokens=0,total_tokens=2*n)
def sample(stamp,n,used=None,last=None):
    payload=dict(type="token_count",info=dict(total_token_usage=usage(n),last_token_usage=usage(n if last is None else last)))
    if used is not None:payload["rate_limits"]={"primary":dict(window_minutes=10080,used_percent=used,resets_at=999999)}
    return dict(type="event_msg",timestamp=stamp,payload=payload)


class QuotaTests(unittest.TestCase):
    def test_forum_fallback_is_guarded_and_measured_takes_priority(self):
        config=dict(enabled=True,model="gpt-6.1-sol",plan="pro_200",raw_weekly_tokens=10380000000,source_url="https://www.reddit.com/r/codex/example")
        result=dict(task_usage=usage(51900000),quota_estimate_percent=None,quota_estimate_error="quota_baseline_unavailable")
        fallback=forum_prior(result,"gpt-6.1-sol",config)
        self.assertEqual(fallback["quota_estimate_percent"],1.0)
        self.assertEqual(fallback["quota_estimate_method"],"forum_prior_low_confidence")
        self.assertEqual(forum_prior(result,"other-model",config),result)
        self.assertEqual(forum_prior(result,"gpt-6.1-sol",dict(config,plan="plus")),result)
        measured=dict(result,quota_estimate_percent=.75)
        self.assertEqual(forum_prior(measured,"gpt-6.1-sol",config),measured)

    def test_quota_reset_and_zero_resolution_are_unknown(self):
        base=dict(window_minutes=10080,used_percent=30,resets_at=999999)
        self.assertEqual(allocation(base,base,1,2),(None,"account_delta_below_reported_resolution"))
        self.assertEqual(allocation(base,dict(base,resets_at=888888),1,2),(None,"quota_window_changed"))
        self.assertEqual(allocation(base,dict(base,used_percent=29),1,2),(None,"quota_counter_decreased"))
        short=dict(base,window_minutes=300)
        self.assertEqual(allocation(short,dict(short,used_percent=32),1,2),(None,"weekly_quota_window_required"))

    def test_pro_100_does_not_reuse_pro_200_forum_capacity(self):
        config=dict(enabled=True,plan="pro_100",model="gpt-6.1-sol",raw_weekly_tokens=10380000000,source_url="https://example.com/reference")
        result=dict(task_usage=usage(1000),quota_estimate_percent=None)
        self.assertEqual(forum_prior(result,"gpt-6.1-sol",config),result)

    def test_family_share_and_completed_freeze(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder)
            paths={k:home/(k+".jsonl") for k in ("root","child","other")}
            rows={"root":[sample(90,10,30),sample(110,50,32)],
                  "child":[sample(105,10,32)],"other":[sample(90,100,30),sample(110,150,32)]}
            for k,path in paths.items():
                events=[dict(type="turn_context",payload=dict(model="gpt-6.2-sol"))]+rows[k]
                path.write_text("\n".join(json.dumps(x) for x in events)+"\n",encoding="utf-8")
            c=sqlite3.connect(str(home/"state_5.sqlite"))
            c.execute("CREATE TABLE threads(id TEXT,rollout_path TEXT,model TEXT,created_at INTEGER,updated_at INTEGER)")
            c.execute("CREATE TABLE thread_spawn_edges(parent_thread_id TEXT,child_thread_id TEXT,status TEXT)")
            c.executemany("INSERT INTO threads VALUES(?,?,?,?,?)",[(k,str(paths[k]),"gpt-6.1-sol",101 if k=="child" else 80,110) for k in paths])
            c.execute("INSERT INTO thread_spawn_edges VALUES('root','child','open')");c.commit();c.close()
            estimator=QuotaEstimator(home)
            estimator.personal_enabled=lambda:True
            estimator.prior=lambda result, model:result  # Isolate the account-allocation fixture from the installed plan.
            response=dict(thread_id="root",turn_id="turn",started_at=100,completed_at=120,turn_usage=usage(40))
            result=estimator.enrich(response)
            self.assertEqual(result["task_usage"],usage(50))
            self.assertEqual(result["subagent_count"],1)
            self.assertAlmostEqual(result["quota_estimate_percent"],1.0)
            self.assertAlmostEqual(result["quota_estimate_local_share"],.5)
            with paths["other"].open("a",encoding="utf-8") as f:f.write(json.dumps(sample(130,500,50))+"\n")
            self.assertEqual(estimator.enrich(response),result)
            active=dict(response,completed_at=None)
            first=estimator.enrich(active)
            second=estimator.enrich(dict(active,turn_usage=usage(50)))
            self.assertEqual(first["task_usage"],usage(50))
            self.assertEqual(second["task_usage"],usage(60))

    def test_counter_regression_refuses_interval(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"r.jsonl";p.write_text("\n".join(json.dumps(x) for x in (sample(90,100),sample(110,50)))+"\n")
            r=Samples(p,100);r.poll()
            self.assertEqual(r.interval(100,120,80),(None,"local_token_counter_decreased"))


if __name__=="__main__":unittest.main()
