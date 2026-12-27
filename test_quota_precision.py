import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from quota_estimator import METHOD, QuotaEstimator, Samples, forum_prior, quota_indicators
from telemetry import Rollout


FIELDS=("input_tokens","cached_input_tokens","output_tokens","reasoning_output_tokens","total_tokens")
def u(n,c=0,o=0):return dict(zip(FIELDS,(n,c,o,0,n+o)))
def token(t,total,last=None):return dict(type="event_msg",timestamp=t,payload=dict(type="token_count",info=dict(total_token_usage=total,last_token_usage=last or total)))
def context(t,model,effort=None):return dict(type="turn_context",timestamp=t,payload=dict(model=model,effort=effort))
def start(t,turn):return dict(type="event_msg",timestamp=t,payload=dict(type="task_started",turn_id=turn))


class PrecisionTests(unittest.TestCase):
    def test_astra_against_two_independent_sessions_from_same_report(self):
        config=json.loads(Path(__file__).with_name("quota-calibration.json").read_text(encoding="utf-8-sig"))
        for uncached,cache,output,points in [(281683,32190773,47560,1.50211),
                                             (26769,329531,1863,.03733)]:
            usage=u(uncached+cache,cache,output)
            record=dict(task_usage=usage,task_usage_by_model={"gpt-6.3-astra":usage},
                        quota_estimate_percent=None)
            actual=forum_prior(record,None,config)["quota_estimate_percent"]
            self.assertLess(abs(actual/points-1),.01)

    def test_astra_reference_and_mixed_efforts(self):
        config=json.loads(Path(__file__).with_name("quota-calibration.json").read_text(encoding="utf-8-sig"))
        astra=u(1569074526,1549707648,3830754)
        parts={"gpt-6.3-astra":astra}
        result=forum_prior(dict(task_usage=astra,task_usage_by_model=parts,
            task_usage_by_effort_model={"gpt-6.3-astra|persistent":astra}),None,config)
        self.assertAlmostEqual(result["quota_estimate_percent"],82.04,places=4)
        self.assertEqual(result["effort_breakdown"]["persistent"]["weekly_percent"],82.04)
        sol=u(3549575)
        combined={k:sol[k]+astra[k] for k in FIELDS}
        mixed=forum_prior(dict(task_usage=combined,task_usage_by_model={**parts,"gpt-6.2-sol":sol}),None,config)
        self.assertAlmostEqual(mixed["quota_estimate_percent"],83.04,places=4)

    def test_astra_and_legacy_rates_all_efforts_including_cached_reasoning(self):
        config=dict(enabled=True,plan="pro_100",pro100_reference=dict(source_url="https://example.com/ref",
                    weekly_used_percent=100,usage_by_model={"gpt-6.2-sol":u(10000)}))
        # One uncached, ten cached, one output including reasoning.
        sample=dict(u(11,10,1),reasoning_output_tokens=1)
        for name,cost in {"gpt-6.3-astra":26,"gpt-6.2-astra":26,"gpt-6-astra":35,
                    "gpt-6.2-sol":6.5,"gpt-6.1-sol":6.5,"gpt-6-sol":7,"gpt-6.1-terra":3.25,
                    "gpt-6-luna":.35,"gpt-5.6-sol":20,"gpt-5.6-luna":.8,"gpt-5.6-terra":8}.items():
            for effort in ("low","medium","high","xhigh","max","ultra"):
                with self.subTest(model=name,effort=effort):
                    r=Rollout("unused")
                    for ev in (start(1,"a"),context(2,name,effort),token(3,sample),token(4,sample)):r.consume(ev)
                    data=dict(task_usage=r.turn_usage,task_usage_by_model=r.turn_usage_by_model,
                              task_usage_by_effort_model=r.turn_usage_by_effort_model)
                    result=forum_prior(data,name,config)
                    self.assertAlmostEqual(result.get("quota_estimate_percent"),cost/100,places=8)
                    self.assertEqual(result["effort_breakdown"][effort]["total_tokens"],12)
                    quota_indicators(result)
                    self.assertEqual(result["task_cost_indicators"]["relative_weighted_units"],cost)

    def test_effort_names_and_no_cross_turn_model_leak(self):
        r=Rollout("unused")
        for ev in (start(1,"a"),context(2,"gpt-6.3-astra","extra_high"),token(3,u(10))):r.consume(ev)
        self.assertIn("gpt-6.3-astra|xhigh",r.turn_usage_by_effort_model)
        r.consume(start(4,"b"));r.consume(token(5,u(20),u(10)))
        self.assertEqual(r.turn_usage_by_effort_model,{"unknown|unknown":u(10)})

    def test_first_generation_does_not_stay_empty_in_hot_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder)
            with sqlite3.connect(home/"state_5.sqlite") as db:
                db.execute("CREATE TABLE threads(id,rollout_path,model,created_at,updated_at)")
                db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
            db.close()
            est=QuotaEstimator(home)
            est.configuration=lambda:dict(enabled=True,plan="pro_100",pro100_reference=dict(
                source_url="https://example.com/hud",weekly_used_percent=100,usage_by_model={"gpt-6.2-sol":u(10000000)}))
            request=dict(thread_id="root",turn_id="one",started_at=100,model="gpt-6.3-astra")
            self.assertIsNone(est.enrich(request)["task_usage"])
            hot=est.enrich(dict(request,turn_usage=u(90),turn_usage_by_model={"gpt-6.3-astra":u(90)},
                                 turn_usage_by_effort_model={"gpt-6.3-astra|low":u(90)}))
            self.assertEqual(hot["task_usage"],u(90))
            self.assertGreater(hot["quota_estimate_percent"],0)


    def test_effort_percentages_follow_recorded_tokens_and_sum_to_task(self):
        model="gpt-6.2-sol"
        reader=Rollout("unused")
        reader.consume(start(100,"mixed"))
        for i,(mode,total,delta) in enumerate((("xhigh",u(300,300),u(300,300)),
                                               ("max",u(600,300),u(300)),
                                               ("ultra",u(900,300,30),u(300,0,30)))):
            reader.consume(context(101+i*2,model,mode))
            reader.consume(token(102+i*2,total,delta))
            reader.consume(token(102+i*2,total,delta))
        result=dict(task_usage=reader.turn_usage,task_usage_by_model=reader.turn_usage_by_model,
                    task_usage_by_effort_model=reader.turn_usage_by_effort_model)
        config=dict(plan="pro_100",enabled=True,pro100_reference=dict(source_url="https://example.com/ref",
                    weekly_used_percent=100,usage_by_model={model:u(8650)}))
        counted=forum_prior(result,model,config)
        groups=counted["effort_breakdown"]
        self.assertEqual({k:v["total_tokens"] for k,v in groups.items()},{"xhigh":300,"max":300,"ultra":330})
        self.assertAlmostEqual(sum(v["weekly_percent"] for v in groups.values()),counted["quota_estimate_percent"],places=4)
        self.assertLess(groups["xhigh"]["weekly_percent"],groups["max"]["weekly_percent"])

    def test_pro100_uses_whole_mixed_model_week_and_preserves_personal_estimate(self):
        reference=dict(source_url="https://example.com/pro100",weekly_used_percent=100,
            usage_by_model={"gpt-6.2-sol":u(1000,900,100),"gpt-6.2-astra":u(1000,900,100)})
        config=dict(enabled=True,plan="pro_100",pro100_reference=reference)
        result=dict(task_usage=u(1000,900,100),task_usage_by_model={"gpt-6.2-sol":u(1000,900,100)})
        self.assertEqual(forum_prior(result,"gpt-6.2-sol",config)["quota_estimate_percent"],20)
        self.assertEqual(forum_prior(dict(result,quota_estimate_percent=.25),"gpt-6.2-sol",config)["quota_estimate_percent"],.25)
        stale=dict(result,quota_estimate_percent=2.6,quota_estimate_method=METHOD,quota_estimate_account_delta=3)
        corrected=forum_prior(stale,"gpt-6.2-sol",config)
        self.assertEqual(corrected["quota_estimate_percent"],20)
        self.assertNotIn("quota_estimate_account_delta",corrected)
        self.assertIsNone(forum_prior(dict(result,task_usage_by_model={"unknown":u(1000,900,100)}),"gpt-6.2-sol",config).get("quota_estimate_percent"))
        self.assertIsNone(forum_prior(dict(result,task_usage=u(2000)),"gpt-6.2-sol",config).get("quota_estimate_percent"))

    def test_sol_62_cost_indicators_include_supported_subagent_mix(self):
        result=dict(task_usage=u(1000,900,100),task_usage_by_model={
            "gpt-6.1-sol":u(400,350,40),"gpt-6.2-sol":u(600,550,60)})
        quota_indicators(result)
        self.assertEqual(result["task_cost_indicators"]["relative_weighted_units"],645)
        result["task_usage_by_model"]["unknown"]=u(1)
        quota_indicators(result)
        self.assertIsNone(result["task_cost_indicators"]["relative_weighted_units"])

    def test_model_change_assigns_actual_generation_deltas_once(self):
        r=Rollout("unused")
        for e in [start(100,"a"),context(100,"gpt-6.1-sol"),token(101,u(100,90,10)),
                  context(102,"other"),token(103,u(150,120,30),u(50,30,20)),
                  token(104,u(150,120,30),u(50,30,20))]:r.consume(e)
        self.assertEqual(r.turn_usage,u(150,120,30))
        self.assertEqual(r.turn_usage_by_model,{"gpt-6.1-sol":u(100,90,10),"other":u(50,30,20)})

    def test_old_resumed_agent_only_counts_new_interval_and_preserves_models(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder);child=home/"child.jsonl"
            child.write_text("\n".join(json.dumps(e) for e in [context(80,"gpt-6.1-sol","max"),token(90,u(100,90,10)),context(101,"gpt-6.1-sol","xhigh"),token(110,u(150,130,15))])+"\n")
            c=sqlite3.connect(str(home/"state_5.sqlite"));c.execute("CREATE TABLE threads(id,rollout_path,model,created_at,updated_at)");c.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id,status)")
            c.execute("INSERT INTO threads VALUES('child',?,'gpt-6.1-sol',80,110)",(str(child),));c.execute("INSERT INTO thread_spawn_edges VALUES('root','child','open')");c.commit();c.close()
            est=QuotaEstimator(home);est.personal_enabled=lambda:False;est.prior=lambda r,m:r
            response=dict(thread_id="root",turn_id="new",started_at=100,completed_at=None,model="gpt-6.1-sol",turn_usage=u(40,30,5),turn_usage_by_model={"gpt-6.1-sol":u(40,30,5)},turn_usage_by_effort_model={"gpt-6.1-sol|ultra":u(40,30,5)})
            result=est.enrich(response)
            self.assertEqual(result["subagent_count"],1)
            self.assertEqual(result["task_usage"],u(90,70,10))
            self.assertEqual(result["task_usage_by_model"],{"gpt-6.1-sol":u(90,70,10)})
            hot=est.enrich(dict(response,turn_usage=u(50,40,5),turn_usage_by_model={"gpt-6.1-sol":u(50,40,5)},turn_usage_by_effort_model={"gpt-6.1-sol|ultra":u(50,40,5)}))
            self.assertEqual(hot["task_usage_by_model"],{"gpt-6.1-sol":u(100,80,10)})
            self.assertEqual(hot["task_usage"],u(100,80,10))
            self.assertEqual(hot["task_usage_by_effort_model"],{"gpt-6.1-sol|xhigh":u(50,40,5),"gpt-6.1-sol|ultra":u(50,40,5)})

    def test_unknown_child_model_refuses_sol_percentage(self):
        config=dict(enabled=True,plan="pro_200",model="gpt-6.1-sol",raw_weekly_tokens=10000,source_url="https://example.com/source")
        r=dict(task_usage=u(1000),task_usage_by_model={"gpt-6.1-sol":u(900),"other":u(100)},quota_estimate_percent=None)
        result=forum_prior(r,"gpt-6.1-sol",config)
        self.assertIsNone(result["quota_estimate_percent"])
        self.assertEqual(result["quota_estimate_error"],"mixed_or_unknown_task_models")

    def test_missing_same_window_categories_never_invents_cache_adjustment(self):
        config=dict(enabled=True,plan="pro_200",model="gpt-6.1-sol",raw_weekly_tokens=10000,source_url="https://example.com/source",source_cached_input_fraction=None,separate_rolling_cached_input_fraction=.982,source_usage=None)
        r=dict(task_usage=u(1000,900,100),task_usage_by_model={"gpt-6.1-sol":u(1000,900,100)},quota_estimate_percent=None)
        result=forum_prior(r,"gpt-6.1-sol",config)
        self.assertEqual(result["quota_estimate_percent"],11)
        self.assertIn("breakdown_unavailable",result["quota_estimate_basis"])

    def test_weighted_prior_requires_complete_same_model_source_breakdown(self):
        config=dict(enabled=True,plan="pro_200",model="gpt-6.1-sol",raw_weekly_tokens=10000,source_url="https://example.com/source",source_usage=u(1000,900,100),source_usage_model="gpt-6.1-sol",source_weekly_used_percent=25)
        r=dict(task_usage=u(1000,1000),task_usage_by_model={"gpt-6.1-sol":u(1000,1000)},quota_estimate_percent=None)
        result=forum_prior(r,"gpt-6.1-sol",config)
        self.assertEqual(result["quota_estimate_method"],"forum_weighted_usage_prior_low_confidence")
        self.assertAlmostEqual(result["quota_estimate_percent"],50/645*25,places=4)

    def test_sol_62_transfers_standard_rate_reference_with_known_model_usage(self):
        config = dict(enabled=True, plan="pro_200", model="gpt-6.1-sol", raw_weekly_tokens=10000,
                      source_url="https://example.com/observation",
                      standard_rate_equivalent_model="gpt-6.2-sol",
                      standard_rate_source_url="https://example.com/rates")
        for models in ({"gpt-6.2-sol": u(1000)}, {"gpt-6.1-sol": u(400), "gpt-6.2-sol": u(600)}):
            with self.subTest(models=models):
                result = forum_prior(dict(task_usage=u(1000), task_usage_by_model=models), "gpt-6.2-sol", config)
                self.assertEqual(result["quota_estimate_percent"], 10)
                self.assertEqual(result["quota_estimate_confidence"], "low")
                self.assertIn(config["standard_rate_source_url"], result["quota_estimate_sources"])
        for models in (None, {"gpt-6.2-sol": u(900), "unknown": u(100)}, {"gpt-6.2-astra": u(1000)}):
            with self.subTest(models=models):
                result = forum_prior(dict(task_usage=u(1000), task_usage_by_model=models), "gpt-6.2-sol", config)
                self.assertIsNone(result.get("quota_estimate_percent"))
                self.assertEqual(result["quota_estimate_error"], "mixed_or_unknown_task_models")


if __name__=="__main__":unittest.main()
