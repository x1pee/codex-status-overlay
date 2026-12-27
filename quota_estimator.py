"""Weight local per-task token categories against empirical reference samples.

Subscription valuation is separate. Neither an account-wide delta nor a
subscription price establishes how much quota any one request consumed.
"""
from contextlib import closing
import datetime as dt
import json
import math
import re
from pathlib import Path
import sqlite3
import time

FIELDS=("input_tokens","cached_input_tokens","output_tokens","reasoning_output_tokens","total_tokens")
MAX_TAIL=16*1024*1024
MAX_CANDIDATES=64
METHOD="observed_account_delta_x_local_weighted_usage_share"
PRO100_PRIOR="pro100_forum_weighted_prior_low_confidence"
CAVEAT="Approximate local allocation, not a measured task quota. Unrecorded remote work and rounded account percentages can bias it. Weight: uncached input + 0.05*cached input + 5*output; not a subscription token budget or API-price conversion."


def epoch(value):
    if isinstance(value,(int,float)):return value/1000 if value>1e10 else value
    if not value:return None
    try:return dt.datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp()
    except (ValueError,TypeError):return None


def counts(value):
    if not isinstance(value,dict) or any(type(value.get(k)) is not int or value[k]<0 for k in FIELDS):return None
    return {k:value[k] for k in FIELDS}


def weight(value):
    if value is None or value["cached_input_tokens"]>value["input_tokens"]:return None
    return value["input_tokens"]-value["cached_input_tokens"]+value["cached_input_tokens"]*.05+value["output_tokens"]*5


def model_counts(value):
    if not isinstance(value,dict):return None
    result={}
    for model,usage in value.items():
        parsed=counts(usage)
        if not isinstance(model,str) or parsed is None:return None
        result[model]=parsed
    return result


def merge_models(target,addition):
    for model,value in addition.items():
        before=target.setdefault(model,{k:0 for k in FIELDS})
        target[model]={k:before[k]+value[k] for k in FIELDS}


def effort_from_context(payload):
    value=payload.get("effort") or payload.get("reasoning_effort")
    if not isinstance(value,str):return "unknown"
    value=value.strip().lower().replace("-","").replace("_","").replace(" ","")
    if value in ("extrahigh","veryhigh","extra"):value="xhigh"
    return value if value in ("none","minimal","light","low","medium","high","xhigh","max","ultra","persistent") else "unknown"


def effort_key(model,effort):
    return (model or "unknown")+"|"+effort


def advance_breakdown(combined,old,new):
    combined,old,new=map(model_counts,(combined,old,new))
    if combined is None or old is None or new is None:return None
    zero={k:0 for k in FIELDS}
    for key in old.keys()|new.keys():
        before,after=old.get(key,zero),new.get(key,zero)
        part=combined.get(key,zero)
        combined[key]={k:part[k]+after[k]-before[k] for k in FIELDS}
    return combined if all(v>=0 for u in combined.values() for v in u.values()) else None


# Codex/Work Standard credits per 1M tokens, 2026-12-16.
# https://learn.chatgpt.com/docs/pricing#token-rates . Not plan capacity.
STANDARD_RATES={
    "gpt-6.3-astra":(200,10,1000), "gpt-6.2-astra":(200,10,1000),
    "gpt-6-astra":(250,25,1250), "gpt-6.2-sol":(50,2.5,250),
    "gpt-6.1-sol":(50,2.5,250), "gpt-6.1-terra":(25,1.25,125),
    "gpt-6-sol":(50,5,250), "gpt-6-luna":(2.5,.25,12.5),
    "gpt-5.6-sol":(125,12.5,750), "gpt-5.6-terra":(50,5,300),
    "gpt-5.6-luna":(5,.5,30),
    "daybreak-blue":(125,12.5,750), "daybreak-red":(312.5,31.25,1875),
    "gpt-6-rosalind-research":(250,25,1250),
    "gpt-5.5-rosalind-research":(125,12.5,625),
    "gpt-5.5-rosalind-discovery":(125,12.5,625),
    # A generic GPT Image 2 total cannot identify the input modality.
    "gpt-image-2-text":(125,31.25,250), "gpt-image-2-image":(200,50,750),
}
STANDARD_RATES["gpt-6.2-sol-work"]=STANDARD_RATES["gpt-6.2-sol"]


def model_id(value):
    """Normalize only explicit names. Never infer a rate by prefix."""
    if not isinstance(value,str) or len(value)>120:return "unknown"
    name=re.sub(r"[ _]+","-",value.strip().lower())
    return name if re.fullmatch(r"[a-z0-9][a-z0-9.+-]*",name) else "unknown"


def standard_units(parts):
    """Normalize once to Sol input units. Reasoning is already part of output."""
    if not parts:return None
    total=0
    for name,u in parts.items():
        cached=u["cached_input_tokens"]
        if (cached>u["input_tokens"] or u["reasoning_output_tokens"]>u["output_tokens"]
                or u["total_tokens"]!=u["input_tokens"]+u["output_tokens"]):return None
        if not u["total_tokens"]:continue
        name=model_id(name)
        if name not in STANDARD_RATES:return None
        a,b,c=STANDARD_RATES[name]
        total+=(u["input_tokens"]-cached)*a+cached*b+u["output_tokens"]*c
    return total/50


def quota_indicators(result):
    task=counts(result.get("task_usage"));models=model_counts(result.get("task_usage_by_model"))
    if task is None:return
    known=models is not None and all(sum(u[k] for u in models.values())==task[k] for k in FIELDS)
    weighted=standard_units(models) if known else None
    result["task_cost_indicators"]={"uncached_input_tokens":task["input_tokens"]-task["cached_input_tokens"],
        "cached_input_percent":round(task["cached_input_tokens"]/task["input_tokens"]*100,3) if task["input_tokens"] else None,
        "output_tokens":task["output_tokens"],"reasoning_already_in_output":True,
        "subagents_included":True,"model_breakdown_available":models is not None,
        "relative_weighted_units":round(weighted,3) if weighted is not None else None}


def allocation(baseline,current,family_weight,local_weight):
    if not baseline or not current:return None,"quota_baseline_unavailable"
    if baseline.get("resets_at")!=current.get("resets_at") or baseline.get("window_minutes")!=current.get("window_minutes"):return None,"quota_window_changed"
    if current.get("window_minutes")!=10080:return None,"weekly_quota_window_required"
    delta=current["used_percent"]-baseline["used_percent"]
    if delta<0:return None,"quota_counter_decreased"
    if delta==0:return None,"account_delta_below_reported_resolution"
    if not local_weight or family_weight is None or family_weight<=0 or family_weight>local_weight+1e-6:return None,"local_usage_share_unavailable"
    return round(delta*family_weight/local_weight,3),None


def pro100_prior(result,config):
    task=counts(result.get("task_usage"));models=model_counts(result.get("task_usage_by_model"))
    reference=config.get("pro100_reference") or {}
    if not isinstance(reference,dict):return result
    source_models=model_counts(reference.get("usage_by_model"))
    amount=standard_units(models);denominator=standard_units(source_models)
    percent=reference.get("weekly_used_percent")
    source=reference.get("source_url","")
    if task is None or amount is None or not denominator or not isinstance(percent,(int,float)) or isinstance(percent,bool) or not 0<percent<=100 or not isinstance(source,str) or not source.startswith("https://"):return result
    if any(sum(u[k] for u in models.values())!=task[k] for k in FIELDS):return result
    # Use the same model for numerator and reference whenever possible. A
    # blended week can bias an Astra-only task, especially with long contexts.
    factors={}
    sources=[]
    profiles=config.get("pro100_models")
    for model,part in models.items():
        if not part["total_tokens"]:continue
        key=model_id(model)
        profile=profiles.get(key) if isinstance(profiles,dict) else None
        if profile is None:
            factors[key]=percent/denominator
            sources.append(source)
            continue
        if not isinstance(profile,dict):return result
        sample=counts(profile.get("usage"))
        units=standard_units({key:sample}) if sample else None
        points=profile.get("weekly_used_percent")
        url=profile.get("source_url")
        if (not units or type(points) not in (int,float) or not 0<points<=100
                or not isinstance(url,str) or not url.startswith("https://")):return result
        factors[key]=points/units
        sources.append(url)

    def estimate(parts):
        return round(sum(standard_units({m:u})*factors[model_id(m)]
                         for m,u in parts.items() if u["total_tokens"]),8)

    output=dict(result)
    contributions={}
    for model,part in models.items():
        if part["total_tokens"]:
            key=model_id(model)
            contributions[key]=contributions.get(key,0)+standard_units({model:part})*factors[key]
    output.update(quota_estimate_percent=estimate(models),
        quota_estimate_pro100_by_model=contributions,
        quota_estimate_method=PRO100_PRIOR,quota_estimate_confidence="low",
        quota_estimate_basis="Pro100 weighted weekly samples, model-specific when available",
        quota_estimate_measured_error=result.get("quota_estimate_error"),quota_estimate_error=None,
        quota_estimate_sources=list(dict.fromkeys(sources))+[config.get("standard_rate_source_url")],
        quota_estimate_assumptions=["Self-reported Pro100 samples, not verified plan capacity.",
            "Standard speed assumed; model/category credit rates only normalise the observed workload.",
            "November allowance doubling already predates sample; no extra factor of two.",
            "Later accounting corrections, speed, remote activity and other features may change actual usage."],
        quota_estimate_caveat="Low-confidence Pro100 empirical estimate, not measured task billing or official token allowance.")
    breakdown=effort_groups(result)
    if breakdown and all(standard_units(parts) is not None for parts in breakdown.values()):
        output["effort_breakdown"]={effort:{"total_tokens":sum(u["total_tokens"] for u in parts.values()),
            "weekly_percent":estimate(parts)} for effort,parts in breakdown.items()}
    return output


def effort_groups(result):
    task=counts(result.get("task_usage"));parts=model_counts(result.get("task_usage_by_effort_model"))
    if task is None or not parts or any(sum(u[k] for u in parts.values())!=task[k] for k in FIELDS):return {}
    groups={}
    by_model={}
    for key,usage in parts.items():
        model,sep,effort=key.partition("|")
        if not sep or not effort:return {}
        if usage["total_tokens"]:
            merge_models(groups.setdefault(effort,{}),{model:usage})
            merge_models(by_model,{model:usage})
    models=model_counts(result.get("task_usage_by_model"))
    if models is not None and by_model!={k:v for k,v in models.items() if v["total_tokens"]}:return {}
    return groups


def forum_prior(result,model,config):
    """Explicit user-requested empirical fallback, never a promised plan capacity."""
    if (isinstance(config,dict) and config.get("plan")=="pro_100"
            and result.get("quota_estimate_method")==METHOD and result.get("quota_estimate_percent") is not None):
        # A rounded account-wide delta cannot identify this task's spend.
        result={k:v for k,v in result.items() if not k.startswith("quota_estimate_")}
        result["quota_estimate_percent"]=None
    if result.get("quota_estimate_percent") is not None:return result
    if not isinstance(config,dict) or config.get("enabled") is not True:return result
    if config.get("plan")=="pro_100":return pro100_prior(result,config)
    reference_model=config.get("model")
    if reference_model!="gpt-6.1-sol" or config.get("plan")!="pro_200":return result
    equivalent_model=config.get("standard_rate_equivalent_model")
    rate_source=config.get("standard_rate_source_url")
    supported_models={reference_model}
    if equivalent_model=="gpt-6.2-sol" and isinstance(rate_source,str) and rate_source.startswith("https://"):
        supported_models.add(equivalent_model)
    else:
        equivalent_model=None
    if not isinstance(model,str) or model not in supported_models:return result
    denominator=config.get("raw_weekly_tokens")
    task=counts(result.get("task_usage"))
    if isinstance(denominator,bool) or not isinstance(denominator,(int,float)) or not math.isfinite(denominator) or denominator<=0 or task is None:return result
    source=config.get("source_url")
    if not isinstance(source,str) or not source.startswith("https://"):return result
    models=model_counts(result.get("task_usage_by_model"))
    if ((model!=reference_model and not models) or
            (models is not None and any(m not in supported_models and u["total_tokens"] for m,u in models.items()))):
        output=dict(result)
        output.update(quota_estimate_error="mixed_or_unknown_task_models",quota_estimate_basis="unavailable_for_mixed_model_family")
        return output
    transferred=model!=reference_model or bool(models and models.get(equivalent_model,{}).get("total_tokens"))
    output=dict(result)
    source_usage=counts(config.get("source_usage"))
    source_percent=config.get("source_weekly_used_percent")
    source_weight=weight(source_usage) if source_usage is not None else None
    weighted_source_valid=(models is not None and source_usage is not None and
        config.get("source_usage_model")==reference_model and isinstance(source_percent,(int,float)) and
        not isinstance(source_percent,bool) and 0<source_percent<=100 and source_weight is not None and source_weight>0)
    estimate=task["total_tokens"]/denominator*100
    method="forum_prior_low_confidence"
    basis="raw_token_projection; source_reset_cycle_category_breakdown_unavailable"
    if weighted_source_valid:
        # Workload-normalisation heuristic only, not conversion of API prices to plan quota.
        estimate=weight(task)/weight(source_usage)*source_percent
        method="forum_weighted_usage_prior_low_confidence"
        basis="confirmed_source_categories_relative_weight_heuristic"
    output.update(quota_estimate_percent=round(estimate,4),
                  quota_estimate_method=method,quota_estimate_confidence="low",quota_estimate_basis=basis,
                  quota_estimate_measured_error=result.get("quota_estimate_error"),quota_estimate_error=None,
                  quota_estimate_denominator_tokens=denominator,quota_estimate_sources=[source],
                  quota_estimate_assumptions=["User-declared Pro $200; plan not verified by this tool.",
                    "Forum sample used High reasoning, while this user mainly uses Ultra; Fast and workload mix can differ.",
                    "The source's 98.2% cache figure belongs to a different rolling window; the measured reset-cycle breakdown is not available.",
                    "Raw-token capacity is not transferable between cache/output/model mixes. Voice/image activity may not be exposed in token events.",
                    "One forum observation, not an official quota or guarantee. Personal measured allocation takes priority."],
                  quota_estimate_caveat="Low-confidence forum-based approximation of weekly quota, using an editable raw-token reference. Not a bill, guarantee, or official plan token allowance.")
    if transferred:
        output["quota_estimate_basis"]+="; standard_credit_rate_equivalence"
        output["quota_estimate_sources"].append(rate_source)
        output["quota_estimate_assumptions"].append(
            "GPT-6.2 Sol uses the GPT-6.1 Sol reference at Standard speed based on identical published Codex credit rates. "
            "Included Pro quota equivalence is an assumption. Fast and Ultrafast multipliers are not applied.")
    return output


class TurnRecords:
    """Verify a turn's generations against its own monotonic total.

    Never add them to token_count. A partial slice, bad ID, or a gap in
    the generation sequence cannot replace the original accounting.
    """
    def __init__(self,path):
        m=re.search(r"([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.jsonl$",Path(path).name,re.I)
        self.thread=m.group(1).lower() if m else None
        self.total={k:0 for k in FIELDS}
        self.models={}
        self.efforts={}
        self.seen=set()
        self.valid=True

    def add(self,p,turn,effort):
        if not self.valid or not turn or p.get("turn_id")!=turn:return None
        thread=p.get("thread_id")
        if not isinstance(thread,str) or not thread or self.thread and thread!=self.thread:return None
        self.thread=thread
        response=p.get("response_id")
        model=model_id(p.get("model"))
        if model=="unknown" or model.startswith("claude-"):return None
        if not isinstance(response,str) or not 0<len(response)<=256:return None
        if response in self.seen:return None
        delta=counts(p.get("usage"))
        total=counts(p.get("turn_token_usage"))
        if (len(self.seen)>=8192 or not delta or not total
                or delta["input_tokens"]+delta["output_tokens"]!=delta["total_tokens"]
                or delta["cached_input_tokens"]>delta["input_tokens"]
                or delta["reasoning_output_tokens"]>delta["output_tokens"]
                or any(self.total[k]+delta[k]!=total[k] for k in FIELDS)):
            self.valid=False
            return None
        self.seen.add(response)
        self.total=total
        merge_models(self.models,{model:delta})
        merge_models(self.efforts,{effort_key(model,effort):delta})
        return model,delta

    def covers(self,legacy):
        return (self.valid and self.seen and legacy is not None
                and self.total["total_tokens"]>legacy["total_tokens"]
                and all(self.total[k]>=legacy[k] for k in FIELDS))


class Samples:
    def __init__(self,path,start):
        self.path=Path(path);self.start=start;self.offset=0;self.samples=[];self.from_beginning=False;self.identity=None
        self.bytes_read=0
        self.model=None
        self.effort="unknown"
        self.root_turn=None
        self.turn=None
        self.native_turn=None
        self.native_samples=[]
        self.invalid_turns=set()
        self.skipping=False
        self.pending=False

    def parse(self,line):
        # Skip message/tool lines without deserializing or retaining their content.
        if not any(marker in line for marker in (b'"token_count"',b'"token_usage_record"',b'"turn_context"',b'"task_started"')):return None
        try:e=json.loads(line)
        except (ValueError,UnicodeDecodeError):return None
        if not isinstance(e,dict):return None
        p=e.get("payload",{})
        if e.get("type")=="turn_context" and isinstance(p,dict):
            if self.turn and p.get("turn_id") not in (None,self.turn):return None
            self.model=model_id(p.get("model"))
            root=p.get("root_turn_id")
            self.root_turn=root if isinstance(root,str) else None
            self.effort=effort_from_context(p)
            return None
        if e.get("type")=="event_msg" and isinstance(p,dict) and p.get("type")=="task_started" and (not p.get("turn_id") or p.get("turn_id")!=self.turn):
            self.turn=p.get("turn_id")
            self.native_turn=None
            self.model=self.root_turn=None
            self.effort="unknown"
        if e.get("type")=="token_usage_record" and isinstance(p,dict):
            stamp=epoch(e.get("timestamp"))
            if stamp is None:return None
            if self.native_turn is None:self.native_turn=TurnRecords(self.path)
            item=self.native_turn.add(p,self.turn,self.effort)
            if not self.native_turn.valid:self.invalid_turns.add(self.turn)
            if item:
                model,delta=item
                self.native_samples.append((stamp,p.get("root_turn_id") or self.root_turn,self.turn,model,self.effort,delta))
            return None
        if e.get("type")!="event_msg" or not isinstance(p,dict) or p.get("type")!="token_count":return None
        stamp=epoch(e.get("timestamp"))
        if stamp is None:return None
        info=p.get("info") or {};u=counts(info.get("total_token_usage")) if isinstance(info,dict) else None
        last=counts(info.get("last_token_usage")) if isinstance(info,dict) else None
        limit=None;r=p.get("rate_limits") or {};primary=r.get("primary") if isinstance(r,dict) else None
        if isinstance(primary,dict) and all(isinstance(primary.get(k),(int,float)) and not isinstance(primary[k],bool) for k in ("window_minutes","used_percent","resets_at")):
            limit={k:primary[k] for k in ("window_minutes","used_percent","resets_at")}
        return {"time":stamp,"usage":u,"last":last,"limit":limit,"root_turn":self.root_turn,"turn":self.turn,"model":self.model or "unknown","effort":self.effort}

    def scan(self,end,budget):
        """Read only complete JSONL samples and keep at most a bounded line in RAM."""
        cap=256*1024
        with self.path.open("rb") as f:
            f.seek(self.offset)
            while self.offset<end and budget>0:
                if budget<cap and not self.skipping and self.offset+budget<end:break
                line=f.readline(min(cap,budget,end-self.offset))
                if not line:break
                budget-=len(line)
                self.bytes_read+=len(line)
                if self.skipping:
                    self.skipping=not line.endswith(b"\n")
                elif not line.endswith(b"\n"):
                    if len(line)<cap:break
                    self.skipping=True
                else:
                    sample=self.parse(line)
                    if sample:self.samples.append(sample)
                self.offset=f.tell()
        self.pending=self.offset<end or self.skipping

    def poll(self):
        stat=self.path.stat();identity=(stat.st_dev,stat.st_ino)
        if self.identity!=identity or stat.st_size<self.offset:
            self.__init__(self.path,self.start)
            self.identity=identity
            self.offset=max(0,stat.st_size-MAX_TAIL)
            self.skipping=bool(self.offset)
            self.from_beginning=not self.offset
        self.scan(stat.st_size,MAX_TAIL)

    def interval(self,start,end,created):
        value,models,error=self.interval_details(start,end,created)
        return value,error

    def interval_details(self,start,end,created,efforts=None,roots=None):
        if self.pending:return None,None,"worker_index_in_progress"
        samples=[s for s in self.samples if s["time"]<=end]
        before=[s for s in samples if s["time"]<=start and s["usage"] is not None]
        after=[s for s in samples if s["time"]>start and s["usage"] is not None]
        if not after:
            if not self.from_beginning and not before and self.samples and self.samples[0]["time"]>end:
                return None,None,"interval_endpoint_outside_bounded_tail"
            return {k:0 for k in FIELDS},{},None
        if before:base=before[-1]["usage"]
        elif created>=start or (self.from_beginning and after[0]["last"]==after[0]["usage"]):
            # This thread did not exist before the interval. Its cumulative
            # per-thread usage belongs to this interval even if initial context
            # messages occupy more than the bounded tail.
            base={k:0 for k in FIELDS}
        else:return None,None,"interval_baseline_outside_bounded_tail"
        previous=base;by_model={};included={k:0 for k in FIELDS}
        observed_turns=set()
        for sample in after:
            current=sample["usage"]
            if any(current[k]<previous[k] for k in FIELDS):return None,None,"local_token_counter_decreased"
            delta={k:current[k]-previous[k] for k in FIELDS}
            if sample.get("root_turn") and roots and sample["root_turn"] not in roots:
                previous=current
                continue
            if delta["total_tokens"]:
                observed_turns.add(sample.get("turn"))
                included={k:included[k]+delta[k] for k in FIELDS}
                model=sample.get("model") or "unknown"
                # A truncated new-thread tail cannot prove the model of prior tokens.
                effort=sample.get("effort","unknown")
                if not before and not self.from_beginning and previous==base:model=effort="unknown"
                merge_models(by_model,{model:delta})
                if efforts is not None:merge_models(efforts,{effort_key(model,effort):delta})
            previous=current
        # A compacted worker can have a generation that did not advance
        # token_count. Use one ledger only and only for the selected roots.
        if self.native_samples and roots and observed_turns and None not in observed_turns:
            native={k:0 for k in FIELDS}
            groups,modes,turns={}, {}, set()
            for at,root,turn,model,effort,delta in self.native_samples:
                if not start<at<=end or root not in roots or turn in self.invalid_turns:continue
                turns.add(turn)
                for k in FIELDS:native[k]+=delta[k]
                merge_models(groups,{model:delta})
                merge_models(modes,{effort_key(model,effort):delta})
            if (turns==observed_turns and native["total_tokens"]>included["total_tokens"]
                    and all(native[k]>=included[k] for k in FIELDS)):
                if efforts is not None:
                    efforts.clear()
                    efforts.update(modes)
                return native,groups,None
        return included,by_model,None

    def limits(self,start,end):
        before=[s for s in self.samples if s["time"]<=start and s["limit"]]
        after=[s for s in self.samples if start<s["time"]<=end and s["limit"]]
        return (before[-1]["limit"] if before else None,
                after[-1]["limit"] if after else None,
                after[-1]["time"] if after else None)

    def lower_bound(self,start,end,roots=None):
        """Only observed last-generation usage when an earlier baseline is missing."""
        result={k:0 for k in FIELDS};seen=set()
        for sample in self.samples:
            if not start<sample["time"]<=end or sample["usage"] is None or sample["last"] is None:continue
            signature=tuple(sample["usage"][k] for k in FIELDS)
            if signature in seen or roots and sample.get("root_turn") and sample["root_turn"] not in roots:continue
            seen.add(signature)
            result={k:result[k]+sample["last"][k] for k in FIELDS}
        return result


class QuotaEstimator:
    def __init__(self,home):
        self.home=Path(home);self.files={};self.result_cache={}

        self._config_key=None
        self._config_value={}

    def configuration(self):
        try:
            path=Path(__file__).with_name("quota-calibration.json")
            st=path.stat()
            key=(str(path),st.st_ino,st.st_size,st.st_mtime_ns)
            if self._config_key!=key:
                config=json.loads(path.read_text(encoding="utf-8-sig")) if st.st_size<=16384 else {}
                self._config_value=config if isinstance(config,dict) else {}
                self._config_key=key
            return self._config_value
        except (OSError,ValueError,TypeError,RecursionError):
            return {}

    def prior(self,result,model):
        config=self.configuration()
        if result.get("quota_estimate_method")==PRO100_PRIOR:
            result=dict(result,quota_estimate_percent=None)
            result.pop("quota_estimate_pro100_by_model",None)
            result.pop("effort_breakdown",None)
        try:
            output=forum_prior(result,model,config)
        except (ValueError,TypeError,OverflowError):
            output=result
        # The model and effort are independent of any calibration or plan.
        if not output.get("effort_breakdown"):
            groups=effort_groups(output)
            if groups:output=dict(output,effort_breakdown={k:{"total_tokens":sum(u["total_tokens"] for u in group.values())} for k,group in groups.items()})
        if config.get("enabled") is False and not self.personal_enabled():
            output=dict(output,quota_disabled=True,quota_estimate_percent=None)
        return output

    def personal_enabled(self):
        config=self.configuration()
        return config.get("plan")!="pro_100" and config.get("personal_measured_enabled") is True

    def db(self):
        c=sqlite3.connect((self.home/"state_5.sqlite").resolve().as_uri()+"?mode=ro",uri=True,timeout=.5);c.row_factory=sqlite3.Row;c.execute("PRAGMA query_only=ON");return c

    def file(self,row,start):
        key=(row["id"],start);reader=self.files.get(key)
        if reader is None or reader.path!=Path(row["rollout_path"]):reader=Samples(row["rollout_path"],start);self.files[key]=reader
        stat=reader.path.stat()
        if reader.identity is None and stat.st_size>MAX_TAIL and (self.home/"thread_history_1.sqlite").is_file():
            # Start at the first overlapping turn. A resumed worker may have a
            # huge lifetime, so don't reindex its entire session at every task.
            try:
                uri=(self.home/"thread_history_1.sqlite").resolve().as_uri()+"?mode=ro"
                with closing(sqlite3.connect(uri,uri=True,timeout=.25)) as c:
                    first=c.execute("SELECT rollout_byte_offset FROM thread_turns WHERE thread_id=? AND (completed_at IS NULL OR completed_at>=?) ORDER BY rollout_ordinal LIMIT 1",(row["id"],int(start))).fetchone()
                if first and isinstance(first[0],int) and 0<=first[0]<stat.st_size:
                    reader.identity=(stat.st_dev,stat.st_ino)
                    reader.offset=first[0]
                    reader.from_beginning=not first[0] or row["created_at"]>=start
                    if first[0] and row["created_at"]<start:
                        lo=max(0,first[0]-1024*1024)
                        with reader.path.open("rb") as f:
                            f.seek(lo)
                            block=f.read(first[0]-lo)
                        reader.bytes_read+=len(block)
                        for line in reversed(block.splitlines()):
                            if b'"token_count"' in line and len(line)<256*1024:
                                sample=reader.parse(line)
                                if sample and sample["usage"]:
                                    reader.samples.append(sample)
                                    break
            except sqlite3.Error:pass
        reader.poll()
        while len(self.files)>128:del self.files[next(iter(self.files))]
        return reader

    def enrich(self,response):
        if response.get("task_attempt_count"):
            response=dict(response,started_at=response.get("task_first_started_at") or response.get("started_at"),
                turn_usage=response.get("root_task_usage"),turn_usage_lower_bound=response.get("root_task_usage_lower_bound"),turn_usage_by_model=response.get("root_task_usage_by_model"),turn_usage_by_effort_model=response.get("root_task_usage_by_effort_model"))
        default=dict(task_usage=None,task_usage_lower_bound=None,task_usage_complete=False,task_usage_by_model=None,subagent_count=0,quota_estimate_percent=None,quota_estimate_method=METHOD,
                     quota_estimate_caveat=CAVEAT,quota_estimate_error=None)
        root=response.get("thread_id");turn=response.get("turn_id");start=epoch(response.get("started_at"));completed=epoch(response.get("completed_at"))
        if not root or not turn or start is None:default["quota_estimate_error"]="task_interval_unknown";return default
        key=(root,turn,completed,start,tuple(response.get("task_attempt_ids") or []),tuple(response.get("task_root_ids") or []));cached=self.result_cache.get(key)
        # Do not freeze an empty first sample or an incomplete model map.
        # Recheck descendants on a short cadence; the parent updates every poll.
        root_now=counts(response.get("turn_usage"))
        models_now=model_counts(response.get("turn_usage_by_model"))
        efforts_now=model_counts(response.get("turn_usage_by_effort_model"))
        if cached and ((cached[2] is None)!=(root_now is None) or
                (cached[4] is None)!=(response.get("turn_usage_lower_bound") is None and root_now is None) or
                (cached[3] is None)!=(models_now is None) or (cached[5] is None)!=(efforts_now is None)
                or completed is not None and (cached[2]!=root_now or cached[3]!=models_now or cached[5]!=efforts_now
                    or cached[4]!=(counts(response.get("turn_usage_lower_bound")) or root_now))):
            cached=None
        if cached and (completed is not None and cached[1].get("task_usage_complete") or time.monotonic()-cached[0]<1.0):
            if completed is not None:return cached[1]
            result=dict(cached[1]);aggregate=counts(result.get("task_usage"));previous=cached[2];current=counts(response.get("turn_usage"))
            old_lower=cached[4] if len(cached)>4 else previous;new_lower=counts(response.get("turn_usage_lower_bound")) or current;lower=counts(result.get("task_usage_lower_bound"))
            if lower is not None and old_lower is not None and new_lower is not None and all(new_lower[k]>=old_lower[k] for k in FIELDS):result["task_usage_lower_bound"]={k:lower[k]+new_lower[k]-old_lower[k] for k in FIELDS}
            if aggregate is not None and previous is not None and current is not None:
                if all(current[k]>=previous[k] for k in FIELDS):
                    result["task_usage"]={k:aggregate[k]+current[k]-previous[k] for k in FIELDS}
                    by_model=model_counts(result.get("task_usage_by_model"));old_models=cached[3] if len(cached)>3 else None;new_models=model_counts(response.get("turn_usage_by_model"))
                    if by_model is not None and old_models is not None and new_models is not None:
                        by_model={m:dict(u) for m,u in by_model.items()}
                        for m in set(old_models)|set(new_models):
                            before=old_models.get(m,{k:0 for k in FIELDS});now=new_models.get(m,{k:0 for k in FIELDS})
                            base=by_model.setdefault(m,{k:0 for k in FIELDS})
                            by_model[m]={k:base[k]+now[k]-before[k] for k in FIELDS}
                        result["task_usage_by_model"]=by_model if all(v>=0 for u in by_model.values() for v in u.values()) else None
                    else:result["task_usage_by_model"]=None
                    result["task_usage_by_effort_model"]=advance_breakdown(result.get("task_usage_by_effort_model"),cached[5],response.get("turn_usage_by_effort_model"))
                    result.pop("effort_breakdown",None)
                    method=result.get("quota_estimate_method","")
                    if method==PRO100_PRIOR or str(method).startswith("forum_") or result.get("quota_estimate_percent") is None:
                        result["quota_estimate_percent"]=None
                        result=self.prior(result,response.get("model"))
                else:
                    result.update(task_usage=None,quota_estimate_percent=None,quota_estimate_error="root_counter_decreased")
            quota_indicators(result)
            return result
        end=completed or time.time()
        default["task_usage_lower_bound"]=counts(response.get("turn_usage_lower_bound")) or root_now
        try:
            personal_enabled=self.personal_enabled()
            with closing(self.db()) as c:
                family=[dict(r) for r in c.execute("WITH RECURSIVE family(id) AS (SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? UNION SELECT e.child_thread_id FROM thread_spawn_edges e JOIN family f ON e.parent_thread_id=f.id) SELECT t.id,t.rollout_path,t.model,t.created_at,t.updated_at FROM family f LEFT JOIN threads t ON t.id=f.id",(root,))]
                if any(r["id"] is None for r in family):
                    default["quota_estimate_error"]="family_metadata_incomplete"
                    default["task_usage_lower_bound"]=counts(response.get("turn_usage_lower_bound")) or counts(response.get("turn_usage"))
                    return default
                # A follow-up can resume an agent created in an earlier root turn.
                # Count only its recorded deltas during this task, never its lifetime.
                family=[r for r in family if r["id"]!=root and r["created_at"]<=end and r["updated_at"]>=int(start)]
                roots=c.execute("SELECT id,rollout_path,model,created_at FROM threads WHERE id=?",(root,)).fetchone() if personal_enabled else None
                candidates=[dict(r) for r in c.execute("SELECT id,rollout_path,model,created_at FROM threads WHERE updated_at>=? AND created_at<=? LIMIT ?",(int(start),int(end),MAX_CANDIDATES+1))] if personal_enabled else []
            default["subagent_count"]=len(family)
            root_usage=counts(response.get("turn_usage"))
            aggregate=dict(root_usage) if root_usage is not None else None
            root_lower=counts(response.get("turn_usage_lower_bound")) or root_usage
            lower=dict(root_lower) if root_lower is not None else {k:0 for k in FIELDS}
            by_model=model_counts(response.get("turn_usage_by_model"))
            if by_model is None and root_usage is not None:by_model={"unknown":dict(root_usage)}
            elif by_model is not None:by_model={m:dict(u) for m,u in by_model.items()}
            active_family_count=0
            by_effort=model_counts(response.get("turn_usage_by_effort_model"))
            accepted_roots=set(response.get("task_attempt_ids") or [turn])
            accepted_roots.update(response.get("task_root_ids") or [])
            for row in family:
                child_effort={}
                try:
                    reader=self.file(row,start)
                    value,child_models,error=reader.interval_details(start,end,row["created_at"],child_effort,accepted_roots)
                except (OSError,TypeError,ValueError):
                    # An unavailable worker must not erase the proven parent
                    # or stop other readable workers from being included.
                    aggregate=by_model=None
                    default["quota_estimate_error"]="family_usage_incomplete:worker_unavailable"
                    if row["created_at"]>=start:active_family_count+=1
                    continue
                if value is None:
                    aggregate=None;default["quota_estimate_error"]="family_usage_incomplete:"+str(error)
                    observed=reader.lower_bound(start,end,accepted_roots);lower={k:lower[k]+observed[k] for k in FIELDS};by_model=None
                    if observed["total_tokens"] or row["created_at"]>=start:active_family_count+=1
                    continue
                lower={k:lower[k]+value[k] for k in FIELDS}
                if aggregate is not None:aggregate={k:aggregate[k]+value[k] for k in FIELDS}
                if by_model is not None and child_models is not None:merge_models(by_model,child_models)
                else:by_model=None
                if by_effort is not None:merge_models(by_effort,child_effort)
                if value["total_tokens"]:active_family_count+=1
            default["task_usage"]=aggregate
            default["task_usage_complete"]=aggregate is not None
            default["task_usage_lower_bound"]=lower if any(lower.values()) or aggregate is not None else None
            default["task_usage_by_model"]=by_model if aggregate is not None else None
            default["task_usage_by_effort_model"]=by_effort if aggregate is not None else None
            default["subagent_count"]=active_family_count
            if aggregate is None:default["quota_estimate_error"]=default["quota_estimate_error"] or "root_usage_unknown"
            elif not personal_enabled:default["quota_estimate_error"]="personal_calibration_disabled_for_low_overhead"
            elif len(candidates)>MAX_CANDIDATES:default["quota_estimate_error"]="too_many_local_threads_for_bounded_estimate"
            elif roots is None:default["quota_estimate_error"]="root_metadata_missing"
            else:
                root_reader=self.file(dict(roots),start);baseline,latest,sample_end=root_reader.limits(start,end)
                family_ids={root}|{r["id"] for r in family};family_weight=local_weight=0.0
                if not baseline or not latest:default["quota_estimate_error"]="quota_baseline_unavailable"
                else:
                    # Do not scan unrelated chats when the account meter cannot
                    # produce a usable delta. The empirical prior can still run.
                    _, meter_error = allocation(baseline, latest, 1, 1)
                    default["quota_estimate_error"] = meter_error
                    deadline = time.monotonic() + .5
                    for row in candidates if meter_error is None else ():
                        if time.monotonic() >= deadline:
                            default["quota_estimate_error"] = "personal_calibration_time_budget"
                            break
                        value,interval_models,error=self.file(row,start).interval_details(start,sample_end,row["created_at"])
                        if value is None:default["quota_estimate_error"]="local_usage_incomplete:"+str(error);break
                        if not value["total_tokens"]:continue
                        if not interval_models or any(model_id(m) not in STANDARD_RATES and u["total_tokens"] for m,u in interval_models.items()):default["quota_estimate_error"]="mixed_or_unsupported_model";break
                        amount=standard_units(interval_models)
                        if amount is None:default["quota_estimate_error"]="invalid_usage_categories";break
                        local_weight+=amount
                        if row["id"] in family_ids:family_weight+=amount
                    if default["quota_estimate_error"] is None:
                        estimate,error=allocation(baseline,latest,family_weight,local_weight)
                        default.update(quota_estimate_percent=estimate,quota_estimate_error=error,
                                       quota_estimate_account_delta=latest["used_percent"]-baseline["used_percent"],
                                       quota_estimate_local_share=family_weight/local_weight if local_weight else None,
                                       quota_estimate_interval_end=dt.datetime.fromtimestamp(sample_end,dt.timezone.utc).isoformat())
        except (OSError,sqlite3.Error,ValueError,TypeError,KeyError) as exc:default["quota_estimate_error"]="estimate_unavailable:"+type(exc).__name__
        default=self.prior(default,response.get("model"))
        quota_indicators(default)
        self.result_cache[key]=(time.monotonic(),default,counts(response.get("turn_usage")),model_counts(response.get("turn_usage_by_model")),counts(response.get("turn_usage_lower_bound")) or counts(response.get("turn_usage")),model_counts(response.get("turn_usage_by_effort_model")))
        while len(self.result_cache)>24:del self.result_cache[next(iter(self.result_cache))]
        return default
