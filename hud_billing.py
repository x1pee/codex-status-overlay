"""Read-only, per-turn billing. No network, message text, account secrets or API rates."""
from contextlib import closing
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import sqlite3
import time

from quota_estimator import effort_from_context, epoch, model_id, PRO100_PRIOR

PLANS = {"plus":20, "prolite":100, "pro":200, "promax":500}
NO_PRICE = {"free","go"}
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
MONEY = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,12})?")
WEEK = 10080
# Valuation convention only. It never changes the weekly token estimate.
BUDGET_PP = (4 + 2) * 100
# Same-model relative capacity at the same token mix, ModelDial, Dec 2026.
# https://modeldial.com/en/subscriptions/codex — not a raw subscription cap.
# Columns: Plus, Pro 100, Pro 200, Pro 500. No extrapolation to unknown models.
PLAN_INDEX={"plus":0,"prolite":1,"pro":2,"promax":3}
CAPACITY={
    "gpt-6.3-astra":(5.43,30.14,60.27,141.22),
    "gpt-6.2-sol":(11.61,117.64,235.29,564.87),
    "gpt-6.2-astra":(2.59,26.26,52.52,126.09),
    "gpt-5.6-sol":(7.15,77.79,155.58,401.15),
    "gpt-6-sol":(11.23,113.07,226.14,583.10),
    "gpt-6-astra":(1.85,19,38,92),
    "gpt-6.1-terra":(20.59,204,408,1052),
    "gpt-6.1-sol":(10.29,102,204,526),
}
MAX_SNAPSHOT = 1024 * 1024


def number(v):
    return type(v) in (float,int) and -1e15 < v < 1e15 and math.isfinite(v)


def plain(d):
    return format(d.normalize(), "f")


def plan_points(row,plan):
    base=row.get("quota_estimate_percent")
    if plan not in PLANS or not number(base) or base<=0:return None
    if plan=="prolite":return base
    parts=row.get("quota_estimate_pro100_by_model")
    if (not isinstance(parts,dict) or not parts or
            any(m not in CAPACITY or not number(v) or v<0 for m,v in parts.items()) or
            not math.isclose(sum(parts.values()),base,abs_tol=1e-8)):
        return None
    return round(sum(v*CAPACITY[m][1]/CAPACITY[m][PLAN_INDEX[plan]] for m,v in parts.items()),8)


class Meter:
    """Only two samples inside this attempt. Never use an earlier chat as baseline."""
    def __init__(self):
        self.data = {}

    def value(self):
        return dict(self.data)

    def observe(self, rates, timestamp):
        if not isinstance(rates, dict) or not rates:
            return
        d = self.data
        plan = rates.get("plan_type")
        # Preliminary samples can lack a plan and have a moving expiry.
        # Start at the first typed sample, never bridge two confirmed windows.
        if plan is None and "reset" not in d:
            return
        if not isinstance(plan, str) or (plan not in PLANS and plan not in NO_PRICE):
            plan = "unknown"
        windows = [rates.get(k) for k in ("primary","secondary")]
        weekly_windows = [w for w in windows if isinstance(w,dict) and w.get("window_minutes")==WEEK]
        if not weekly_windows and plan in NO_PRICE:
            weekly_windows=[w for w in windows if isinstance(w,dict) and
                            type(w.get("window_minutes")) is int and 0<w["window_minutes"]<WEEK]
        if rates.get("limit_id")!="codex" or len(weekly_windows)!=1:
            # Exhaustion can append an empty premium bucket. It cannot provide
            # a baseline or invalidate the typed plan from the codex bucket.
            if (rates.get("limit_id")=="premium" and plan==d.get("plan") and plan in PLANS
                    and not any(windows)):
                d["estimate_only"] = True
                return
            if "reset" in d:
                d["invalid"] = True
            return
        w = weekly_windows[0]
        minutes=w["window_minutes"]
        used, reset = w.get("used_percent"), w.get("resets_at")
        at = epoch(timestamp)
        if not (number(used) and 0<=used<=100 and number(reset) and number(at)
                and reset-minutes*60<=at<reset):
            d["invalid"] = True
            return
        if "reset" not in d:
            d.update(plan=plan, reset=reset, first=used, start=at, minutes=minutes)
        # Codex occasionally alternates the same expiry by one second.
        # Compare to the original expiry so this tolerance cannot accumulate.
        elif (at>=d["reset"] or plan!=d["plan"] or minutes!=d["minutes"]
              or used<d["last"] or at<d["end"]):
            d["invalid"] = True
        elif abs(reset-d["reset"])>1:
            # A new week's provisional expiry can move by several seconds.
            # Discard the account delta, but keep the independently typed plan.
            d["estimate_only"] = True
        d.update(last=used,end=at)

    def claude_usage(self, model, effort, delta, info):
        # The Anthropic messages bridge reports exclusive input, cache reads and
        # writes separately. The legacy Codex total contains only input+output.
        if not model or not model.startswith("claude-"):
            return
        d = self.data
        last = info.get("last_token_usage")
        if not isinstance(last,dict) or any(last.get(k)!=v for k,v in delta.items()):
            d["token_gap"]=True
            return
        raw=delta["input_tokens"]+delta["output_tokens"]
        write=last.get("cache_write_input_tokens",0)
        if type(write) is not int or write<0 or raw!=delta["total_tokens"]:
            d["token_gap"]=True
            return
        d["raw"]=d.get("raw",0)+raw
        d["tokens"]=d.get("tokens",0)+raw+delta["cached_input_tokens"]+write
        d["requests"]=d.get("requests",0)+1
        d.update(model=model,effort=effort)


def weekly(samples, *, allow_estimate=False):
    """Sum observed changes, never the gap between retries or different resets."""
    if not samples or not all(isinstance(s,dict) and not s.get("invalid")
                              and "reset" in s for s in samples):
        return None
    first=samples[0]
    minutes=first.get("minutes",WEEK)
    if (type(minutes) is not int or not 0<minutes<=WEEK or
            minutes!=WEEK and first.get("plan") not in NO_PRICE):return None
    change=Decimal(0)
    prev=None
    for s in samples:
        if (s.get("plan")!=first.get("plan") or s.get("minutes",WEEK)!=minutes
                or not all(number(s.get(k)) for k in ("reset","start","end","first","last"))
                or not (s["reset"]-minutes*60<=s["start"]<=s["end"]<s["reset"])
                or not 0<=s["first"]<=s["last"]<=100
                or prev and prev["end"]>s["start"]):
            return None
        if s.get("estimate_only") or abs(s["reset"]-first["reset"])>1:
            change=None
        if change is not None:
            if prev and prev["last"]>s["first"]:
                return None
            change+=Decimal(str(s["last"]))-Decimal(str(s["first"]))
        prev=s
    plan=first.get("plan")
    if change is None:
        # A retry may cross a reset. Only price the task's own weighted tokens,
        # never stitch together the account counters from different windows.
        if allow_estimate and plan in PLANS:
            return dict(kind="weekly",plan=plan,window_minutes=WEEK,
                        monthly_usd=PLANS[plan],budget_pp=BUDGET_PP)
        return None
    out=dict(kind="weekly" if minutes==WEEK else "window",plan=plan,
             delta_pp=plain(change),window_minutes=minutes)
    if plan in PLANS:
        out.update(monthly_usd=PLANS[plan], budget_pp=BUDGET_PP)
        if change>0:
            out["equivalent_usd"]=plain(Decimal(PLANS[plan])*change/BUDGET_PP)
    return out


def snapshot(home, thread, turn):
    if not all(isinstance(v,str) and UUID.fullmatch(v) for v in (thread, turn)):
        return None
    try:
        root=Path(home).resolve()
        path=root/"hud-usage"/thread/(turn+".json")
        if path.resolve()!=path:
            return None
        with path.open("rb") as f:
            raw=f.read(MAX_SNAPSHOT+1)
        if len(raw)>MAX_SNAPSHOT:
            return None
        v=json.loads(raw)
        if not (isinstance(v,dict) and type(v.get("version")) is int and v["version"]==1
                and v.get("thread_id")==thread and v.get("turn_id")==turn
                and v.get("provider")=="token88" and v.get("currency")=="CNY"
                and type(v.get("complete")) is bool and type(v.get("total_tokens")) is int
                and 0<=v["total_tokens"]<10**15):
            return None
        fields=("model","effort","total_tokens","complete","cost_source","cost_credit",
                "paid_credit","free_credit","cost_cny","paid_cny","observed_requests","priced_requests")
        return {k:v.get(k) for k in fields}
    except (OSError,ValueError,TypeError,RecursionError,RuntimeError):
        return None


def amount(row,field):
    v=row.get(field)
    return Decimal(v) if isinstance(v,str) and MONEY.fullmatch(v) else None


# Verified daily table, https://www.cbr.ru/currency_base/daily/?UniDbQuery.Posted=True&UniDbQuery.To=16.12.2026
# The HUD never transmits telemetry or makes an HTTP request.
BASE_FX=("2026-12-16", Decimal("12.3735"), Decimal("83.3603"))


def rates(home):
    try:
        path=Path(home)/"hud-exchange.json"
        if path.stat().st_size>2048:
            return BASE_FX
        raw=json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw,dict):
            date=raw.get("as_of")
            cny,usd=amount(raw,"rub_per_cny"),amount(raw,"rub_per_usd")
            if (isinstance(date,str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}",date)
                    and cny and usd and cny<10000 and usd<10000):
                return date,cny,usd
    except (OSError,ValueError,TypeError,RecursionError):
        pass
    return BASE_FX


def converted(bill,home):
    # For settled requests only the paid component represents money spent.
    # An unconfirmed tariff is a separate gross quote, not an actual debit.
    result={k:v for k,v in bill.items() if k not in ("paid_cny","free_credit","cost_cny")}
    if "cost_cny" not in bill:
        return result
    date,cny,usd=rates(home)
    if bill["cost_source"]=="billed":
        paid=Decimal(bill["paid_cny"])
        free=Decimal(bill["free_credit"])
        result["coverage"]=("partial" if paid else "full") if free else "none"
    else:
        paid=Decimal(bill["cost_cny"])
        result["coverage"]="unknown"
    rub=paid*cny
    result.update(rub=plain(rub),usd=plain(rub/usd),fx_date=date)
    return result


class Billing:
    def __init__(self,reader):
        self.reader=reader
        self.cache={}

    @staticmethod
    def token88(records):
        out={"kind":"token88"}
        if not records or not all(records):
            return out
        out.update(total_tokens=sum(v["total_tokens"] for v in records),
                   model=model_id(records[0].get("model")),effort=effort_from_context(records[0]))
        cost=paid=free=Decimal(0)
        tariff=False
        for v in records:
            price=amount(v,"cost_cny")
            observed=v.get("observed_requests")
            if (not v["complete"] or price is None or amount(v,"cost_credit")!=price
                    or v.get("cost_source") not in ("tariff","billed")
                    or observed is not None and (type(observed) is not int or observed<=0
                                                or v.get("priced_requests")!=observed)):
                return out
            cost+=price
            if v["cost_source"]=="tariff":
                tariff=True
                continue
            p,f=amount(v,"paid_cny"),amount(v,"free_credit")
            if p is None or f is None or p!=amount(v,"paid_credit") or p+f!=price:
                return out
            paid+=p
            free+=f
        out.update(cost_source="tariff" if tariff else "billed",cost_cny=plain(cost))
        if not tariff:
            out.update(paid_cny=plain(paid),free_credit=plain(free))
        return out

    def _links(self, thread, ids, start, end, worker_mode):
        """Check the official spawn tree AND root_turn_id. Never guess by time."""
        key=(thread,tuple(ids),start,end,worker_mode)
        hit=self.cache.get(key)
        if hit and time.monotonic()-hit[0] < (2 if end is None else 45):
            return hit[1]
        if not ids or not number(start):
            return None
        # Cache a negative result too. A concurrent chat must not produce a
        # database scan on every redraw, and a query failure cannot grant money.
        self.cache[key]=(time.monotonic(),None)
        while len(self.cache)>128:
            del self.cache[next(iter(self.cache))]
        finish=end if end is not None else time.time()
        with closing(self.reader.connect("state_5.sqlite")) as c:
            family={r[0] for r in c.execute("""WITH RECURSIVE fam(id) AS (
                SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=?
                UNION SELECT child_thread_id FROM thread_spawn_edges JOIN fam ON parent_thread_id=fam.id)
                SELECT id FROM fam LIMIT 257""",(thread,))}
            if len(family)>256:
                return None
            if worker_mode:
                candidates=family
            else:
                candidates={r[0] for r in c.execute("""SELECT id FROM threads WHERE id<>?
                  AND model_provider='openai' AND created_at<=? AND updated_at>=? LIMIT 257""",
                  (thread,finish,int(start)))}
        if len(candidates)>256:
            return None
        links=[]
        if candidates:
            with closing(self.reader.connect("thread_history_1.sqlite")) as c:
                placeholders=",".join("?" for _ in candidates)
                has_root=any(r[1]=="root_turn_id" for r in c.execute("PRAGMA table_info(thread_turns)"))
                root_col="root_turn_id" if has_root else "NULL"
                query=f"""SELECT thread_id,turn_id,{root_col} FROM thread_turns
                    WHERE thread_id IN ({placeholders}) AND started_at<=?
                    AND (completed_at IS NULL OR completed_at>=?) LIMIT 257"""
                for child,turn,root in c.execute(query,(*candidates,finish,int(start))):
                    if child in family and root in ids:
                        links.append((child,turn))
                    elif not worker_mode:
                        return None
                    elif not root:
                        return None
                    if len(links)>64:
                        return None
        self.cache[key]=(time.monotonic(),links)
        return links

    def _token88(self,v,ids,meters,start,end):
        thread=v["thread_id"]
        result={"kind":"token88"}
        if (not ids or ids[-1]!=v["turn_id"] or len(ids)!=len(set(ids))
                or v.get("task_chain_error")=="retry_chain_exceeds_bound"
                or "historical_retry_chain_exceeds_bound" in v.get("warnings",[])):
            return result
        root=[snapshot(self.reader.home,thread,t) for t in ids]
        if all(root):
            links=self._links(thread,ids,start,end,True)
            if links is None or len(links)<(v.get("subagent_count") or 0):
                return result
            children=[snapshot(self.reader.home,child,turn) for child,turn in links]
            if not all(children):
                return result
            # Show the current root model first. Snapshots are cumulative per
            # request group; never add the raw rollout or a previous poll twice.
            result=self.token88(list(reversed(root))+children)
            if any(m and r.get("observed_requests") is not None
                   and m.get("requests",0)>r["observed_requests"] for m,r in zip(meters,root)):
                return {"kind":"token88"}
        return result

    def decorate(self,row,provider):
        """Presentation fields are rebuilt after cache lookup, never persisted."""
        v=dict(row)
        ids=v.get("task_attempt_ids") or [v.get("turn_id")]
        meters=v.pop("_meters",None) or []
        start=epoch(v.get("task_first_started_at") or v.get("started_at"))
        end=epoch(v.get("completed_at"))
        # Do not let an old calibration leak empirical percentages into
        # model/mode suffixes on a different plan or provider.
        if provider in ("token88","openai") and isinstance(v.get("effort_breakdown"),dict):
            v["effort_breakdown"]={k:{"total_tokens":part.get("total_tokens")}
                                   for k,part in v["effort_breakdown"].items() if isinstance(part,dict)}
        if provider=="token88":
            v.update(quota_estimate_percent=None,quota_estimate_method="token88",
                     quota_disabled=True,billing={"kind":"token88"})
            try:
                v["billing"]=self._token88(v,ids,meters,start,end)
            except (OSError,sqlite3.Error,TypeError,ValueError):
                pass
            b=v["billing"]
            known=[m for m in meters if isinstance(m,dict) and type(m.get("tokens")) is int and type(m.get("raw")) is int]
            if "total_tokens" not in b and known:
                b.update(total_tokens=sum(m["tokens"] for m in known),
                         model=known[-1].get("model"),effort=known[-1].get("effort"))
                raw=(v.get("task_usage") or {}).get("total_tokens")
                b["lower_bound"]=(len(known)!=len(ids) or any(m.get("token_gap") for m in known)
                                  or sum(m["raw"] for m in known)!=raw)
            v["billing"]=converted(b,self.reader.home)
            return v
        if provider!="openai":
            return v
        try:
            complete=(v.get("task_usage_complete") is True
                      and v.get("task_chain_usage_complete") is not False
                      and (v.get("task_usage") or {}).get("total_tokens",0)>0)
            can_estimate=complete and v.get("quota_estimate_method")==PRO100_PRIOR
            bill=weekly(meters,allow_estimate=can_estimate)
            if not bill:
                v.update(quota_estimate_percent=None,quota_disabled=True)
                return v
            isolated=False
            # A whole point may be crossed by a tiny generation. Do not assign
            # that step (or external activity) to one chat, even if it is alone.
            coarse=all(float(m[k]).is_integer() for m in meters for k in ("first","last"))
            pct=plan_points(v,bill["plan"]) if can_estimate else None
            prefer_tokens="budget_pp" in bill and coarse
            if complete and not prefer_tokens and bill.get("delta_pp","0")!="0":
                try:
                    isolated=self._links(v["thread_id"],ids,start,end,False) is not None
                except (OSError,sqlite3.Error):
                    pass
            # The account balance never belongs in the per-task HUD. When the
            # counter is flat or shared, use a calibrated estimate of this task
            # only, including its retry chain and confirmed workers.
            bill.pop("used_percent",None)
            method="weekly_observed"
            if "budget_pp" in bill:
                bill.pop("equivalent_usd",None)
                points=None
                if isolated:
                    points=Decimal(bill["delta_pp"])
                elif pct is not None:
                    if number(pct) and 0<pct:
                        points=Decimal(str(pct))
                        # The account delta plus one rounding step is a sanity
                        # bound only for a fully bracketed, single attempt.
                        if ("delta_pp" in bill and len(meters)==len(ids)==1
                                and start is not None and end is not None and end>start
                                and abs(meters[0]["start"]-start)<=5
                                and abs(meters[0]["end"]-end)<=5
                                and meters[0]["end"]>meters[0]["start"]):
                            ceiling=min(Decimal(100),Decimal(bill["delta_pp"])+1)
                            if points>ceiling:
                                points=ceiling
                                bill["account_bound"]=True
                        method=PRO100_PRIOR if bill["plan"]=="prolite" else "model_relative_capacity"
                if points is not None:
                    bill.update(task_percent=plain(points),estimated=not isolated,
                                equivalent_usd=plain(points*bill["monthly_usd"]/bill["budget_pp"]))
                else:
                    method="unavailable"
            elif not isolated:
                bill.pop("equivalent_usd",None)
                bill["delta_pp"]="0"
                method="unavailable"
            v.update(billing=bill,quota_estimate_percent=None,quota_estimate_method=method,quota_disabled=True)
        except (OSError,sqlite3.Error,TypeError,KeyError,ValueError):
            v.update(quota_estimate_percent=None,quota_disabled=True)
        return v
