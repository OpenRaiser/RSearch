"""Candidate scores from local, frozen OKR checks in temporary projects; no live sessions or services."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
from rsearch_scores import score_fields, score_summary

GOAL = """## Objective
Measure the candidate copy, independently of the project's training and evaluation lanes.
## KR1 training
- check: `test ! -f broken-guard && echo 90`
- target: >= 100
- signal: `echo 0`
## KR2 evaluation
- check: `test ! -f slow || exec sleep 20; cat measurement && test ! -f broken-check`
- timeout: 1
- signal: `echo 0`
"""


class CandidateScores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "project"
        self.meta = self.root / ".rsearch"
        self.meta.mkdir(parents=True)
        # Only the read-only, local session-list fixture exists, even for rsearch-run --status.
        native = self.tmp / "list-sessions"
        native.write_text('#!/bin/sh\n[ "$*" = "-- agents --json --all" ] || exit 9\necho "[]"\n')
        native.chmod(0o755)
        self.env = dict(PATH=os.defpath, HOME=tmp.name, PYTHONDONTWRITEBYTECODE="1", RSEARCH_CLI=str(native),
                        RSEARCH_PYTHON=sys.executable, RSEARCH_LOGIN_ENV="0")

    def cli(self, program, *args, rc=0, **env):
        p = subprocess.run([sys.executable, "-B", BIN / program, *map(str, args)], cwd=self.root,
                           env=dict(self.env, **env), stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=12)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout

    def search(self, command, *args, **kwargs):
        return json.loads(self.cli("rsearch-search", command, self.root, *args, **kwargs))

    def batch(self, boolean=False):
        (self.meta / "OKR.md").write_text(GOAL + ("" if boolean else "- target: >= 80\n"))
        spec = {"objective": {"maximize": "measurement"}, "search_space": {"method": ["a", "b"]},
                "evaluation": {"primary_kr": "KR2"}}
        (self.meta / "search.json").write_text(json.dumps(spec))
        self.cli("okr-check", "lock", self.root)
        self.batch_id = self.search("batch", "--hypothesis", "fixture")["id"]
        self.state, = (self.meta / "state" / "runs").glob("*/state.json")

    def change_primary(self, primary):
        path = self.meta / "search.json"
        spec = json.loads(path.read_text())
        spec["evaluation"]["primary_kr"] = primary
        path.write_text(json.dumps(spec))

    def copy(self, candidate):
        path = self.tmp / candidate
        path.mkdir(exist_ok=True)
        return path

    def score(self, candidate, measurement, rc=0, **env):
        path = self.copy(candidate)
        (path / "measurement").write_text(str(measurement) + "\n")
        return self.search("score", path, "--batch", self.batch_id, "--candidate", candidate, rc=rc, **env)

    def status(self):
        return json.loads(self.cli("rsearch-run", self.root, "--status", "--json"))

    def assert_counts(self, expected):
        self.assertEqual(score_summary(self.root)["scored_candidates"], expected)
        self.assertEqual(self.search("candidates", "--json")["scored_candidates"], expected)
        self.assertEqual(self.search("context")["scored_candidates"], expected)
        self.assertEqual(self.status()["scored_candidates"], expected)

    def test_real_measurements_retries_and_lane_inactivity(self):
        self.batch()
        state = json.loads(self.state.read_text())
        for lane in state["lanes"].values():
            lane["since"] = time.time() - 7200
        self.state.write_text(json.dumps(state))
        baseline = self.state.read_bytes()

        for raw, expected in (("-3.25", -3.25), ("0", 0.0)):
            receipt = self.score("trial", raw)
            self.assertTrue(receipt["score_valid"])
            self.assertEqual((receipt["primary_kr"], receipt["primary_value"], receipt["met"]), ("KR2", expected, 0))
            self.assertEqual(receipt["score_error"], "")
        self.score("trial", "oops", rc=1)    # a broken retry neither adds a candidate nor erases earlier observations
        self.assert_counts(1)
        listing = self.search("candidates", "--json")
        scope, = listing["scopes"]
        self.assertEqual(scope["evaluations"], 2)
        self.assertEqual(scope["best"]["primary_value"], 0)
        self.assertTrue(listing["candidates"][0]["scored"])
        self.assertEqual(self.search("batch-complete", self.batch_id)["batch"]["unscored_candidates"], [])
        self.assertEqual({a["kr"]: a["reason"] for a in self.status()["health"]["alerts"]},
                         {"KR1": "NO_OUTPUT", "KR2": "NO_OUTPUT"})
        self.assertEqual(self.state.read_bytes(), baseline)

    def test_completed_check_without_a_primary_observation_is_not_a_score(self):
        self.batch()
        for name, measurement, marker, value in (("bad", "junk", None, "no number"),
                                                  ("exit", "95", "broken-check", "exit 1"),
                                                  ("timeout", "95", "slow", "timeout")):
            with self.subTest(name=name):
                if marker:
                    (self.copy(name) / marker).touch()
                result = self.score(name, measurement, rc=1)
                self.assertEqual((result["status"], result["exit_code"]), ("completed", 0))
                self.assertEqual(result["rows"][0]["value"], "90")       # a numeric guard cannot stand in for KR2
                self.assertEqual(result["rows"][1]["value"], value)
                self.assertFalse(result["score_valid"])
                self.assertIsNone(result["primary_value"])
                self.assertIn(value, result["score_error"])
        self.assert_counts(0)
        ctx = self.search("context")
        self.assertEqual(ctx["scopes"], [])
        self.assertEqual(set(ctx["batches"][0]["unscored"]), {"bad", "exit", "timeout"})
        self.assertEqual(set(self.search("batch-complete", self.batch_id)["batch"]["unscored_candidates"]),
                         {"bad", "exit", "timeout"})

    def test_genuine_passing_boolean_primary(self):
        self.batch(boolean=True)
        result = self.score("passes", "anything")
        self.assertEqual(result["rows"][1]["value"], "pass")
        self.assertIs(result["primary_value"], True)
        (self.copy("fails") / "broken-check").touch()
        self.assertFalse(self.score("fails", "anything", rc=1)["score_valid"])
        self.assert_counts(1)
        self.assertEqual(self.search("context")["scopes"][0]["best"]["candidate_id"], "passes")

    def test_score_uses_batch_primary_after_a_new_lock(self):
        self.batch()
        self.change_primary("KR1")
        receipt = self.score("original-batch", "96.5")
        self.assertEqual((receipt["gate_version"], receipt["primary_kr"], receipt["primary_value"]), (1, "KR2", 96.5))
        self.assertTrue(receipt["rows"][1]["met"])
        self.assertEqual(self.search("candidates", "--json")["scopes"][0]["best"]["primary_value"], 96.5)

    def test_historical_receipts_and_closed_batches_are_projected_not_rewritten(self):
        self.batch()
        batch_path = self.meta / "batches" / (self.batch_id + ".json")
        batch = json.loads(batch_path.read_text())
        old = {}
        for name, val in (("legacy-score", "1.5"), ("legacy-empty", "exit 1")):
            self.search("candidate", self.copy(name), "--candidate", name, "--batch", self.batch_id)
            # Historical receipts had rows and process status, but no primary_kr/value/score_valid.
            ev = {"id": "old", "candidate_id": name, "batch_id": self.batch_id, "status": "completed", "exit_code": 0,
                  "gate_version": 1, "search_spec_hash": batch["search_spec_hash"], "met": 0, "total": 2,
                  "rows": [{"id": "KR1", "value": "90", "target": ">= 100", "met": False},
                           {"id": "KR2", "value": val, "target": ">= 80", "met": False}]}
            path = self.meta / "candidate-evidence" / name / "old.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(ev))
            old[path] = path.read_bytes()
        # Historically a completed process hid legacy-empty from this persisted list.
        batch.update(status="completed", completed_at="2024-01-01T00:00:00Z", unscored_candidates=[],
                     unfinished_evaluations=["in-flight-at-close"])
        batch_path.write_text(json.dumps(batch))
        old[batch_path] = batch_path.read_bytes()
        self.change_primary("KR1")
        self.assert_counts(1)
        ctx = self.search("context")
        self.assertEqual(ctx["search_spec"]["evaluation"]["primary_kr"], "KR1")
        best = ctx["scopes"][0]["best"]
        self.assertEqual((best["candidate_id"], best["primary_kr"], best["primary_value"]), ("legacy-score", "KR2", 1.5))
        self.assertEqual(ctx["batches"][0]["unscored"], ["legacy-empty"])
        projected = self.search("batch-complete", self.batch_id)["batch"]
        self.assertEqual(projected["unscored_candidates"], ["legacy-empty"])
        self.assertEqual(projected["unfinished_evaluations"], ["in-flight-at-close"])
        for path, content in old.items():
            self.assertEqual(path.read_bytes(), content)

    def test_reject_ambiguous_nonfinite_or_unexecuted_results(self):
        spec = {"evaluation": {"primary_kr": "KR2"}}
        primary = {"id": "KR2", "target": ">= 1", "value": "3", "met": True}
        good = {"status": "completed", "rows": [primary]}
        for v in ("NaN", "-inf", "1e400", "closed", True, False, "pass", None):
            with self.subTest(v=v):
                self.assertFalse(score_fields(spec, dict(good, rows=[dict(primary, value=v)]))["score_valid"])
        for changes in (dict(rows=[]), dict(rows=[primary, primary]), dict(status="timeout"), dict(status="running"),
                        dict(exit_code=1), dict(rows=[dict(primary, target="", value="pass", met=False)])):
            with self.subTest(changes=changes):
                self.assertFalse(score_fields(spec, dict(good, **changes))["score_valid"])
        self.assertFalse(score_fields(None, good)["score_valid"])  # do not invent a missing frozen primary


if __name__ == "__main__":
    unittest.main()
