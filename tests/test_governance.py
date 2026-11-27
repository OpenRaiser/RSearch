"""Three-branch + Main Agent architecture tests: config, unlocked search.yaml, governance rules, flower guard, spawn/retire."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

SKILL = Path(__file__).resolve().parents[1]
BIN = SKILL / "bin"
sys.path.insert(0, str(BIN))
from rsearch_health import watcher_live
from rsearch_lib import load_config, read_mapping, run_id

FAKE_CLI = """import json, pathlib, sys
p = pathlib.Path.cwd().parent
a = sys.argv[1:]
with (p/'calls').open('a') as f: print(json.dumps(a), file=f)
entries = json.loads((p/'entries').read_text())
if a == ['--', 'agents', '--json', '--all']:
    print(json.dumps(entries))
elif a[0] == '--bg':
    sid, name = a[2], a[a.index('--name')+1]
    pid = max((e.get('pid') or 100 for e in entries), default=100) + 1
    new = dict(kind='background', name=name, id=name, sessionId=sid,
               cwd=str(pathlib.Path.cwd()), state='working', pid=pid, startedAt=pid)
    entries = [e for e in entries if e['name'] != name] + [new]
    (p/'entries').write_text(json.dumps(entries))
elif a[:2] == ['--', 'stop']:
    target = a[2]
    for e in entries:
        if e.get('id') == target or e.get('sessionId') == target:
            e.pop('pid', None); e['state'] = 'stopped'; e['status'] = 'stopped'
    (p/'entries').write_text(json.dumps(entries))
elif a[:2] == ['--', 'send']:
    sys.exit('FULL: cross-session inbox unavailable')
else:
    sys.exit('unexpected: ' + repr(a))
"""


class FakeNativeProject(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "proj"
        self.root.mkdir()
        self.fake = self.tmp / "fake_cli.py"
        self.fake.write_text(FAKE_CLI)
        (self.tmp / "entries").write_text("[]")
        self.runtime = self.root / ".rsearch" / "runtime"
        self.addCleanup(self.stop_sampler)
        self.env = {
            "PATH": os.defpath,
            "HOME": str(self.tmp),
            "RSEARCH_LOGIN_ENV": "0",
            "RSEARCH_CLI": shlex.join([sys.executable, "-I", "-B", str(self.fake)]),
            "RSEARCH_PYTHON": sys.executable,
            "RSEARCH_REFRESH_WAIT": "0",
            "RSEARCH_POLL": ".10",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def wait_for(self, ready, message):
        end = time.monotonic() + 5
        while not ready():
            self.assertLess(time.monotonic(), end, message)
            time.sleep(.025)

    def stop_sampler(self):
        if (self.runtime / "watchdog.lock").exists():
            (self.runtime / "PAUSED").touch()
            self.wait_for(lambda: not watcher_live(self.runtime), "fixture watchdog did not exit")

    def actor_env(self, role):
        if role is None:
            return {"CLAUDE_CODE_SESSION_ID": "main-window-id"}
        env = {"RSEARCH_ROLE": role, "RSEARCH_DIR": str(self.root.resolve()), "RSEARCH_RUN": run_id(self.root)}
        manifest = self.runtime / "sessions.json"
        if manifest.exists():
            record = json.loads(manifest.read_text())["roles"].get(role)
            if record:
                env["CLAUDE_CODE_SESSION_ID"] = record["session_id"]
        return env

    def run_bin(self, cmd, *args, rc=0, role=None, stdin="", extra_env=None):
        env = {**self.env, **self.actor_env(role), **(extra_env or {})}
        res = subprocess.run([sys.executable, "-B", str(BIN / cmd), *map(str, args)],
                             cwd=self.root, env=env, input=stdin, text=True, capture_output=True, timeout=15)
        msg = f"{cmd} {args}\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        if rc == "rejected":  # The work CLI does not prescribe a specific refusal exit code.
            self.assertGreater(res.returncode, 0, msg)
        else:
            self.assertEqual(res.returncode, rc, msg)
        return res

    def init_and_lock(self):
        self.run_bin("rsearch-search", "init", self.root, "--objective", "Optimize validation score")
        okr = self.root / ".rsearch" / "OKR.md"
        okr.write_text(
            "# OKR\n\n## Objective\nReach >= 80.\n\n"
            "## KR1 dev score\n- check: `echo 50`\n- target: >= 80\n\n"
            "## 规则\n- review: 2\n- stall: 3\n- patience: 6h\n",
            encoding="utf-8",
        )
        self.run_bin("okr-check", "lock", self.root)


class ThreeBranchGovernance(FakeNativeProject):
    def test_default_config_models_and_overrides(self):
        cfg = load_config(self.root)
        # Deployment defaults live in config.yaml; overrides must merge, not replace sibling roles.
        shipped = read_mapping(str(SKILL / 'config.yaml'))
        for role in ('worker', 'advisor'):
            self.assertEqual(cfg[role], shipped[role])
        self.assertEqual(cfg['flower'], dict(shipped['flower'], model=cfg['worker']['model']))
        (self.root / ".rsearch").mkdir(exist_ok=True)
        (self.root / '.rsearch/config.yaml').write_text('worker:\n  model: gateway-worker\n')
        self.assertEqual(load_config(self.root)['flower']['model'], 'gateway-worker')
        (self.root / ".rsearch" / "config.yaml").write_text(
            "flower:\n  model: custom-flower\n  interval_minutes: 7\n", encoding="utf-8")
        over = load_config(self.root)
        self.assertEqual(over["flower"]["model"], "custom-flower")
        self.assertEqual(over["flower"]["interval_minutes"], 7)
        self.assertEqual(over["advisor"], cfg["advisor"])
        self.assertEqual(over["flower"]["effort"], cfg["flower"]["effort"])

    def test_search_yaml_unlocked_for_worker_autonomy(self):
        self.init_and_lock()
        # Worker expands search.yaml freely after OKR lock without re-locking.
        spec_path = self.root / ".rsearch" / "search.yaml"
        spec_path.write_text(
            "objective:\n  maximize: dev_score\n  description: test\n"
            "search_space:\n  recipe: [A, B, D, E]\n  scheduler: [pipeline_overlap]\n",
            encoding="utf-8",
        )
        ctx = json.loads(self.run_bin("rsearch-search", "context", self.root, role="worker").stdout)
        self.assertIn("scheduler", ctx["search_spec"]["search_space"])
        b1 = json.loads(self.run_bin("rsearch-search", "batch", self.root, "--hypothesis", "try overlap",
                                     "--decision", "none", role="worker").stdout)["batch"]
        self.assertFalse(b1["search_spec"]["frozen"])
        # Expand search.yaml again -> next batch records new spec hash.
        spec_path.write_text(
            "objective:\n  maximize: dev_score\n  description: test\n"
            "search_space:\n  recipe: [A, B, D, E, F]\n  scheduler: [pipeline_overlap]\n",
            encoding="utf-8",
        )
        b2 = json.loads(self.run_bin("rsearch-search", "batch", self.root, "--hypothesis", "add F",
                                     "--decision", "none", role="worker").stdout)["batch"]
        self.assertNotEqual(b1["search_spec_hash"], b2["search_spec_hash"])
        # Advisor can give binding review feedback, not administer the batch or clean its evidence.
        self.run_bin('rsearch-search', 'batch', self.root, '--hypothesis', 'advisor dispatch', role='advisor', rc=1)
        self.run_bin('rsearch-search', 'trash', self.root, 'owned', '--reason', 'review', role='advisor', rc=1)
        self.run_bin('rsearch-search', 'lessons', self.root, role='flower')
        self.assertFalse((self.root / '.rsearch' / 'LESSONS.md').exists())
        # Constitution remains protected: worker and flower cannot lock/accept.
        self.run_bin("okr-check", "lock", self.root, rc=4, role="worker")
        self.run_bin("okr-check", "lock", self.root, rc=1, role="flower")

    def test_spawn_retire_and_resource_single_writer(self):
        self.init_and_lock()
        go = json.loads(self.run_bin("rsearch-run", self.root, "--go", "--main-session", "main-win", "--json").stdout)
        self.assertEqual({s["role"] for s in go["started"]}, {"worker", "advisor", "flower"})
        # Starting a process is not an acknowledgement that its model has read the rules.
        self.assertFalse((self.root / '.rsearch/runtime/rule-ack/worker.json').exists())
        # The bound primary Worker spawns two specialists (infer with exclusive gpu-8, judge without GPU).
        sp1 = json.loads(self.run_bin("rsearch-run", self.root, "--spawn", "infer", "--scope", "8-GPU inference slot",
                                      "--resource", "gpu-8", "--json", role="worker").stdout)
        self.assertEqual(sp1["started"][0]["role"], "worker-infer")
        sp2 = json.loads(self.run_bin("rsearch-run", self.root, "--spawn", "judge", "--scope", "0-GPU DeepOps judge",
                                      "--json", role="worker").stdout)
        self.assertEqual(sp2["started"][0]["role"], "worker-judge")
        # Duplicate exclusive resource rejected while worker-infer is active.
        self.run_bin("rsearch-run", self.root, "--spawn", "infer2", "--scope", "steal gpu",
                     "--resource", "gpu-8", "--json", role="worker", rc=2)
        # Idempotent re-spawn with identical spec adopts without creating a second session.
        sp1_again = json.loads(self.run_bin("rsearch-run", self.root, "--spawn", "infer", "--scope", "8-GPU inference slot",
                                            "--resource", "gpu-8", "--json", role="worker").stdout)
        self.assertEqual(sp1_again["started"][0]["action"], "adopted")
        # Even registered Main cannot dispatch a fresh slug or retire an enrolled one.
        # A stale Worker with valid role/project/run but the wrong native session cannot either.
        entries = self.tmp / "entries"
        before = entries.read_bytes()
        for args in (("--spawn", "main-lane", "--scope", "a valid scope"), ("--retire", "infer")):
            for role, extra in ((None, {}), ("worker", {"CLAUDE_CODE_SESSION_ID": "previous-worker"})):
                with self.subTest(args=args, role=role):
                    self.run_bin("rsearch-run", self.root, *args, "--json", role=role, extra_env=extra, rc=2)
                    self.assertEqual(entries.read_bytes(), before)
        # Advisor and flower cannot spawn sub-workers.
        self.run_bin("rsearch-run", self.root, "--spawn", "rogue", "--scope", "x", "--json", role="advisor", rc=2)
        self.run_bin("rsearch-run", self.root, "--spawn", "rogue", "--scope", "x", "--json", role="flower", rc=2)
        # Retiring worker-infer stops it, releases gpu-8, does NOT pause project, allows another owner to claim gpu-8.
        ret = json.loads(self.run_bin("rsearch-run", self.root, "--retire", "infer", "--json", role="worker").stdout)
        self.assertEqual(ret["retired"], "worker-infer")
        self.assertFalse((self.root / ".rsearch" / "runtime" / "PAUSED").exists())
        sp3 = json.loads(self.run_bin("rsearch-run", self.root, "--spawn", "infer2", "--scope", "take over gpu-8",
                                      "--resource", "gpu-8", "--json", role="worker").stdout)
        self.assertEqual(sp3["started"][0]["role"], "worker-infer2")
        # Reusing a retired slug gets a new session + brief, never the previous assignment's context.
        respawn = json.loads(self.run_bin('rsearch-run', self.root, '--spawn', 'infer', '--scope', 'CPU prep',
                                          '--json', role='worker').stdout)['started'][0]
        self.assertEqual(respawn['action'], 'created')
        self.assertNotEqual(respawn['session_id'], sp1['started'][0]['session_id'])
        self.assertIn('CPU prep', (self.root / '.rsearch/runtime/brief-worker-infer.md').read_text())
        self.run_bin('rsearch-run', self.root, '--retire', 'infer', role='worker')
        # Sub-workers cannot publish advice or lock OKR, but can read context and record lessons.
        self.run_bin("rsearch-search", "context", self.root, role="worker-judge")
        self.run_bin("okr-check", "lock", self.root, role="worker-judge", rc=1)
        # Verify --stop cleanly stops all sessions including active sub-workers.
        stop = json.loads(self.run_bin("rsearch-run", self.root, "--stop", "--json").stdout)
        stopped_roles = {s["role"] for s in stop["stopped"]}
        self.assertEqual(stopped_roles, {"worker", "advisor", "flower", "worker-judge", "worker-infer2"})

    def test_legislative_proposal_hot_reload_and_verify_lifecycle(self):
        self.init_and_lock()
        self.run_bin("rsearch-run", self.root, "--go", "--main-session", "main-win", "--json")
        self.run_bin("rsearch-run", self.root, "--spawn", "infer", "--scope", "8-GPU slot",
                     "--resource", "gpu-8", "--json", role="worker")
        # Worker & advisor cannot submit proposals; Flower can.
        self.run_bin("rsearch-gov", "propose", self.root, "--target", "worker", "--title", "bad", "--body", "x",
                     role="worker", rc=1)
        self.run_bin("rsearch-gov", "propose", self.root, "--target", "worker", "--title", "bad", "--body", "x",
                     role="advisor", rc=1)
        prop = json.loads(self.run_bin(
            "rsearch-gov", "propose", self.root, "--target", "worker",
            "--title", "Scale down A immediately after inference",
            "--body", "A sat idle 52 min waiting for judge; release 8 GPU on infer.done.",
            "--json", role="flower",
        ).stdout)
        self.assertEqual(prop["id"], "P-001")
        self.assertEqual(prop["main_session"], "main-win")
        # Flower cannot apply its own proposal; Main Agent applies it.
        self.run_bin("rsearch-gov", "apply", self.root, "--target", "worker", "--proposal", "P-001",
                     "--summary", "stage handoff", "--append", "## 5. 立即释卡", role="flower", rc=1)
        applied = json.loads(self.run_bin(
            "rsearch-gov", "apply", self.root, "--target", "worker", "--proposal", "P-001",
            "--summary", "stage handoff on infer.done",
            "--append", "## 5. 推理落盘即缩容\n不等判分完成即释卡部署下一模型。", "--json",
        ).stdout)
        self.assertEqual(applied["version"], 2)
        # Both main worker and active sub-worker are notified; advisor is NOT disturbed!
        self.assertEqual(len(applied["notify_sessions"]), 2)
        self.assertTrue(any(s.endswith("-worker") for s in applied["notify_sessions"]))
        self.assertTrue(any(s.endswith("-worker-infer") for s in applied["notify_sessions"]))
        # Hot-reload Stop hook: worker-infer gets exit 2 until ack; advisor gets exit 0 (not targeted!).
        chk_sub = self.run_bin("okr-check", "hook", "rule-check", "--dir", self.root, role="worker-infer", rc=2)
        self.assertIn("rules/worker.md updated to v2", chk_sub.stderr)
        self.run_bin("okr-check", "hook", "rule-check", "--dir", self.root, role="advisor", rc=0)
        # Main worker Stop hook ALSO surfaces rule update even while waiting on background tasks.
        chk_main = self.run_bin("okr-check", "hook", "stop", "--dir", self.root, role="worker", rc=2,
                                stdin=json.dumps({"background_tasks": [{"type": "monitor", "name": "m", "status": "running"}]}))
        self.assertIn("rules/worker.md updated to v2", chk_main.stderr)
        # After ack, both clear cleanly without restarting any session.
        self.run_bin("rsearch-gov", "ack", self.root, role="worker-infer")
        self.run_bin("okr-check", "hook", "rule-check", "--dir", self.root, role="worker-infer", rc=0)
        self.run_bin("rsearch-gov", "ack", self.root, role="worker")
        # Flower verifies real outcome on next transition.
        ver = json.loads(self.run_bin(
            "rsearch-gov", "verify", self.root, "P-001", "--verdict", "effective",
            "--evidence", "B->D handoff gap dropped from 52m to 2m", "--json", role="flower",
        ).stdout)
        self.assertEqual(ver["status"], "verified")
        self.assertEqual(ver["verdict"], "effective")
        st = json.loads(self.run_bin("rsearch-run", self.root, "--status", "--json").stdout)
        self.assertEqual(st["governance"]["rules_version"], 2)
        self.assertEqual(st["governance"]["open_proposals"], [])

    def test_flower_guard_enforces_observability_and_separation_of_powers(self):
        self.init_and_lock()
        self.run_bin("rsearch-run", self.root, "--go", "--main-session", "main-win", "--json")

        def check_guard(tool, inp, rc):
            payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": str(self.root),
                                  "tool_name": tool, "tool_input": inp})
            return self.run_bin("rsearch-gov", "flower-guard", self.root, stdin=payload, rc=rc, role="flower")

        # Read-only tools & Bash inspection allowed.
        check_guard("Read", {"file_path": str(self.root / ".rsearch" / "STATUS.md")}, 0)
        check_guard("Bash", {"command": "nvidia-smi && ps aux | grep python"}, 0)
        check_guard("Bash", {"command": f"{BIN}/rsearch-run {self.root} --status --json"}, 0)
        check_guard("Bash", {"command": f"{BIN}/rsearch-gov propose {self.root} --target worker --title t --body b"}, 0)
        # Only FLOWER.md and proposal drafts are directly writable; formal decisions go through gov.
        check_guard("Write", {"file_path": str(self.root / ".rsearch" / "FLOWER.md"), "content": "ok"}, 0)
        check_guard("Write", {"file_path": str(self.root / ".rsearch" / "proposals" / "P-001.md"), "content": "no"}, 2)
        check_guard("Write", {"file_path": str(self.root / ".rsearch" / "proposals" / "drafts" / "handoff.md"), "content": "ok"}, 0)
        check_guard("Write", {"file_path": str(self.root / ".rsearch" / "rules" / "worker.md"), "content": "no"}, 2)
        check_guard("Edit", {"file_path": str(self.root / "train.py"), "old_string": "a", "new_string": "b"}, 2)
        # SendMessage allowed ONLY to Main Agent, denied directly to Worker or Advisor!
        check_guard("SendMessage", {"to": "main-win", "message": "P-001 ready"}, 0)
        from rsearch_lib import run_id
        rid = run_id(self.root)
        check_guard("SendMessage", {"to": f"rs-{rid}-worker", "message": "do B now"}, 2)
        check_guard("SendMessage", {"to": f"rs-{rid}-advisor", "message": "veto"}, 2)
        # Mutating Bash commands denied.
        check_guard("Bash", {"command": f"{BIN}/rsearch-gov apply {self.root} --target worker --summary s --append x"}, 2)
        check_guard("Bash", {"command": f"{BIN}/rsearch-run {self.root} --stop"}, 2)
        check_guard("Bash", {"command": f"{BIN}/okr-check lock {self.root}"}, 2)
        check_guard("Bash", {"command": "echo hacked > train.py"}, 2)


if __name__ == "__main__":
    unittest.main()
