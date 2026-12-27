import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from quota_estimator import QuotaEstimator, Samples, effort_from_context, standard_units, forum_prior
from telemetry import Rollout
from test_quota_precision import u, token, context, start


class ModelCoverage(unittest.TestCase):
    def test_persistent_mixed_with_worker(self):
        reader = Rollout("unused")
        for ev in (start(1,"a"),context(2,"gpt-6.3-astra","persistent"),token(3,u(10))):
            reader.consume(ev)
        self.assertEqual(reader.turn_usage_by_effort_model, {"gpt-6.3-astra|persistent":u(10)})
        self.assertEqual(effort_from_context({"reasoning_effort":"extra-high"}),"xhigh")
        child = Samples("unused",0)
        child.parse(json.dumps(context(4,"gpt-6.1-terra","low")).encode())
        self.assertEqual(child.effort,"low")

    def test_standard_categories_and_known_aliases(self):
        for name,cost in {"gpt-6.2-sol-work":6.5,"GPT-6.2 Sol Work":6.5,
                          "GPT-6.3-Astra":26,"daybreak-blue":20,"daybreak-red":50,
                          "gpt-6-rosalind-research":35,"gpt-5.5-rosalind-research":17.5,
                          "gpt-5.5-rosalind-discovery":17.5,"gpt-image-2-text":13.75,
                          "gpt-image-2-image":29}.items():
            with self.subTest(model=name):
                self.assertEqual(standard_units({name:u(11,10,1)}),cost)

    def test_no_guessing_on_unknown_or_ambiguous_names(self):
        for name in ("gpt-image-2","gpt-reserve","codex-auto-review","gpt-6.3-astra-experimental"):
            self.assertIsNone(standard_units({name:u(20)}))

    def test_bad_calibration_does_not_discard_usage(self):
        model="gpt-6.2-sol"
        result=dict(task_usage=u(10),task_usage_by_model={model:u(10)},
                    task_usage_by_effort_model={model+"|persistent":u(10)})
        for bad in ([],None,42,"bad",{"source_url":False}):
            config=dict(enabled=True,plan="pro_100",pro100_reference=bad)
            self.assertIsNone(forum_prior(result,model,config).get("quota_estimate_percent"))
        with tempfile.TemporaryDirectory() as tmp:
            with patch("quota_estimator.__file__",str(Path(tmp)/"quota_estimator.py")):
                est=QuotaEstimator(tmp)
                for bad in (None,"[1]","{","null"):
                    if bad is not None:(Path(tmp)/"quota-calibration.json").write_text(bad)
                    self.assertFalse(est.personal_enabled())
                    value=est.prior(result,model)
                    self.assertEqual(value["effort_breakdown"]["persistent"]["total_tokens"],10)
                    self.assertIsNone(value.get("quota_estimate_percent"))

    def test_nonobject_worker_record_does_not_kill_counting(self):
        child=Samples("unused",0)
        self.assertIsNone(child.parse(b'["turn_context"]'))
        child.parse(json.dumps(start(1,"a")).encode())
        child.parse(json.dumps(context(2,"gpt-6-luna","high")).encode())
        stale=context(3,"gpt-6.3-astra","max")
        stale["payload"]["turn_id"]="old"
        child.parse(json.dumps(stale).encode())
        self.assertEqual(child.model,"gpt-6-luna")

    def test_worker_missing_keeps_parent_lower_bound(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db=sqlite3.connect(Path(tmp)/"state_5.sqlite")
            db.executescript("CREATE TABLE threads(id,rollout_path,model,created_at,updated_at);"
                             "CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id);"
                             "INSERT INTO thread_spawn_edges VALUES('a','b');")
            db.execute("INSERT INTO threads VALUES('b',?, 'gpt-6-luna',11,30)",(str(Path(tmp)/'absent.jsonl'),))
            db.commit()
            db.close()
            result=QuotaEstimator(tmp).enrich(dict(thread_id="a",turn_id="one",turn_usage=u(55),
                                                  started_at=10,completed_at=40))
            self.assertEqual(result["task_usage_lower_bound"],u(55))
            self.assertIsNone(result.get("quota_estimate_percent"))
            self.assertFalse(result["task_usage_complete"])
