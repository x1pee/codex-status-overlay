import json
from pathlib import Path
import tempfile
import unittest
import test_history_telemetry as fixtures
from telemetry import Reader
from hud_billing import Meter, Billing, weekly, snapshot
from quota_estimator import PRO100_PRIOR

T = "11111111-1111-7111-b111-111111111111"
A = "22222222-2222-7222-a222-222222222222"
B = "33333333-3333-7333-b333-333333333333"
C = "44444444-4444-7444-b444-444444444444"


def rate(n, plan="prolite", reset=1500, slot="primary", mins=10080):
    return {"limit_id": "codex", "plan_type": plan,
            slot: {"used_percent": n, "window_minutes": mins, "resets_at": reset}}


def meter(a, b, plan="prolite", slot="primary"):
    m = Meter()
    m.observe(rate(a, plan, slot=slot), 100)
    m.observe(rate(b, plan, slot=slot), 200)
    return m.value()


def record(turn=A, **kw):
    d = dict(version=1, provider="token88", thread_id=T, turn_id=turn,
             model="claude-sonnet-5-6", effort="high", total_tokens=182300,
             currency="CNY", complete=True, cost_source="billed", cost_credit="0.000028",
             paid_credit="0", free_credit="0.000028", paid_cny="0", cost_cny="0.000028")
    d.update(kw)
    return d


def write(home, d):
    p = home / "hud-usage" / d["thread_id"] / (d["turn_id"]+".json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


class BillingTests(unittest.TestCase):
    def test_fractional_plans_and_shared_budget(self):
        for plan, price in (("plus",20), ("prolite",100), ("pro",200), ("promax",500)):
            d = weekly([meter(1.25, 1.75, plan)])
            self.assertEqual(d["delta_pp"], "0.5")
            self.assertEqual(d["budget_pp"],600)
            self.assertNotIn("period_days",d)
            self.assertAlmostEqual(float(d["equivalent_usd"]), price*.5/600)
        self.assertNotIn("equivalent_usd", weekly([meter(1,2,"unknown")]))
        self.assertNotIn("equivalent_usd", weekly([meter(1,1)]))

    def test_secondary_only_and_no_window_mix(self):
        m = Meter()
        for t in (1, 2):
            r=rate(t*4, "plus", mins=300)
            r.update(secondary=rate(t,"plus")["primary"])
            m.observe(r, t)
        self.assertEqual(weekly([m.value()])["delta_pp"], "1")
        m=Meter()
        m.observe(rate(3, mins=300),1)
        self.assertFalse(weekly([m.value()]))

    def test_free_and_go_never_include_cost_or_borrow_paid_limits(self):
        for plan in ("free","go"):
            for minutes in (300,1440,10080):
                m=Meter()
                for t in (100,200):
                    m.observe(rate(t/10,plan,mins=minutes),t)
                self.assertEqual(m.value()["plan"],plan)
                b=weekly([m.value()])
                self.assertEqual(b["window_minutes"],minutes)
                self.assertEqual(b["delta_pp"],"10")
                self.assertNotIn("budget_pp",b)
                self.assertNotIn("equivalent_usd",b)
            self.assertIsNone(weekly([meter(1,2,plan),meter(1,2,"plus")]))

    def test_free_uses_weekly_if_present_and_never_joins_windows(self):
        m=Meter()
        for t in (100,200):
            r=rate(t/10,"free",mins=300)
            r.update(secondary=rate(t/100,"free")["primary"])
            m.observe(r,t)
        self.assertEqual(weekly([m.value()])["delta_pp"],"1")
        m.observe(rate(30,"free",mins=300),250)
        self.assertIsNone(weekly([m.value()]))

    def test_reset_regression_plan_change_and_invalid(self):
        for bad in [rate(2,reset=1700), rate(0), rate(2,"plus"), rate(True), rate(float("nan")),
                    rate(111),rate(3,reset=10),dict(rate(2),limit_id="review")]:
            m=Meter()
            m.observe(rate(1),100)
            m.observe(bad,200)
            m.observe(rate(4),300)
            self.assertFalse((weekly([m.value()]) or {}).get("equivalent_usd"))
        self.assertFalse(weekly([meter(1,2),None]))

    def test_reset_rounding_not_a_new_week(self):
        for drift in (-1,1,2):
            m=Meter()
            m.observe(rate(61),100)
            m.observe(rate(63,reset=1500+drift),200)
            m.observe(rate(64),300)
            if abs(drift)==1:
                self.assertEqual(weekly([m.value()])["delta_pp"],"3")
            else:
                self.assertIsNone(weekly([m.value()]))
        m=Meter()
        m.observe(rate(61),100)
        m.observe(rate(0,reset=1501),200)
        self.assertIsNone(weekly([m.value()]))

    def test_attempt_gap_not_charged(self):
        m=Meter()
        m.observe(rate(17.25), 400)
        m.observe(rate(18), 500)
        self.assertEqual(weekly([meter(1,2),m.value()])["delta_pp"],"1.75")

    def test_strict_snapshot_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            path=write(root,record())
            self.assertEqual(snapshot(root,T,A)["total_tokens"],182300)
            for key, bad in [("thread_id",C),("turn_id",B),("total_tokens",True),("provider","openai"),
                             ("version",2),("complete","true"),("currency","USD")]:
                path.write_text(json.dumps(record(**{key:bad})))
                self.assertIsNone(snapshot(root,T,A))
            path.write_text("{")
            self.assertIsNone(snapshot(root,T,A))
            self.assertIsNone(snapshot(root,T,"../"+A))

    def test_billed_tariff_invalid_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            b=Billing(Reader(root))
            write(root,record())
            v=b.token88([snapshot(root,T,A)])
            self.assertEqual(v["paid_cny"],"0")
            self.assertEqual(v["free_credit"],"0.000028")
            write(root,record(B,cost_source="tariff",paid_credit=None,free_credit=None,paid_cny=None))
            v=b.token88([snapshot(root,T,A),snapshot(root,T,B)])
            self.assertEqual(v["total_tokens"],364600)
            self.assertEqual(v["cost_cny"],"0.000056")
            self.assertNotIn("paid_cny",v)
            self.assertEqual(v["cost_source"],"tariff")
            for kw in [dict(cost_cny="nan"),dict(cost_cny="-1"),dict(cost_cny="1e9999"),
                       dict(cost_source=None),dict(free_credit="1"),dict(complete=False),dict(paid_credit="0.001")]:
                write(root,record(**kw))
                self.assertNotIn("cost_cny",b.token88([snapshot(root,T,A)]))


class RouteTests(unittest.TestCase):
    db=fixtures.HistoricalTelemetryTests.db
    setUp=fixtures.HistoricalTelemetryTests.setUp
    tearDown=fixtures.HistoricalTelemetryTests.tearDown
    thread=fixtures.HistoricalTelemetryTests.thread

    def prepare(self, provider="token88", thread=T, turn=A, extra=None):
        path,_=self.thread(thread,[(turn,90,300,14,14,"completed","answer",extra)])
        with self.db("state_5.sqlite") as db:
            if "model_provider" not in [r[1] for r in db.execute("pragma table_info(threads)")]:
                db.execute("alter table threads add column model_provider")
            db.execute("update threads set model_provider=? where id=?",(provider,thread))
        lines=[json.loads(line) for line in path.read_text().splitlines()]
        if provider=="token88":
            lines[1]["payload"].update(model="claude-sonnet-5-6",effort="low")
            for v in lines[2]["payload"]["info"].values():
                v.update(input_tokens=4,cached_input_tokens=182286,cache_write_input_tokens=5,output_tokens=10)
        else:
            lines[2]["payload"]["rate_limits"]=rate(1)
        path.write_text("".join(json.dumps(line)+"\n" for line in lines),encoding="utf-8")

    def test_per_task_ledger_with_large_item_and_shared_counter(self):
        # A mid-turn generation can be missing in thread-wide token_count.
        from test_history_telemetry import event, usage
        def native(n, total, key, turn=A, thread=T, root=A):
            return dict(type="token_usage_record", timestamp=120,
                        payload=dict(thread_id=thread, turn_id=turn, response_id=key, root_turn_id=root,
                                     model="gpt-6.1-sol", usage=usage(n), turn_token_usage=usage(total)))
        carried=event(131,"token_count",info=dict(total_token_usage=usage(14),last_token_usage=usage(14)),
                      rate_limits=rate(1))
        giant=event(140,"item_completed",item={"result":"x"*(3*1024*1024)})
        self.prepare("openai",extra=[native(14,14,"r1"),native(6,20,"r2"),native(6,20,"r2"),
            native(999,999,"another",B),carried,giant,carried])
        self.prepare("openai",C,B,extra=[event(200,"token_count",rate_limits=rate(2))])
        reader=Reader(self.folder)
        for t,expected in [(T,20),(C,14),(T,20)]:
            now=reader.query(dict(thread_id=t))
            self.assertEqual(now["task_usage"]["total_tokens"],expected)
            self.assertAlmostEqual(float(now["billing"]["equivalent_usd"]),float(now["billing"]["task_percent"])/6)
        fixtures.HistoricalTelemetryTests.projection(self,T)
        q=dict(thread_id=T,history=True,history_matches=[dict(match_prefix="answer",match_suffix="answer")])
        for _ in range(3):
            old=reader.query(q)["history_rows"][0]
        self.assertEqual(old["task_usage"]["total_tokens"],20)
        self.assertEqual(old["billing"]["task_percent"],now["billing"]["task_percent"])
        self.assertNotIn("unknown",old["task_usage_by_model"])

    def test_token88_two_chats_and_worker_charged_once(self):
        self.prepare()
        self.prepare("token88",C,B)
        other="55555555-5555-7555-b555-555555555555"
        other_turn="66666666-6666-7666-b666-666666666666"
        self.prepare("token88",other,other_turn)
        with self.db("thread_history_1.sqlite") as db:
            db.execute("alter table thread_turns add column root_turn_id")
            db.execute("update thread_turns set root_turn_id=? where thread_id=?",(A,C))
        with self.db("state_5.sqlite") as db:
            db.execute("insert into thread_spawn_edges values(?,?,?)",(T,C,"closed"))
        for t,u,price in [(T,A,"0.003"),(C,B,"0.005"),(other,other_turn,"0.020")]:
            write(self.folder,record(u,thread_id=t,paid_credit=price,paid_cny=price,cost_credit=price,cost_cny=price,free_credit="0"))
        reader=Reader(self.folder)
        for t,p,n in [(T,.008,364600),(other,.020,182300),(T,.008,364600)]:
            x=reader.query(dict(thread_id=t,history=True))
            for y in [x,x["history_rows"][0]]:
                self.assertEqual(y["billing"]["total_tokens"],n)
                self.assertAlmostEqual(float(y["billing"]["usd"]),p*12.3735/83.3603)
                self.assertNotIn("task_percent",y["billing"])

    def test_no_cross_thread_replay_or_skipped_generations(self):
        from quota_estimator import TurnRecords
        proof=TurnRecords(Path("rollout-"+T+".jsonl"))
        u=fixtures.usage
        fields=dict(response_id="test",turn_id=A,thread_id=T,usage=u(10),turn_token_usage=u(10),model="gpt-6.3-astra")
        self.assertIsNone(proof.add(dict(fields,thread_id=C),A,"high"))
        self.assertIsNone(proof.add(dict(fields,turn_id=B),A,"high"))
        proof.add(fields,A,"high")
        proof.add(fields,A,"high")
        self.assertEqual(proof.total,u(10))
        self.assertFalse(proof.covers(u(10)))
        self.assertTrue(proof.covers(u(9)))
        proof.add(dict(fields,response_id="r2",turn_token_usage=u(100)),A,"high")
        self.assertFalse(proof.covers(u(9)))

    def test_native_worker_only_selected_root(self):
        from quota_estimator import Samples
        from test_history_telemetry import event,usage
        p=self.folder/"worker.jsonl"
        events=[event(11,"task_started",turn_id=B),
                dict(type="turn_context",timestamp=11,payload=dict(turn_id=B,root_turn_id=A,model="gpt-6.1-sol"))]
        for n,total in [(7,7),(9,16)]:
            events.extend([dict(type="token_usage_record",timestamp=12,payload=dict(turn_id=B,root_turn_id=A,thread_id=T,
                response_id=str(total),usage=usage(n),turn_token_usage=usage(total),model="gpt-6.1-sol")),
                event(13,"token_count",info=dict(total_token_usage=usage(7),last_token_usage=usage(7)))])
        p.write_text("".join(json.dumps(x)+"\n" for x in events))
        worker=Samples(p,10)
        worker.poll()
        for roots,expected in [({A},16),({C},0),({A},16)]:
            value,models,error=worker.interval_details(10,20,11,{},roots)
            self.assertIsNone(error)
            self.assertEqual(value,usage(expected))

    def test_zero_generation_failed_retry_with_confirmed_baseline(self):
        from test_history_telemetry import event,usage
        p,_=self.thread(T,[("old",10,20,20,20,"completed","old",None),
                             ("fail",25,30,20,0,"failed",None,None),
                             (A,31,60,35,15,"completed","next",None)])
        with self.db("state_5.sqlite") as db:
            db.execute("alter table threads add column model_provider")
            db.execute("update threads set model_provider='openai'")
        lines=[json.loads(line) for line in p.read_text().splitlines()]
        for last in (15,14):
            out=b""
            with self.db("thread_history_1.sqlite") as db:
                for e in lines:
                    item=e["payload"]
                    if item.get("type")=="task_started":
                        turn=item["turn_id"]
                        db.execute("update thread_turns set rollout_byte_offset=? where turn_id=?",(len(out),turn))
                    if item.get("type")=="token_count":
                        if turn=="fail":continue
                        if turn==A:
                            out+=(json.dumps(event(32,"token_count",rate_limits=rate(65,None,reset=1512)))+"\n").encode()
                            item["info"]["last_token_usage"]=usage(last)
                            item["rate_limits"]=rate(66)
                    out+=(json.dumps(e)+"\n").encode()
            p.write_bytes(out)
            x=Reader(self.folder).query(dict(thread_id=T,history=True))
            for v in [x,x["history_rows"][0]]:
                self.assertEqual(v["task_attempt_count"],2)
                self.assertEqual(v["task_elapsed_ms"],34000)
                if last==15:
                    self.assertTrue(v["task_usage_complete"])
                    self.assertEqual(v["task_usage"]["total_tokens"],15)
                    self.assertIn("task_percent",v["billing"])
                else:
                    self.assertFalse(v["task_usage_complete"])
                    self.assertNotIn("equivalent_usd",v.get("billing") or {})

    def test_live_and_historical_cache_and_late_receipt(self):
        self.prepare()
        r=Reader(self.folder)
        def pair():
            x=r.query(dict(thread_id=T,history=True))
            self.assertIsNone(x["error"])
            return x,x["history_rows"][0]
        for x in pair():
            self.assertEqual(x["billing"]["total_tokens"],182305)
            self.assertNotIn("cost_cny",x["billing"])
            self.assertIsNone(x["quota_estimate_percent"])
        write(self.folder,record())
        for x in pair():
            self.assertEqual(x["billing"]["total_tokens"],182300)
            self.assertEqual(x["billing"]["rub"],"0")
            self.assertEqual(x["billing"]["effort"],"high")

    def test_only_confirmed_worker_included_once(self):
        self.prepare()
        self.prepare(thread=C,turn=B)
        write(self.folder,record())
        write(self.folder,record(B,thread_id=C))
        with self.db("thread_history_1.sqlite") as db:
            db.execute("alter table thread_turns add column root_turn_id")
            db.execute("update thread_turns set root_turn_id=?",(A,))
        with self.db("state_5.sqlite") as db:
            db.execute("insert into thread_spawn_edges values(?,?,?)",(T,C,"closed"))
        for expected in [True,False]:
            x=Reader(self.folder).query(dict(thread_id=T,history=True))
            for row in (x,x["history_rows"][0]):
                v=row["billing"]
                if expected:
                    self.assertEqual(v["total_tokens"],364600)
                    self.assertEqual(v["coverage"],"full")
                    self.assertEqual(v["rub"],"0")
                else:
                    self.assertNotEqual(v.get("total_tokens"),364600)
            with self.db("thread_history_1.sqlite") as db:
                db.execute("update thread_turns set root_turn_id=? where thread_id=?",(B,C))

    def test_pro100_startup_reset_shift_uses_only_task_usage(self):
        # 0 -> 0 at a corrected expiry, then 2% for the whole account.
        self.prepare("openai",extra=[
            fixtures.event(102,"token_count",rate_limits=rate(0,reset=1511)),
            fixtures.event(200,"token_count",rate_limits=rate(2,reset=1511))])
        path=self.folder/(T+".jsonl")
        lines=[json.loads(line) for line in path.read_text().splitlines()]
        lines[1]["payload"].update(model="gpt-6.3-astra",effort="medium")
        lines[2]["payload"].update(rate_limits=rate(0))
        path.write_text("".join(json.dumps(line)+"\n" for line in lines),encoding="utf-8")
        fixtures.HistoricalTelemetryTests.projection(self,T)
        reader=Reader(self.folder)
        request=dict(thread_id=T,history=True,history_matches=fixtures.HistoricalTelemetryTests.wanted("answer"))
        row=reader.query(request)
        reader.historical._flush_persistent(force=True)
        warm=Reader(self.folder).query(request)
        for result in (row,row["history_rows"][0],warm["history_rows"][0]):
            bill=result.get("billing") or {}
            # 14 uncached Astra input tokens weigh 56 Sol units per 10M.
            self.assertEqual(bill.get("task_percent"),"0.00056")
            self.assertTrue(bill["estimated"])
            self.assertAlmostEqual(float(bill["equivalent_usd"]),.00056/6)
            self.assertNotIn("used_percent",bill)
            self.assertNotEqual(bill.get("delta_pp"),"2")

    def test_shifted_expiry_rejects_bad_meter_or_unproved_usage(self):
        b=Billing(Reader(self.folder))
        for extra,complete in [(rate(2,"plus"),True),(rate(4,mins=300),True),
                (rate(101),True),(rate(0,reset=1511),True),(rate(3,reset=1511),False)]:
            m=Meter()
            m.observe(rate(0),100)
            m.observe(rate(1,reset=1511),101)
            m.observe(extra,102)
            v=dict(_meters=[m.value()],task_usage_complete=complete,thread_id=T,turn_id=A,
                   task_usage=dict(total_tokens=20000),quota_estimate_percent=.18,quota_estimate_method=PRO100_PRIOR)
            self.assertNotIn("task_percent",b.decorate(v,"openai").get("billing",{}))

    def test_retries_on_new_week_estimate_tokens_not_account_deltas(self):
        first=Meter()
        first.observe(rate(86),100)
        first.observe(rate(100),200)
        first.observe(dict(limit_id="premium",plan_type="prolite",primary=None,secondary=None),210)
        retry=Meter()
        retry.observe(rate(1,reset=605060),300)
        retry.observe(rate(2,reset=605060),350)
        usage=dict(_meters=[first.value(),retry.value()],task_usage_complete=True,thread_id=T,turn_id=B,
                   task_attempt_ids=[A,B],task_chain_usage_complete=True,subagent_count=6,
                   task_usage=dict(total_tokens=20000),quota_estimate_percent=.18,quota_estimate_method=PRO100_PRIOR)
        b=Billing(Reader(self.folder))
        self.assertIsNone(weekly(usage["_meters"]))
        result=b.decorate(usage,"openai").get("billing",{})
        self.assertEqual(result.get("task_percent"),"0.18")
        self.assertTrue(result["estimated"])
        self.assertEqual(result["equivalent_usd"],"0.03")
        self.assertNotIn("delta_pp",result)
        for bad in (None,dict(retry.value(),plan="plus"),dict(retry.value(),start=150)):
            self.assertNotIn("task_percent",b.decorate(dict(usage,_meters=[first.value(),bad]),"openai").get("billing",{}))

    def test_large_new_chat_requests_fast_polls_only_during_replay(self):
        giant=fixtures.event(140,"item_completed",item={"result":"x"*(9*1024*1024)})
        self.prepare("openai",extra=[giant,fixtures.event(180,"token_count",
            info=dict(total_token_usage=fixtures.usage(14),last_token_usage=fixtures.usage(14)),rate_limits=rate(1))])
        reader=Reader(self.folder)
        first=reader.query(dict(thread_id=T))
        self.assertTrue(first.get("usage_replay_pending"))
        for _ in range(2):
            current=reader.query(dict(thread_id=T))
            self.assertFalse(current.get("usage_replay_pending"))
            self.assertEqual(current["billing"]["task_percent"],"0.00014")

    def test_long_completed_turn_keeps_its_meter_on_first_projected_match(self):
        giant=fixtures.event(140,"item_completed",item={"result":"x"*(3*1024*1024)})
        last=fixtures.event(180,"token_count",info=dict(total_token_usage=fixtures.usage(14),
                            last_token_usage=fixtures.usage(14)),rate_limits=rate(1))
        self.prepare("openai",extra=[giant,last])
        fixtures.HistoricalTelemetryTests.projection(self,T)
        request=dict(thread_id=T,history=True,history_matches=fixtures.HistoricalTelemetryTests.wanted("answer"))
        reader=Reader(self.folder)
        x=reader.query(request)
        self.assertEqual(x["billing"]["task_percent"],"0.00014")
        self.assertEqual(x["history_rows"][0].get("billing"),x["billing"])
        reader.historical._flush_persistent(force=True)
        self.assertEqual(Reader(self.folder).query(request)["history_rows"][0]["billing"],x["billing"])

    def test_old_first_turn_recovers_meter_outside_tail(self):
        giant=fixtures.event(140,"item_completed",item={"result":"x"*(3*1024*1024)})
        self.prepare("openai",extra=[giant])
        path=self.folder/(T+".jsonl")
        with self.db("thread_history_1.sqlite") as db:
            db.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?)",(T,B,"completed",400,500,100000,path.stat().st_size,1))
        with path.open("ab") as f:
            for item in fixtures.turn(B,400,500,100,86,text="second"):
                f.write((json.dumps(item)+"\n").encode())
        fixtures.HistoricalTelemetryTests.projection(self,T)
        reader=Reader(self.folder)
        q=dict(thread_id=T,history=True,history_visible_only=True,history_matches=fixtures.HistoricalTelemetryTests.wanted("answer"))
        for _ in range(3):
            old=reader.query(q)
            if not old["history_pending"]:break
        self.assertEqual(old["history_rows"][0]["turn_id"],A)
        self.assertEqual(old["history_rows"][0].get("billing",{}).get("task_percent"),"0.00014")
        self.assertEqual(old["history_rows"][0]["task_usage"]["total_tokens"],14)

    def test_weekly_observed_and_concurrent(self):
        self.prepare("openai",extra=[fixtures.event(200,"token_count",rate_limits=rate(1.5))])
        for overlap in (False,True):
            x=Reader(self.folder).query(dict(thread_id=T,history=True))
            for row in (x,x["history_rows"][0]):
                self.assertEqual(row["billing"]["delta_pp"],"0.5")
                self.assertEqual(row["billing"]["budget_pp"],600)
                if overlap:
                    self.assertNotEqual(row["billing"].get("task_percent"),"0.5")
                else:
                    self.assertEqual(row["billing"]["task_percent"],"0.5")
                    self.assertAlmostEqual(float(row["billing"]["equivalent_usd"]), 100 * .5 / 600)
            if not overlap:
                self.prepare("openai",C,B)

    def test_pro100_week_budget(self):
        for points, cost in ((1,1/6),(6,1),(100,100/6)):
            self.assertAlmostEqual(float(weekly([meter(0,points)])["equivalent_usd"]),cost)

    def test_plan_specific_estimates_on_live_and_previous_answers(self):
        for plan,price in (("plus",20),("prolite",100),("pro",200),("promax",500),
                           ("free",None),("go",None)):
            self.prepare("openai")
            path=self.folder/(T+".jsonl")
            records=[json.loads(line) for line in path.read_text().splitlines()]
            records[2]["payload"]["rate_limits"]=rate(14,plan)
            records[1]["payload"].update(model="gpt-6.3-astra",effort="persistent")
            path.write_text("".join(json.dumps(e)+"\n" for e in records),encoding="utf-8")
            r=Reader(self.folder)
            data=r.query(dict(thread_id=T,history=True))
            for row in (data,data["history_rows"][0]):
                b=row["billing"]
                self.assertEqual(b["plan"],plan)
                self.assertNotIn("used_percent",b)
                if price is None:
                    self.assertNotIn("equivalent_usd",b)
                    self.assertNotIn("task_percent",b)
                else:
                    self.assertEqual(b["budget_pp"],600)
                    self.assertTrue(b["estimated"])
                    self.assertGreater(float(b["task_percent"]),0)
                    self.assertAlmostEqual(float(b["equivalent_usd"]),price*float(b["task_percent"])/600)
            with self.db("thread_history_1.sqlite") as db:
                db.execute("delete from thread_turns where thread_id=?",(T,))
            with self.db("state_5.sqlite") as db:
                db.execute("delete from threads where id=?",(T,))

    def test_paid_plans_do_not_bill_integer_steps_for_unknown_models(self):
        from unittest.mock import patch
        billing=Billing(Reader(self.folder))
        with patch.object(billing,"_links",return_value=[]):
            for plan in ("plus","prolite","pro","promax"):
                row=dict(_meters=[meter(30,31,plan)],task_usage_complete=True,thread_id=T,
                         turn_id=A,task_usage=dict(total_tokens=5))
                bill=billing.decorate(row,"openai")["billing"]
                self.assertNotIn("equivalent_usd",bill)
                self.assertNotIn("task_percent",bill)


    def test_multiple_plans_use_own_model_mix_not_just_price(self):
        from quota_estimator import forum_prior
        from unittest.mock import patch
        config=json.loads(Path(__file__).with_name("quota-calibration.json").read_text(encoding="utf-8-sig"))
        raw=fixtures.usage
        result=forum_prior(dict(task_usage=raw(2000000),task_usage_complete=True,thread_id=T,turn_id=A,
                     task_usage_by_model={"gpt-6.3-astra":raw(1000000),"gpt-6.2-sol":raw(1000000)}),None,config)
        billing=Billing(Reader(self.folder))
        with patch.object(billing,"_links",return_value=None):
            for plan,price,astra,sol in (("plus",20,5.43,11.61),("prolite",100,30.14,117.64),
                                         ("pro",200,60.27,235.29),("promax",500,141.22,564.87)):
                b=billing.decorate(dict(result,_meters=[meter(10,45,plan)]),"openai")["billing"]
                expected=1000000/1414017.923*30.14/astra+1000000/3549575.2758*117.64/sol
                self.assertAlmostEqual(float(b["task_percent"]),expected,places=5)
                self.assertAlmostEqual(float(b["equivalent_usd"]),price*expected/600,places=5)
                self.assertTrue(b["estimated"])

    def test_screenshot_task_only(self):
        from unittest.mock import patch
        billing=Billing(Reader(self.folder))
        for start,end,other,prior,expected in [(66,66,False,.27119492,.27119492),
                (65,66,True,.18419116,.18419116),(65,66,False,.18419116,.18419116),
                (65,65,False,.00517386,.00517386)]:
            v=dict(_meters=[meter(start,end)],task_usage_complete=True,thread_id=T,turn_id=A,
                   task_usage=dict(total_tokens=10317052), quota_estimate_percent=prior,
                   quota_estimate_method=PRO100_PRIOR)
            with patch.object(billing,"_links",return_value=None if other else []):
                b=billing.decorate(v,"openai")["billing"]
            self.assertAlmostEqual(float(b["task_percent"]),expected)
            self.assertAlmostEqual(float(b["equivalent_usd"]),expected/6)
            self.assertNotIn("used_percent",b)
            self.assertNotIn("equivalent_rub",b)
            self.assertTrue(b["estimated"])

    def test_meter_limits_the_estimate_only_with_full_coverage(self):
        billing=Billing(Reader(self.folder))
        for start,finish,expected in [(100,200,11),(0,600,40)]:
            v=dict(_meters=[meter(30,40)],task_usage_complete=True,thread_id=T,turn_id=A,
                   started_at=start,completed_at=finish,task_usage=dict(total_tokens=500000000),
                   quota_estimate_percent=40,quota_estimate_method=PRO100_PRIOR)
            b=billing.decorate(v,"openai")["billing"]
            self.assertTrue(b["estimated"])
            self.assertEqual(float(b["task_percent"]),expected)
            self.assertAlmostEqual(float(b["equivalent_usd"]),expected/6)

    def test_never_substitute_account_for_missing_task(self):
        from unittest.mock import patch
        billing=Billing(Reader(self.folder))
        for start,end in ((66,66),(65,66)):
            v=dict(_meters=[meter(start,end)],task_usage_complete=False,thread_id=T,turn_id=A,
                   task_usage=None,quota_estimate_percent=.18,quota_estimate_method=PRO100_PRIOR)
            b=billing.decorate(v,"openai")["billing"]
            self.assertNotIn("used_percent",b)
            self.assertNotIn("equivalent_usd",b)
            self.assertNotIn("task_percent",b)

    def test_history_refetches_price_without_mutating_usage(self):
        self.prepare()
        fixtures.HistoricalTelemetryTests.projection(self,T)
        write(self.folder,record(cost_source="tariff",paid_cny=None,paid_credit=None,free_credit=None))
        reader=Reader(self.folder)
        old=reader.query(dict(thread_id=T,history=True))
        self.assertEqual(old["history_rows"][0]["billing"]["cost_source"],"tariff")
        reader.historical._flush_persistent(force=True)
        cache=reader.historical.cache_path.read_bytes()
        self.assertNotIn(b"cost_cny",cache)
        self.assertNotIn(b"paid_credit",cache)
        write(self.folder,record())
        for r in [reader,Reader(self.folder)]:
            v=r.query(dict(thread_id=T,history=True))
            self.assertEqual(v["history_rows"][0]["billing"]["cost_source"],"billed")
            self.assertEqual(v["history_rows"][0]["task_usage"]["total_tokens"],14)

    def test_failed_attempts_and_missing_price(self):
        self.prepare()
        reader=Reader(self.folder)
        v=reader.query(dict(thread_id=T))
        v.update(task_attempt_ids=[A,B],turn_id=B,_meters=[dict(raw=14,tokens=182305,model="claude-sonnet-5-6",effort="low"),{}])
        write(self.folder,record())
        incomplete=reader.billing.decorate(v,"token88")["billing"]
        self.assertEqual(incomplete["total_tokens"],182305)
        self.assertTrue(incomplete["lower_bound"])
        self.assertNotIn("rub",incomplete)
        write(self.folder,record(B))
        final=reader.billing.decorate(v,"token88")["billing"]
        self.assertEqual(final["total_tokens"],364600)
        self.assertEqual(final["coverage"],"full")

    def test_stale_price_cannot_cover_new_requests(self):
        self.prepare()
        reader=Reader(self.folder)
        v=reader.query(dict(thread_id=T))
        v["_meters"]=[dict(raw=14,tokens=182305,model="claude-sonnet-5-6",effort="low",requests=2)]
        write(self.folder,record(observed_requests=1,priced_requests=1))
        res=reader.billing.decorate(v,"token88")["billing"]
        self.assertNotIn("rub",res)
        self.assertEqual(res["total_tokens"],182305)

    def test_paid_not_gross_fx_and_no_foreign_cash_in_history(self):
        self.prepare()
        write(self.folder,record(cost_cny="2.5",cost_credit="2.5",paid_credit="1",paid_cny="1",free_credit="1.5"))
        reader=Reader(self.folder)
        for expected,fx in [("12.3735",None),("13.75",dict(as_of="2026-12-16",rub_per_cny="13.75",rub_per_usd="80"))]:
            if fx:
                (self.folder/"hud-exchange.json").write_text(json.dumps(fx))
            res=reader.query(dict(thread_id=T,history=True))
            for row in [res,res["history_rows"][0]]:
                b=row["billing"]
                self.assertEqual(b["rub"],expected)
                self.assertAlmostEqual(float(b["usd"]),float(expected)/(80 if fx else 83.3603))
                self.assertEqual(b["coverage"],"partial")
                self.assertNotIn("paid_cny",b)
                self.assertNotIn("cost_cny",b)

    def test_exclusively_free_and_estimated_tariff(self):
        self.prepare()
        for source in ("billed","tariff"):
            write(self.folder,record(cost_source=source))
            bill=Reader(self.folder).query(dict(thread_id=T))["billing"]
            if source=="billed":
                self.assertEqual((bill["usd"],bill["rub"],bill["coverage"]),("0","0","full"))
            else:
                self.assertGreater(float(bill["rub"]),0)
                self.assertEqual(bill["coverage"],"unknown")

    def test_only_selected_pro100_calibration_can_price_flat_counters(self):
        self.prepare("openai")
        b=Reader(self.folder).query(dict(thread_id=T))["billing"]
        if "equivalent_usd" in b:
            self.assertTrue(b["estimated"])
            self.assertAlmostEqual(float(b["equivalent_usd"]),float(b["task_percent"])/6)
        for plan,source in (("plus",PRO100_PRIOR),("prolite","untrusted"),("unknown",PRO100_PRIOR)):
            v=dict(_meters=[meter(66,66,plan)],task_usage_complete=True,thread_id=T,turn_id=A,
                   task_usage=dict(total_tokens=20000),quota_estimate_percent=.18,quota_estimate_method=source)
            b=Billing(Reader(self.folder)).decorate(v,"openai")["billing"]
            self.assertNotIn("task_percent",b)
            self.assertNotIn("equivalent_usd",b)
            self.assertNotIn("used_percent",b)


if __name__=="__main__":
    unittest.main()
