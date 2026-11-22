"""Tests of the search records (bin/rsearch-search), the search specification and the configuration (rsearch_lib),
together with the real gate (bin/okr-check). No model, no session, no network.

Run:  python3.12 -B tests/test_search.py
Every test works in a new directory under the system temp dir. Nothing is cleaned up.
"""
import importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile, time, unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.realpath(os.path.join(HERE, "..", "bin"))
CLI = os.path.join(BIN, "rsearch-search")
OKR = os.path.join(BIN, "okr-check")
BASE = os.environ.get("SEARCH_TEST_ROOT") or tempfile.mkdtemp(prefix="rssearch-tests-")
os.makedirs(BASE, exist_ok=True)
sys.path.insert(0, BIN)
import rsearch_io as io  # noqa: E402
import rsearch_lib as lib  # noqa: E402
from rsearch_scores import score_fields, score_summary  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("rsearch_search", CLI)
search = importlib.util.module_from_spec(importlib.util.spec_from_loader("rsearch_search", _loader))
_loader.exec_module(search)

SPEC = """objective:
  maximize: validation_score
  constraints: [fixed evaluation data]
search_space:
  data_pipeline: [baseline, dedup]
  training: [adamw, sgd]
"""
GOAL = """# OKR

## Objective
Raise the score and keep the guard.

## KR1 score
- check: `python3.12 "$OKR_DIR/score.py"`
- target: >= 80

## KR2 guard
- check: `test -f guard.txt`

## Rules
- budget: 2h
- review: 1
"""
SCORE = 'print(open("score.txt").read().strip())\n'


class Case(unittest.TestCase):
    def setUp(self):
        self.top = tempfile.mkdtemp(prefix=self._testMethodName[:40] + "-", dir=BASE)
        self.root = os.path.join(self.top, "project")
        os.makedirs(self.root)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("RSEARCH_")}
        self.env["RSEARCH_CONFIG"] = self.put("config.yaml", self.read("config.yaml", base=os.path.dirname(BIN)).replace(
            "~/.rsearch-trash", os.path.join(self.top, "trash")), base=self.top)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- helpers

    def put(self, rel, text, base=None):
        path = os.path.join(base or self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def read(self, rel, base=None):
        with open(os.path.join(base or self.root, rel), encoding="utf-8") as f:
            return f.read()

    def sh(self, program, *args, **env):
        p = subprocess.run([sys.executable, "-B", program] + [str(a) for a in args], cwd=self.top, timeout=120,
                           env=dict(os.environ, **env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        return p.returncode, p.stdout, p.stderr

    def cli(self, *args, **env):
        code, out, err = self.sh(CLI, *args, **env)
        try:
            return code, json.loads(out), err
        except ValueError:
            return code, out, err

    def ok(self, *args, **env):
        code, data, err = self.cli(*args, **env)
        self.assertEqual(code, 0, err)
        return data

    def goal(self, spec=SPEC):
        """A locked project with a search specification. The project itself scores 50."""
        self.assertEqual(self.sh(CLI, "init", self.root)[0], 0)
        self.put(".rsearch/OKR.md", GOAL)
        self.put(".rsearch/okr/score.py", SCORE)
        if spec is not None:
            self.put(".rsearch/search.yaml", spec)
        else:
            os.rename(os.path.join(self.root, ".rsearch", "search.yaml"), os.path.join(self.top, "unused-search.yaml"))
        self.put("score.txt", "50\n")
        self.put("guard.txt", "kept\n")
        code, out, err = self.sh(OKR, "lock", self.root)
        self.assertEqual(code, 0, out + err)
        return lib.gate(self.root)[0]

    def copy(self, name, score, guard=True, where=None):
        path = os.path.join(where or lib.copies_dir(self.root), name)
        self.put("score.txt", "%s\n" % score, base=path)
        if guard:
            self.put("guard.txt", "kept\n", base=path)
        return path

    def plan(self, *candidates):
        return self.put("plan.json", json.dumps(list(candidates)), base=self.top)

    # ------------------------------------------------------------------------------- project files and the spec

    def test_init_creates_what_is_missing_and_changes_nothing_that_exists(self):
        first = self.ok("init", self.root, "--objective", "Raise the eval\nscore")
        control = os.path.join(self.root, ".rsearch")
        self.assertEqual(sorted(os.path.relpath(p, control) for p in first["created"]), [".gitignore", "OKR.md", "search.yaml"])
        self.assertIn("## Objective\nRaise the eval score\n", self.read(".rsearch/OKR.md"))
        self.assertIn('description: "Raise the eval score"', self.read(".rsearch/search.yaml"))
        self.assertTrue(os.path.isdir(os.path.join(control, "okr")))
        self.assertFalse(os.path.exists(os.path.join(control, "config.yaml")))     # a project inherits; it copies no defaults
        before = {n: self.read(os.path.join(".rsearch", n)) for n in ("OKR.md", "search.yaml")}
        again = self.ok("init", self.root, "--objective", "another")
        self.assertEqual(again["created"], [])
        self.assertEqual({n: self.read(os.path.join(".rsearch", n)) for n in before}, before)
        # the templates are not a goal: neither can be locked before it is filled
        code, out, err = self.sh(OKR, "lock", self.root)
        self.assertNotEqual(code, 0)
        self.assertIn("KR1: target", err)
        self.put(".rsearch/OKR.md", GOAL)
        self.put(".rsearch/okr/score.py", SCORE)
        code, out, err = self.sh(OKR, "lock", self.root)
        self.assertNotEqual(code, 0)
        self.assertIn("maximize / minimize", err)
        self.assertIsNone(lib.gate(self.root)[0])

    def test_a_project_with_a_root_level_goal_keeps_its_layout(self):
        self.put("OKR.md", GOAL)
        result = self.ok("init", self.root)
        self.assertTrue(result["older_layout"])
        self.assertEqual(lib.metadata_dir(self.root), os.path.realpath(self.root))
        self.assertFalse(os.path.exists(os.path.join(self.root, ".rsearch", "OKR.md")))
        self.assertEqual(lib.state_home(self.root), os.path.realpath(os.path.expanduser("~/.rsearch")))

    def test_the_search_specification(self):
        spec = lib.validate_spec(json.loads(json.dumps({
            "objective": {"minimize": " latency  ms ", "constraints": ["accuracy >= 0.9", 3]},
            "search_space": {"cache": ["off", "lru", 128], "threads": [1, 2]}})))
        self.assertEqual(spec, {"objective": {"description": "", "minimize": "latency ms", "constraints": ["accuracy >= 0.9", "3"]},
                                "search_space": {"cache": ["off", "lru", "128"], "threads": ["1", "2"]},
                                "evaluation": {"primary_kr": "KR1"}, "maintenance": {"every_batches": 5}})
        self.assertEqual(lib.validate_spec(spec), spec)                 # what is frozen reads back as itself
        good = {"objective": {"maximize": "score"}, "search_space": {"a": ["x"]}}
        for change, message in (
                ({"objective": {"maximize": "a", "minimize": "b"}}, "exactly one"), ({"objective": {}}, "exactly one"),
                ({"search_space": {}}, "at least one dimension"), ({"search_space": {"a": []}}, "at least one option"),
                ({"search_space": {"a": ["x", "x"]}}, "repeated"), ({"search_space": {"a": [{"x": 1}]}}, "plain values"),
                ({"evaluation": {"primary_kr": "score"}}, "KR name"), ({"evaluation": {"primary_kr": "KR9"}}, "not a KR of the goal"),
                ({"maintenance": {"every_batches": -1}}, "whole number"), ({"objective": "text"}, "must be a mapping")):
            with self.assertRaises(lib.SpecError) as caught:
                lib.validate_spec(dict(good, **change), ["KR1", "KR2"])
            self.assertIn(message, str(caught.exception))
        self.assertEqual(lib.validate_spec(dict(good, maintenance={"enabled": False}))["maintenance"]["every_batches"], 0)
        self.put("both/search.yaml", SPEC)
        self.put("both/search.json", "{}")
        with self.assertRaises(lib.SpecError):
            lib.load_spec(os.path.join(self.root, "both"))
        self.assertIsNone(lib.load_spec(self.top))
        self.put("broken/search.yaml", "objective: [unclosed\n")
        with self.assertRaises(lib.SpecError):
            lib.load_spec(os.path.join(self.root, "broken"))

    def test_lock_freezes_the_specification_with_the_goal(self):
        gate = self.goal()
        frozen = lib.load_spec(gate)
        self.assertEqual(frozen["objective"]["maximize"], "validation_score")
        self.assertTrue(os.path.isfile(os.path.join(gate, "search.json")))
        self.assertEqual(self.read(".rsearch/search.yaml"), SPEC)       # the project's file was equal: it is not rewritten
        self.put(".rsearch/search.yaml", SPEC.replace("validation_score", "an edit after the lock"))
        self.assertEqual(lib.load_spec(lib.gate(self.root)[0]), frozen)
        # the next version is edited in the draft; the lock keeps the project's copy equal to it
        draft = self.sh(OKR, "draft", self.root)[1].strip()
        data = json.loads(self.read("search.json", base=draft))
        data["search_space"]["training"].append("lion")
        self.put("search.json", json.dumps(data), base=draft)
        code, out, err = self.sh(OKR, "try", self.root)
        self.assertIn("the search specification changed", out)
        code, out, err = self.sh(OKR, "lock", self.root, RSEARCH_ROLE="advisor")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(lib.gate(self.root)[1], 2)
        self.assertEqual(lib.load_spec(lib.gate(self.root)[0])["search_space"]["training"], ["adamw", "sgd", "lion"])
        self.assertEqual(lib.load_spec(os.path.join(self.root, ".rsearch")), lib.load_spec(lib.gate(self.root)[0]))
        # a specification that names a KR which the goal does not have is refused, and nothing changes
        data["evaluation"] = {"primary_kr": "KR7"}
        self.put("search.json", json.dumps(data), base=draft)
        code, out, err = self.sh(OKR, "lock", self.root)
        self.assertNotEqual(code, 0)
        self.assertIn("KR7", err)
        self.assertEqual(lib.gate(self.root)[1], 2)
        # the working session cannot lock at all
        self.assertNotEqual(self.sh(OKR, "lock", self.root, RSEARCH_ROLE="worker")[0], 0)

    def test_the_start_hook_gives_the_specification_and_the_lessons(self):
        self.goal()
        self.ok("lesson", self.root, "--title", "dedup before sampling", "--rule", "dedup first, then sample", "--kind", "success", "--evidence", "b-1")
        p = subprocess.run([sys.executable, "-B", OKR, "hook", "start", "--dir", self.root], input="{}", timeout=60,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        text = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        for phrase in ("validation_score", "data_pipeline", "dedup before sampling", "STATUS.md"):
            self.assertIn(phrase, text)

    # ------------------------------------------------------------------------------- advice, batches, candidates

    def test_advice_versions_and_who_can_publish(self):
        self.goal()
        first = self.ok("advice", self.root, "--file", self.put("a.md", "Try dedup first.", base=self.top), "--summary", "dedup")
        again = self.ok("advice", self.root, "--file", os.path.join(self.top, "a.md"), "--summary", "another summary")
        self.assertEqual((first["id"], again["summary"]), (again["id"], "dedup"))     # the same text is the same version
        second = self.ok("advice", self.root, "--file", self.put("b.md", "Change the optimizer.", base=self.top))
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self.read(".rsearch/ADVISOR.md"), "Change the optimizer.")
        self.assertEqual(search.latest_advice(self.root)["id"], second["id"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, ".rsearch", "advice"))),
                         sorted([first["id"] + ".json", second["id"] + ".json", "latest.json"]))
        code, out, err = self.cli("advice", self.root, "--file", os.path.join(self.top, "a.md"), RSEARCH_ROLE="worker")
        self.assertEqual(code, 1)
        self.assertIn("working session cannot publish", err)
        self.assertEqual(search.latest_advice(self.root)["id"], second["id"])

    def test_a_batch_keeps_the_advice_the_specification_and_the_locked_version_of_its_moment(self):
        gate = self.goal()
        code, out, err = self.cli("batch", self.root, "--hypothesis", "h", "--decision", "adopted")
        self.assertEqual(code, 1)
        self.assertIn("none was published", err)
        first = self.ok("advice", self.root, "--file", self.put("a.md", "Try dedup first.", base=self.top), "--summary", "dedup")
        one = self.ok("batch", self.root, "--hypothesis", "dedup raises the score", "--decision", "adopted", "--rationale", "as advised")["batch"]
        self.assertEqual((one["advice_id"], one["advice_decision"], one["gate_version"], one["gate"]), (first["id"], "adopted", 1, gate))
        self.assertEqual(one["advice"]["text"], "Try dedup first.")
        self.assertTrue(one["search_spec"]["frozen"])
        self.assertEqual(search.spec_of(one["search_spec"])["search_space"]["training"], ["adamw", "sgd"])
        second = self.ok("advice", self.root, "--file", self.put("b.md", "Change the optimizer.", base=self.top))
        result = self.ok("score", self.root, self.copy("dedup-a", 76), "--batch", one["id"], "--candidate", "dedup-a")
        self.assertEqual(result["advice_id"], first["id"])               # advice that came later is for the next batch
        self.assertEqual(search.get_batch(self.root, one["id"])["advice_id"], first["id"])
        two = self.ok("batch", self.root, "--hypothesis", "optimizer", "--decision", "partial", "--rationale", "only compare sgd")["batch"]
        self.assertEqual((two["advice_id"], two["advice_decision"]), (second["id"], "partial"))

    def test_candidates_are_registered_before_work_and_what_has_no_score_is_named(self):
        self.goal()
        a, b, c = self.copy("a", 76), self.copy("b", 60), os.path.join(lib.copies_dir(self.root), "never-built")
        plan = self.plan({"id": "a", "copy": a, "hypothesis": "dedup", "parameters": {"data_pipeline": "dedup", "training": "adamw"}},
                         {"id": "b", "copy": b, "parameters": {"data_pipeline": "baseline", "training": ["sgd", "lion"]}},
                         {"copy": c})
        opened = self.ok("batch", self.root, "--hypothesis", "first batch", "--decision", "none", "--candidates", plan)
        batch = opened["id"]
        self.assertEqual([x["id"] for x in opened["candidates"]][:2], ["a", "b"])
        self.assertEqual({x["batch_id"] for x in opened["candidates"]}, {batch})
        unnamed = opened["candidates"][2]["id"]
        for name, path in (("a", a), ("b", b)):
            result = self.ok("score", self.root, path, "--batch", batch, "--candidate", name)
            self.assertEqual((result["status"], result["gate_version"], result["total"]), ("completed", 1, 2))
        context = self.ok("context", self.root)
        self.assertEqual(context["coverage"], {"data_pipeline": {"baseline": 1, "dedup": 1},
                                               "training": {"adamw": 1, "sgd": 1, "(other)": 1}})
        self.assertEqual(context["search_spec"]["objective"]["maximize"], "validation_score")
        self.assertEqual((context["candidate_count"], context["batches"][0]["unscored"]), (3, [unnamed]))
        self.assertEqual(context["copies_dir"], lib.copies_dir(self.root))
        closed = self.ok("batch-complete", self.root, batch)
        self.assertEqual((closed["batch"]["status"], closed["batch"]["unscored_candidates"]), ("completed", [unnamed]))
        self.assertEqual(closed["maintenance"], {"due": False, "batches_since_last": 1, "every_batches": 5})
        self.assertEqual(self.ok("batch-complete", self.root, batch)["batch"]["completed_at"], closed["batch"]["completed_at"])
        code, out, err = self.cli("score", self.root, a, "--batch", batch, "--candidate", "a")
        self.assertEqual(code, 1)
        self.assertIn("open a new batch", err)

    def test_a_bad_plan_opens_no_batch(self):
        self.goal()
        self.ok("score", self.root, self.copy("x", 70), "--candidate", "taken")
        batches = len(os.listdir(os.path.join(self.root, ".rsearch", "batches")))
        records = lib.record_dir(self.root, "candidates")
        os.symlink("missing-target", os.path.join(records, "dangling.json"))
        for plan in ([{"copy": self.copy("y", 1)}, {"copy": 3}], [{"copy": "/c", "id": "dangling"}], [{"copy": "/c", "id": "taken"}],
                     [{"copy": "/c", "id": "same"}, {"copy": "/d", "id": "same"}], [{"copy": "/c", "id": "../x"}], {"copy": "/c"}):
            code, out, err = self.cli("batch", self.root, "--hypothesis", "h", "--candidates", self.plan(*plan) if isinstance(plan, list)
                                      else self.put("plan.json", json.dumps(plan), base=self.top))
            self.assertEqual(code, 1, plan)
        self.assertEqual(len(os.listdir(os.path.join(self.root, ".rsearch", "batches"))), batches)

    def test_the_best_candidate_is_the_feasible_one_with_the_best_main_metric(self):
        self.goal()
        batch = self.ok("batch", self.root, "--hypothesis", "h", "--decision", "none")["id"]
        for name, score, guard in (("good", 76, True), ("later-and-worse", 60, True), ("high-but-breaks-the-guard", 99, False)):
            self.ok("score", self.root, self.copy(name, score, guard), "--batch", batch, "--candidate", name)
        listing = self.ok("candidates", self.root, "--json")
        self.assertEqual(len(listing["scopes"]), 1)
        best = listing["scopes"][0]["best"]
        self.assertEqual((best["candidate_id"], best["primary_kr"], best["primary_value"]), ("good", "KR1", 76.0))
        code, out, err = self.sh(CLI, "candidates", self.root, "--batch", batch)
        self.assertIn("good (1/2, KR1 = 76.0)", out)
        # to minimize, the smallest value of a feasible candidate wins
        spec = search.validate_spec({"objective": {"minimize": "m"}, "search_space": {"a": ["x"]}})
        low, high = ({"metrics": [{"id": "KR1", "value": v, "met": False}, {"id": "KR2", "value": "pass", "met": True}]} for v in ("3", "9"))
        self.assertGreater(search.rank(spec, low)[0], search.rank(spec, high)[0])
        # the guards come first also when the main check gave no number
        no_number = {"metrics": [{"id": "KR1", "value": "exit 1", "met": False}, {"id": "KR2", "value": "pass", "met": True}]}
        no_guard = {"metrics": [{"id": "KR1", "value": "1", "met": True}, {"id": "KR2", "value": "exit 1", "met": False}]}
        self.assertGreater(search.rank(spec, no_number)[0], search.rank(spec, no_guard)[0])

    def test_a_candidate_is_scored_with_the_version_of_its_batch(self):
        self.goal()
        old = self.ok("batch", self.root, "--hypothesis", "under version 1", "--decision", "none")["id"]
        draft = self.sh(OKR, "draft", self.root)[1].strip()
        self.put("okr/score.py", 'print(float(open("score.txt").read()) + 20)\n', base=draft)
        code, out, err = self.sh(OKR, "lock", self.root, "--force")
        self.assertEqual(code, 0, out + err)
        status = self.read(".rsearch/STATUS.md")
        copy = self.copy("c", 76)
        first = self.ok("score", self.root, copy, "--batch", old, "--candidate", "old-version")
        self.assertEqual((first["gate_version"], float(first["rows"][0]["value"])), (1, 76.0))
        new = self.ok("batch", self.root, "--hypothesis", "under version 2", "--decision", "none")["id"]
        second = self.ok("score", self.root, self.copy("d", 76), "--batch", new, "--candidate", "new-version")
        self.assertEqual((second["gate_version"], float(second["rows"][0]["value"])), (2, 96.0))
        self.assertEqual([s["gate_version"] for s in self.ok("candidates", self.root, "--json")["scopes"]], [1, 2])
        self.assertEqual(self.read(".rsearch/STATUS.md"), status)        # a score never changes the status of the project
        self.assertNotEqual(self.sh(OKR, "score", self.root, copy, "--json", "--gate-version", "3")[0], 0)

    def test_a_retry_is_a_new_evaluation_and_a_name_keeps_its_copy(self):
        self.goal()
        batch = self.ok("batch", self.root, "--hypothesis", "h", "--decision", "none")["id"]
        copy = self.copy("c", 70)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: search.evaluate(self.root, copy, batch, "c"), range(6)))
        self.assertEqual(len({r["id"] for r in results}), 6)
        self.assertEqual({r["status"] for r in results}, {"completed"})
        self.assertEqual(len(os.listdir(os.path.join(self.root, ".rsearch", "candidate-evidence", "c"))), 6)
        code, out, err = self.cli("score", self.root, self.copy("other", 1), "--batch", batch, "--candidate", "c")
        self.assertEqual(code, 1)
        self.assertIn("another copy needs another name", err)
        other = self.ok("batch", self.root, "--hypothesis", "h2", "--decision", "none")["id"]
        self.assertEqual(self.cli("candidate", self.root, copy, "--batch", other, "--candidate", "c")[0], 1)
        self.assertEqual(self.ok("candidate", self.root, copy, "--batch", other, "--candidate", "c2",
                                 "--parameters", '{"training": "sgd"}')["candidate"]["parameters"], {"training": "sgd"})

    def test_a_score_without_a_batch_gets_a_batch_of_its_own(self):
        self.goal()
        result = self.ok("score", self.root, self.copy("lone", 81), "--candidate", "latest")     # any safe name is a name
        batch = search.get_batch(self.root, result["batch_id"])
        self.assertEqual((batch["unbatched"], batch["advice_decision"], result["met"]), (True, "unreviewed", 2))
        self.assertEqual([c["id"] for c in self.ok("candidates", self.root, "--json")["candidates"]], ["latest"])

    def test_a_batch_needs_a_locked_goal(self):
        self.assertEqual(self.sh(CLI, "init", self.root)[0], 0)
        for args in (("batch", self.root, "--hypothesis", "h"), ("score", self.root, self.copy("c", 1))):
            code, out, err = self.cli(*args)
            self.assertEqual(code, 1)
            self.assertIn("nothing is locked", err)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".rsearch", "batches")))

    def test_the_same_plan_from_several_processes_opens_one_batch(self):
        self.goal()
        plan = self.plan({"id": "p1", "copy": self.copy("p1", 1)}, {"id": "p2", "copy": self.copy("p2", 1)})
        with ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(lambda _: self.cli("batch", self.root, "--hypothesis", "h", "--decision", "none",
                                                     "--candidates", plan)[0], range(4)))
        self.assertEqual(sorted(codes), [0, 1, 1, 1])
        batches = search.records(os.path.join(self.root, ".rsearch", "batches"))
        self.assertEqual(len(batches), 1)                          # the plans that lost left no empty batch behind
        self.assertEqual(self.ok("context", self.root)["batches"][0]["candidates"], 2)

    def test_the_checks_end_with_the_evaluation(self):
        self.assertEqual(self.sh(CLI, "init", self.root)[0], 0)
        self.put(".rsearch/OKR.md", "# OKR\n\n## KR1 slow\n- check: `sleep 2; touch late.txt; echo 1`\n- target: >= 9\n\n## Rules\n- budget: 2h\n")
        self.put(".rsearch/search.yaml", SPEC)
        self.assertEqual(self.sh(OKR, "lock", self.root)[0], 0)
        # the time limit: the check command is ended, it does not go on writing into the copy
        timed = self.copy("timed", 1)
        code, result, err = self.cli("score", self.root, timed, RSEARCH_EVALUATE_TIMEOUT="0.5")
        self.assertEqual((code, result["status"]), (1, "timeout"))
        # a signal for the score command (the session was stopped, the tool call timed out): the same
        ended = self.copy("ended", 1)
        p = subprocess.Popen([sys.executable, "-B", CLI, "score", self.root, ended, "--candidate", "ended"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        time.sleep(0.8)
        p.terminate()
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 143, out + err)
        record = json.loads(out)
        self.assertEqual(record["status"], "failed")
        self.assertIn("ended by signal 15", record["error"])
        self.assertEqual(search.read_json(record["record"])["status"], "failed")       # not "running" for ever
        time.sleep(2.5)
        for copy in (timed, ended):
            self.assertFalse(os.path.exists(os.path.join(copy, "late.txt")), copy)

    def test_try_judges_the_specification_as_lock_does(self):
        self.assertEqual(self.sh(CLI, "init", self.root)[0], 0)
        self.put(".rsearch/OKR.md", GOAL)
        self.put(".rsearch/okr/score.py", SCORE)
        self.put("score.txt", "50\n")
        self.put(".rsearch/search.yaml", SPEC.replace("maximize: validation_score", "maximize: a\n  minimize: b"))
        for command in ("try", "lock"):
            code, out, err = self.sh(OKR, command, self.root)
            self.assertNotEqual(code, 0, command)
            self.assertIn("exactly one of maximize / minimize", err)

    def test_the_clocks_get_back_only_the_time_since_the_last_sign_of_life(self):
        self.goal()
        path = os.path.join(lib.run_home(self.root), "state.json")
        state = search.read_json(path)
        now = time.time()
        state.update({"cycle_start": now - 10 * 3600, "alive_at": now - 8 * 3600, "clock_at": now - 9 * 3600})
        search.write_json(path, state)
        # a session wrote into its transcript until two hours ago: it was alive until then
        code, out, err = self.sh(OKR, "clock", self.root, "--alive-until", "%d" % (now - 2 * 3600))
        self.assertEqual(code, 0, out + err)
        self.assertAlmostEqual((now - search.read_json(path)["cycle_start"]) / 3600, 8, delta=0.02)   # 10 h - 2 h
        self.assertNotEqual(self.sh(OKR, "clock", self.root, RSEARCH_ROLE="advisor")[0], 0)

    def test_a_failed_evaluation_is_recorded_as_failed(self):
        self.goal()
        fake = self.put("fake-check", "#!%s\nimport json, os, sys, time\nmode = os.environ['MODE']\n"
                        "if mode == 'slow': time.sleep(30)\nif mode == 'crash': sys.stderr.write('exploded\\n'); sys.exit(7)\n"
                        "if mode == 'text': print('no json here')\n"
                        "if mode == 'other-version': print(json.dumps({'schema_version': 1, 'gate_version': 9, 'rows': []}))\n"
                        % sys.executable, base=self.top)
        os.chmod(fake, 0o755)
        copy = self.copy("c", 70)
        for mode, status, message in (("crash", "failed", "exploded"), ("text", "failed", "no result"),
                                      ("other-version", "failed", "the batch needs 1"), ("slow", "timeout", "did not end")):
            started = time.time()
            code, result, err = self.cli("score", self.root, copy, MODE=mode, RSEARCH_OKR_CHECK=fake, RSEARCH_EVALUATE_TIMEOUT="0.5")
            self.assertLess(time.time() - started, 15)
            self.assertEqual((code, result["status"], result["rows"], result["met"]), (1, status, [], None), mode)
            self.assertIn(message, result["error"])
            self.assertEqual(search.read_json(result["record"])["status"], status)
        batch = self.ok("batch", self.root, "--hypothesis", "h", "--decision", "none")["id"]
        code, result, err = self.cli("score", self.root, os.path.join(self.top, "no-such-copy"), "--batch", batch,
                                     "--candidate", "broken")
        self.assertEqual((code, result["status"]), (1, "failed"))
        listing = self.ok("candidates", self.root, "--json")
        self.assertEqual((len(listing["candidates"]), listing["scopes"]), (5, []))     # nothing failed counts as a result
        # a candidate whose evaluations all failed has no score: it is named, in the context and at the end of the batch
        self.assertEqual([b["unscored"] for b in self.ok("context", self.root)["batches"] if b["id"] == batch], [["broken"]])
        self.assertEqual(self.ok("batch-complete", self.root, batch)["batch"]["unscored_candidates"], ["broken"])

    def test_records_of_a_project_without_a_specification(self):
        self.goal(spec=None)
        batch = self.ok("batch", self.root, "--hypothesis", "h", "--decision", "none")["batch"]
        self.assertEqual((batch["search_spec"], batch["search_spec_hash"]), (None, None))
        for name, score in (("one-kr", 70), ("both-krs", 90)):
            self.ok("score", self.root, self.copy(name, score), "--batch", batch["id"], "--candidate", name)
        best = self.ok("candidates", self.root, "--json")["scopes"][0]["best"]
        self.assertEqual((best["candidate_id"], best["primary_kr"]), ("both-krs", None))    # then: the most KRs met
        context = self.ok("context", self.root)
        self.assertEqual((context["search_spec"], context["coverage"]), (None, None))
        self.assertEqual(context["scored_candidates"], 0)
        self.assertTrue(all(e["check_only"] and not e["score_valid"] for e in context["recent_results"]))
        # a file that someone puts into the project later is not what is locked
        self.put(".rsearch/search.yaml", SPEC)
        self.assertIsNone(self.ok("context", self.root)["search_spec"])
        self.assertIsNone(self.ok("batch", self.root, "--hypothesis", "h2", "--decision", "none")["batch"]["search_spec"])

    def test_only_a_single_measured_primary_counts(self):
        primary = {"evaluation": {"primary_kr": "KR2"}}
        guard = {"id": "KR1", "value": 99, "met": True}
        row = {"id": "KR2", "value": "-3.25", "target": ">= 2", "met": False}

        def fields(rows, **receipt):
            return score_fields(primary, {"status": "completed", "rows": [guard, *rows], **receipt})

        for raw in ("timeout", "exit 1", "closed", "no number", True, False, None, "NaN", "-inf", "1e400", {}):
            with self.subTest(raw=raw):
                self.assertIsNone(lib.finite_number(raw))
                self.assertFalse(fields([dict(row, value=raw)])["score_valid"])
        self.assertIsNone(lib.finite_number(10**400))
        self.assertEqual(fields([row])["primary_value"], -3.25)
        self.assertEqual(fields([dict(row, value="0")])["primary_value"], 0.0)
        self.assertFalse(fields([])["score_valid"])
        self.assertFalse(fields([row, row])["score_valid"])
        for change in ({"status": "timeout"}, {"status": "running"}, {"exit_code": 7}):
            self.assertFalse(fields([row], **change)["score_valid"])
        for target, met in ((">= 2", True), ("", False), (None, "yes"), (None, 1)):
            self.assertFalse(fields([dict(row, value="pass", target=target, met=met)])["score_valid"])

    def test_a_failed_retry_does_not_erase_a_genuine_boolean_score(self):
        self.goal(SPEC + "evaluation:\n  primary_kr: KR2\n")
        copy = self.copy("trial", 0)
        result = self.ok("score", self.root, copy, "--candidate", "trial")
        self.assertEqual((result["primary_kr"], result["score_valid"], result["score_error"]), ("KR2", True, ""))
        self.assertIs(result["primary_value"], True)
        os.unlink(os.path.join(copy, "guard.txt"))
        code, retry, _ = self.cli("score", self.root, copy, "--candidate", "trial")
        self.assertEqual((code, retry["status"], retry["score_valid"], retry["primary_value"]), (1, "completed", False, None))
        self.assertIn("exit 1", retry["score_error"])
        listing = self.ok("candidates", self.root, "--json")
        self.assertEqual((listing["scored_candidates"], listing["scopes"][0]["evaluations"]), (1, 1))
        self.assertEqual(score_summary(self.root), {"scored_candidates": 1})
        self.assertEqual(self.ok("batch-complete", self.root, result["batch_id"])["batch"]["unscored_candidates"], [])

    def test_old_receipts_use_their_batch_spec_and_are_not_rewritten(self):
        self.goal()
        batch = self.ok("batch", self.root, "--hypothesis", "original primary")["batch"]
        saved = {}
        for name, value, version in (("measured", "0", 1), ("closed", "closed", 1), ("wrong-version", 100, 2)):
            search.register(self.root, self.copy(name, 0), batch["id"], name)
            receipt = {"id": "old", "status": "completed", "exit_code": 0, "gate_version": version,
                       "rows": [{"id": "KR1", "value": value, "met": value == "closed"},
                                {"id": "KR2", "value": "pass", "met": True}]}
            path = self.put(".rsearch/candidate-evidence/%s/old.json" % name, json.dumps(receipt))
            saved[path] = self.read(path)
        batch.update(status="completed", completed_at="2024-01-01", unscored_candidates=[], unfinished_evaluations=["at-close"])
        path = self.put(".rsearch/batches/%s.json" % batch["id"], json.dumps(batch))
        saved[path] = self.read(path)
        draft = self.sh(OKR, "draft", self.root)[1].strip()
        spec = json.loads(self.read("search.json", base=draft))
        spec["evaluation"]["primary_kr"] = "KR2"
        self.put("search.json", json.dumps(spec), base=draft)
        self.assertEqual(self.sh(OKR, "lock", self.root)[0], 0)

        ctx = self.ok("context", self.root)
        self.assertEqual((ctx["gate_version"], ctx["scored_candidates"], ctx["search_spec"]["evaluation"]["primary_kr"]), (2, 1, "KR2"))
        scope, = ctx["scopes"]
        self.assertEqual((scope["gate_version"], scope["best"]["primary_kr"], scope["best"]["primary_value"]), (1, "KR1", 0))
        projected = self.ok("batch-complete", self.root, batch["id"])["batch"]
        self.assertEqual(set(projected["unscored_candidates"]), {"closed", "wrong-version"})
        self.assertEqual((projected["completed_at"], projected["unfinished_evaluations"]), ("2024-01-01", ["at-close"]))
        self.assertEqual(score_summary(self.root)["scored_candidates"], 1)
        self.assertEqual({path: self.read(path) for path in saved}, saved)

    def test_ids_cannot_leave_the_record_directories(self):
        self.goal()
        for args in (("batch-complete", self.root, "../x"), ("score", self.root, self.copy("c", 1), "--candidate", "../../x"),
                     ("score", self.root, self.copy("c", 1), "--batch", "a/b"), ("candidates", self.root, "--batch", "..")):
            code, out, err = self.cli(*args)
            self.assertEqual(code, 1, args)
        self.assertFalse(os.path.exists(os.path.join(self.root, "x.json")))

    # ------------------------------------------------------------------------------ lessons, maintenance, trash

    def test_lessons_need_a_proof_and_the_same_lesson_is_one_record(self):
        self.goal()
        code, out, err = self.cli("lesson", self.root, "--title", "t", "--rule", "r", "--kind", "failure")
        self.assertEqual(code, 1)
        self.assertIn("--evidence", err)
        first = self.ok("lesson", self.root, "--title", "dedup before sampling", "--rule", "dedup first, then sample", "--kind", "success", "--evidence", "b-1/c-a")
        again = self.ok("lesson", self.root, "--title", " dedup before sampling ", "--rule", "dedup first, then sample", "--kind", "success",
                        "--evidence", "b-2/c-b", "--evidence", "b-1/c-a")
        self.assertEqual((first["is_new"], again["is_new"], again["id"]), (True, False, first["id"]))
        self.assertEqual((again["evidence"], again["observations"]), (["b-1/c-a", "b-2/c-b"], 2))
        self.ok("lesson", self.root, "--title", "learning rate too high diverges", "--rule", "lr must not exceed 1e-3", "--kind", "failure", "--evidence", "notes/x.md")
        text = self.read(".rsearch/LESSONS.md")
        self.assertEqual(self.sh(CLI, "lessons", self.root)[1].strip(), text.strip())
        for phrase in ("## Failure notes (1)", "## Reusable practice (1)", "**dedup before sampling**: dedup first, then sample", "`b-2/c-b`", "seen 2 times"):
            self.assertIn(phrase, text)
        self.assertEqual(len([n for n in os.listdir(os.path.join(self.root, ".rsearch", "lessons")) if n.endswith(".json")]), 2)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i: search.add_lesson(self.root, "concurrency", "same rule", "failure", ["ref-%d" % i]), range(8)))
        record = [r for r in search.records(os.path.join(self.root, ".rsearch", "lessons")) if r["title"] == "concurrency"][0]
        self.assertEqual((record["observations"], len(record["evidence"])), (8, 8))

    def test_code_maintenance_is_due_after_every_n_batches(self):
        self.goal(SPEC + "maintenance:\n  every_batches: 2\n")
        due = []
        for i in range(3):
            batch = self.ok("batch", self.root, "--hypothesis", "h%d" % i, "--decision", "none")["id"]
            due.append(self.ok("batch-complete", self.root, batch)["maintenance"]["due"])
        self.assertEqual(due, [False, True, True])
        self.assertTrue(self.ok("context", self.root)["maintenance"]["due"])
        self.assertEqual(self.cli("maintenance-complete", self.root, "--note", " ")[0], 1)
        done = self.ok("maintenance-complete", self.root, "--note", "merged two duplicate loaders", "--evidence", "c-maint")
        self.assertEqual(done["maintenance"], {"due": False, "batches_since_last": 0, "every_batches": 2})
        self.assertEqual(json.loads(self.read(".rsearch/maintenance.json"))["history"][0]["note"], "merged two duplicate loaders")
        batch = self.ok("batch", self.root, "--hypothesis", "next", "--decision", "none")["id"]
        self.assertEqual(self.ok("batch-complete", self.root, batch)["maintenance"]["batches_since_last"], 1)

    def test_shared_io_reads_regular_files_and_publishes_only_complete_writes(self):
        path = self.put("snapshot", "old")
        pipe = os.path.join(self.root, "pipe")
        os.mkfifo(pipe)
        for special in (pipe, self.root, path + ".missing"):
            self.assertEqual(io.read_text(special), "")
        alias = os.path.join(self.root, "link")
        os.symlink(path, alias)
        io.write_text(alias, "é!", sync=True)
        self.assertEqual(io.read_text(alias, limit=1), "�")
        self.assertEqual((io.read_text(alias), self.read(path)), ("é!", "old"))
        with mock.patch.object(os, "fsync", side_effect=OSError("disk error")), self.assertRaises(OSError):
            io.write_text(path, "incomplete", sync=True)
        self.assertEqual(self.read(path), "old")
        self.assertFalse(any(name.endswith(".tmp") for name in os.listdir(self.root)))
        with self.assertRaises(FileExistsError):
            io.create_json(path, {"replacement": True})
        self.assertEqual(self.read(path), "old")

    def test_trash_config_is_absolute_and_cannot_resolve_back_into_the_project(self):
        alias = os.path.join(self.top, "link-to-project")
        os.symlink(self.root, alias)
        with mock.patch.dict(os.environ, HOME=self.top, RSEARCH_CONFIG=os.path.join(os.path.dirname(BIN), "config.yaml")):
            default = lib.load_config(self.root)["trash_dir"]
            self.assertEqual(default, os.path.join(self.top, ".rsearch-trash"))
            self.assertFalse(os.path.exists(default))
        for invalid in ("relative", self.root, os.path.join(alias, "subdir"), "bad\0path", 42):
            self.put(".rsearch/config.json", json.dumps({"trash_dir": invalid}))
            with self.subTest(value=invalid), self.assertRaises(lib.ConfigError):
                lib.load_config(self.root)
        self.assertFalse(os.path.exists(os.path.join(self.root, "subdir")))

    def test_linked_trash_destinations_cannot_redirect_a_move(self):
        source = self.put("scratch", "keep if refused")
        home = os.path.join(lib.load_config(self.root)["trash_dir"], "rsearch-" + lib.run_id(self.root))
        os.makedirs(home)
        day, manifest = os.path.join(home, time.strftime("%Y%m%d")), os.path.join(home, "manifest.jsonl")
        for path, target in ((day, self.root), (manifest, source)):
            os.symlink(target, path)
            self.assertEqual(self.cli("trash", self.root, source, "--reason", "cleanup")[0], 1)
            self.assertEqual(self.read(source), "keep if refused")
            os.unlink(path)

    def test_trash_moves_and_never_deletes(self):
        self.goal()
        batch = self.ok("batch", self.root, "--hypothesis", "h", "--decision", "none")["id"]
        copy = self.copy("c", 70)
        self.ok("score", self.root, copy, "--batch", batch, "--candidate", "c")
        self.put("tmp/junk.txt", "x")
        link = os.path.join(self.root, "link")
        os.symlink(os.path.join(self.root, "score.txt"), link)
        moved = self.ok("trash", self.root, "tmp", link, copy, "--reason", "this batch is done", "--evidence", "c", RSEARCH_ROLE="worker")
        home = os.path.join(self.top, "trash", "rsearch-" + lib.run_id(self.root))
        self.assertEqual(moved["trash_dir"], home)
        for item in moved["moved"]:
            self.assertFalse(os.path.lexists(item["from"]))
            self.assertTrue(os.path.lexists(item["to"]))
            self.assertEqual(os.path.dirname(os.path.dirname(item["to"])), home)        # <home>/<date>/<entry>
        self.assertTrue(os.path.isfile(os.path.join(moved["moved"][0]["to"], "junk.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "score.txt")))            # the link moved, not its target
        lines = [json.loads(x) for x in self.read(moved["manifest"]).splitlines()]
        self.assertEqual([(x["from"], x["reason"]) for x in lines], [(m["from"], "this batch is done") for m in moved["moved"]])
        self.assertEqual(len(self.ok("candidates", self.root, "--json")["candidates"]), 1)       # its records stay

    def test_trash_refuses_what_must_stay(self):
        self.goal()
        outside = self.put("outside.txt", "x", base=self.top)
        self.put(".git/HEAD", "ref: refs/heads/main\n")
        worktree = self.copy("wt", 1, where=self.root)
        self.put(".git", "gitdir: /somewhere\n", base=worktree)
        running = self.copy("busy", 1)
        candidate = search.register(self.root, running, None, "busy")[0]
        search.create_with_new_id(self.root, "candidate-evidence", "e", {"status": "running", "started_at": search.now()}, candidate["id"])
        search.register(self.root, running, None, "second-name-of-the-busy-copy")      # two names, one copy
        search.register(self.root, self.top, None, "the-parent-as-a-copy")
        for path, message in ((".rsearch/OKR.md", "goal or records"), (".rsearch", "goal or records"), (".git", "goal or records"),
                              (".", "goal or records"), (outside, "outside the project"), ("no-such-file", "does not exist"),
                              (worktree, "git worktree"), (running, "still running"), (self.top, "contains the project")):
            code, out, err = self.cli("trash", self.root, path, "--reason", "r")
            self.assertEqual(code, 1, path)
            self.assertIn(message, err)
        self.assertTrue(os.path.isdir(os.path.join(self.root, ".rsearch")))
        self.assertEqual(self.cli("trash", self.root, "score.txt", "--reason", " ")[0], 1)
        self.assertFalse(os.path.exists(os.path.join(self.top, "trash")))
        self.assertTrue(os.path.isfile(outside))


if __name__ == "__main__":
    print("test root:", BASE)
    unittest.main(verbosity=1)
