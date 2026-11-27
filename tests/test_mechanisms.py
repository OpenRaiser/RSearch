"""Regression tests for all hardened rsearch mechanisms:
1. rsearch-gov apply --append path guard, --append-file, --file truncation protection + --replace, active_acks
2. Locked gate manifest integrity verification, read-only permissions, script syntax check, Worker write protection
3. Cross-cycle idle wakeup (cycle-aware dedup), status missing_required_roles & unretired_done_subworkers
4. Multi-arm/per-metric NO_OUTPUT advancement, waiting_on upstream, Advisor RECHECK_DUE non-hijack + --handback
5. Persistent daemon background task classification + verified work receipt visibility/stall defense
6. Continuous SLA Guards (GUARD_BREACH) + rsearch-run --summary [--json]
7. rsearch-work amend, cancel, idempotent external events & ack-event
"""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import rsearch_gov as gov
import rsearch_handoff as handoff
import rsearch_health as rhealth
import rsearch_lib as rlib
import rsearch_primary as primary


FAKE_CLI = """#!/usr/bin/env python3.12
import json, sys
from pathlib import Path

state = Path(__file__).with_name(".fake-cli.json")
def load():
    return json.loads(state.read_text()) if state.exists() else {"sessions": [], "seq": 0}
def save(d):
    state.write_text(json.dumps(d))

args = sys.argv[1:]
if "agents" in args:
    print(json.dumps(load()["sessions"]))
elif "stop" in args:
    nid = args[-1]
    d = load()
    for s in d["sessions"]:
        if s["id"] == nid:
            s["status"] = "stopped"
            s["pid"] = 0
    save(d)
elif "--bg" in args:
    d = load(); d["seq"] += 1
    name = args[args.index("--name") + 1] if "--name" in args else f"s-{d['seq']}"
    sid = (args[args.index("--session-id") + 1] if "--session-id" in args else
           args[args.index("--resume") + 1] if "--resume" in args else f"sid-{d['seq']}")
    d["sessions"] = [s for s in d["sessions"] if s.get("name") != name]
    d["sessions"].append({"id": f"nat-{d['seq']}", "name": name, "sessionId": sid,
                          "status": "idle", "pid": 10000 + d["seq"], "startedAt": 1700000000 + d["seq"]})
    save(d)
"""


class MechanismHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.meta = self.root / ".rsearch"
        (self.meta / "okr").mkdir(parents=True)
        (self.meta / "runtime").mkdir(parents=True)
        self.fake_state = self.root / ".fake-cli.json"
        self.fake_cli = self.root / "fake-cli"
        self.fake_cli.write_text(FAKE_CLI)
        self.fake_cli.chmod(0o755)
        self.addCleanup(self.tmp.cleanup)

    def env(self, *, role=None, sid=None, extra=None):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("RSEARCH_", "CLAUDE_CODE_", "CLAUDE_PID"))}
        e["RSEARCH_CLI"] = str(self.fake_cli)
        e["FAKE_STATE"] = str(self.fake_state)
        if role:
            e["RSEARCH_ROLE"] = role
            e["RSEARCH_DIR"] = str(self.root)
            e["RSEARCH_RUN"] = rlib.run_id(str(self.root))
        if sid:
            e["CLAUDE_CODE_SESSION_ID"] = sid
        if extra:
            e.update(extra)
        return e

    def run_bin(self, name, *args, role=None, sid=None, stdin_text=None, rc=0, extra=None):
        proc = subprocess.run(
            [sys.executable, "-B", str(BIN / name), *map(str, args)],
            cwd=str(self.root), env=self.env(role=role, sid=sid, extra=extra),
            input=stdin_text, text=True, capture_output=True,
        )
        if rc is not None:
            self.assertEqual(proc.returncode, rc, f"{name} {args}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc

    def write_basic_okr(self, text=None):
        (self.meta / "okr" / "score.py").write_text("import sys; print(open('score.txt').read().strip())\n")
        (self.root / "score.txt").write_text("10\n")
        (self.meta / "OKR.md").write_text(text or (
            "# OKR\n\n## Objective\nReach score >= 80.\n\n"
            "## KR1 Validation score\n- check: `python3.12 \"$OKR_DIR/score.py\"`\n- target: >= 80\n\n"
            "## 规则\n- stall: 3\n- patience: 6h\n- review: 2\n"
        ))

    def enroll_worker(self, sid="worker-sid-1"):
        manifest = {
            "version": 1, "root": str(self.root), "names": {},
            "roles": {
                "worker": {"role": "worker", "name": f"rs-{rlib.run_id(str(self.root))}-worker",
                           "session_id": sid, "state": "running"},
                "advisor": {"role": "advisor", "name": f"rs-{rlib.run_id(str(self.root))}-advisor",
                            "session_id": "adv-sid-1", "state": "idle"},
                "flower": {"role": "flower", "name": f"rs-{rlib.run_id(str(self.root))}-flower",
                           "session_id": "flw-sid-1", "state": "idle"},
            },
        }
        (self.meta / "runtime" / "sessions.json").write_text(json.dumps(manifest))
        return sid

    # 1. Governance apply safety & active_acks
    def test_gov_apply_guards_append_path_and_file_truncation(self):
        gov.init_rules(str(self.root))
        patch = self.root / "patch.md"
        patch.write_text("## 99. Extra Guardrail\n- Always verify raw receipt.\n")

        # Passing a file path to --append must be rejected.
        bad = self.run_bin("rsearch-gov", "apply", self.root, "--target", "worker",
                           "--summary", "accidental path", "--append", str(patch), rc=1)
        self.assertIn("--append-file", bad.stderr)
        self.assertNotIn(str(patch), Path(gov.rule_path(str(self.root), "worker")).read_text())

        # --append-file appends file contents cleanly.
        ok = self.run_bin("rsearch-gov", "apply", self.root, "--target", "worker",
                          "--summary", "append extra rule", "--append-file", str(patch), "--json")
        res = json.loads(ok.stdout)
        self.assertEqual(res["mode"], "append")
        self.assertGreater(res["after_lines"], res["before_lines"])
        worker_text = Path(gov.rule_path(str(self.root), "worker")).read_text()
        self.assertIn("## 99. Extra Guardrail", worker_text)

        # Passing a single-section file to --file must be blocked without --replace.
        trunc = self.run_bin("rsearch-gov", "apply", self.root, "--target", "worker",
                             "--summary", "accidental wipe", "--file", str(patch), rc=1)
        self.assertIn("--replace", trunc.stderr)
        self.assertIn("## 99. Extra Guardrail", Path(gov.rule_path(str(self.root), "worker")).read_text())

        # Explicit --replace succeeds when intentionally replacing the full file.
        rep = self.run_bin("rsearch-gov", "apply", self.root, "--target", "worker",
                           "--summary", "intentional replace", "--file", str(patch), "--replace", "--json")
        self.assertEqual(json.loads(rep.stdout)["mode"], "replace")

        # active_acks excludes finished dead sub-workers while keeping full acks backward-compatible.
        manifest = {
            "version": 1, "root": str(self.root), "names": {},
            "roles": {
                "worker": {"state": "running"},
                "worker-done-sub": {"state": "done", "retired": False},
                "worker-live-sub": {"state": "running", "retired": False},
            },
        }
        (self.meta / "runtime" / "sessions.json").write_text(json.dumps(manifest))
        gov.record_ack(str(self.root), "worker-done-sub")
        gov.record_ack(str(self.root), "worker-live-sub")
        self.run_bin("rsearch-gov", "apply", self.root, "--target", "worker",
                     "--summary", "bump", "--append", "- Another clause.")
        st = gov.gov_status(str(self.root))
        self.assertIn("worker-done-sub", st["acks"])
        self.assertNotIn("worker-done-sub", st["active_acks"])
        self.assertIn("worker-live-sub", st["stale_active_roles"])
        self.assertNotIn("worker-done-sub", st["stale_active_roles"])

    # 2. Gate integrity manifest, read-only lock, script syntax validation & Worker write guard
    def test_gate_integrity_manifest_syntax_check_and_worker_write_guard(self):
        self.write_basic_okr()
        self.run_bin("okr-check", "lock", self.root)

        gdir = Path(rlib.gate(str(self.root))[0])
        mpath = gdir / "manifest.json"
        self.assertTrue(mpath.is_file())
        locked_script = gdir / "okr" / "score.py"
        self.assertEqual(stat.S_IMODE(locked_script.stat().st_mode) & 0o222, 0)

        # Draft copied from locked gate must be writable again and syntax-checked before lock.
        draft = Path(self.run_bin("okr-check", "draft", self.root).stdout.strip())
        draft_script = draft / "okr" / "score.py"
        self.assertTrue(draft_script.stat().st_mode & 0o200)
        draft_script.write_text("def broken(:\n")
        bad_try = self.run_bin("okr-check", "try", self.root, rc=1)
        self.assertIn("syntax error", bad_try.stderr)
        draft_script.write_text("import sys; print(open('score.txt').read().strip())\n")

        # Tampering with a locked gate script must fail check, patrol, and score loudly.
        locked_script.chmod(0o644)
        locked_script.write_text("print(999)\n")
        chk = self.run_bin("okr-check", self.root, rc=1)
        self.assertIn("integrity violation", chk.stdout)
        pat = self.run_bin("okr-check", "patrol", self.root, rc=1)
        self.assertIn("integrity violation", pat.stderr)
        scr = self.run_bin("okr-check", "score", self.root, rc=1)
        self.assertIn("integrity violation", scr.stderr)
        self.assertIn("gate-tampered", (Path(rlib.run_home(str(self.root))) / "events.log").read_text())

        # Older locks without manifest.json stay backward compatible.
        mpath.chmod(0o644)
        mpath.unlink()
        self.run_bin("okr-check", "score", self.root, rc=0)

        # Worker PreToolUse guard blocks direct Write/Edit/Bash mutations to protected control paths.
        for role in ("worker", "worker-eval"):
            for ev in (
                {"hook_event_name": "PreToolUse", "tool_name": "Write",
                 "tool_input": {"file_path": str(self.meta / "okr" / "score.py"), "content": "x"}},
                {"hook_event_name": "PreToolUse", "tool_name": "Edit",
                 "tool_input": {"file_path": str(gdir / "okr" / "score.py")}},
                {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "tool_input": {"command": f"echo 999 > {gdir}/okr/score.py"}},
            ):
                p = self.run_bin("rsearch_primary.py", self.root, role=role, stdin_text=json.dumps(ev), rc=2)
                self.assertIn("rsearch:", p.stderr)

            # Ordinary project file and search.yaml edits remain permitted.
            ok_ev = {"hook_event_name": "PreToolUse", "tool_name": "Write",
                     "tool_input": {"file_path": str(self.root / "train.py"), "content": "x=1\n"}}
            self.run_bin("rsearch_primary.py", self.root, role=role, stdin_text=json.dumps(ok_ev), rc=0)

    # 3. Cross-cycle wakeup & status missing_required_roles / unretired_done_subworkers
    def test_cross_cycle_idle_wakeup_and_status_visibility(self):
        self.write_basic_okr()
        self.run_bin("okr-check", "lock", self.root)
        go = json.loads(self.run_bin("rsearch-run", self.root, "--go", "--json").stdout)
        self.assertTrue(go["ok"])

        # Settings include both Edit and Write deny rules for worker and advisor.
        w_deny = json.loads((self.meta / "runtime" / "settings-worker.json").read_text())["permissions"]["deny"]
        self.assertTrue(any(d.startswith("Write(") and "/.rsearch/okr/**" in d for d in w_deny))
        self.assertTrue(any(d.startswith("Edit(") and "/.rsearch/okr/**" in d for d in w_deny))

        # First recover in cycle 1 records idle_notice for flower.
        rec1 = json.loads(self.run_bin("rsearch-run", self.root, "--recover", "--json").stdout)
        flower_name = f"rs-{rlib.run_id(str(self.root))}-flower"
        self.assertTrue(any(m["to"] == flower_name for m in rec1["messages"]))
        # Repeated recover in the SAME cycle does not spam flower again.
        rec1_dup = json.loads(self.run_bin("rsearch-run", self.root, "--recover", "--json").stdout)
        self.assertFalse(any(m["to"] == flower_name for m in rec1_dup["messages"]))

        # Finish cycle 1 and start cycle 2 with --new-cycle; live idle flower MUST be re-woken.
        (self.root / "score.txt").write_text("90\n")
        self.run_bin("okr-check", self.root)
        self.run_bin("okr-check", "accept", self.root, role="advisor")
        (self.root / "score.txt").write_text("20\n")
        self.run_bin("okr-check", "lock", self.root, "--new-cycle")
        rec2 = json.loads(self.run_bin("rsearch-run", self.root, "--recover", "--json").stdout)
        self.assertTrue(any(m["to"] == flower_name for m in rec2["messages"]))

        # Simulate dead flower + unretired finished sub-worker; --status surfaces both cleanly.
        cli_data = json.loads(self.fake_state.read_text())
        for s in cli_data["sessions"]:
            if s["name"] == flower_name:
                s["status"] = "done"
                s["pid"] = 0
        self.fake_state.write_text(json.dumps(cli_data))
        manifest = json.loads((self.meta / "runtime" / "sessions.json").read_text())
        manifest["roles"]["worker-old-eval"] = {
            "role": "worker-old-eval", "name": f"rs-{rlib.run_id(str(self.root))}-worker-old-eval",
            "session_id": "sub-1", "state": "done", "retired": False,
            "subworker": {"scope": "eval", "resources": []},
        }
        (self.meta / "runtime" / "sessions.json").write_text(json.dumps(manifest))
        st = json.loads(self.run_bin("rsearch-run", self.root, "--status", "--json").stdout)
        self.assertIn("flower", st["missing_required_roles"])
        self.assertIn("worker-old-eval", st["unretired_done_subworkers"])

    # 4. Multi-arm/metrics NO_OUTPUT advancement, waiting_on upstream, and Advisor handback
    def test_multi_arm_metrics_waiting_upstream_and_advisor_handback(self):
        t0 = time.time() - 7200
        lane = {"contract": ["probe", None, True], "since": t0, "best": None, "sampled_at": None,
                "value": None, "detail": "", "title": "Train", "wait": None, "met": False}

        # Arm 1 runs 0 -> 172.
        self.assertFalse(rhealth.apply_signal(lane, json.dumps(
            {"count": 0, "state": "running", "attempt": "arm-1", "evidence": "r/a1.json", "since": t0 + 10}), "", t0 + 10, 0))
        self.assertTrue(rhealth.apply_signal(lane, json.dumps(
            {"count": 172, "state": "succeeded", "attempt": "arm-1", "evidence": "r/a1.json", "since": t0 + 600}), "", t0 + 600, 0))

        # Arm 2 queued at 0 is NOT output (must not advance clock).
        t_arm2 = t0 + 4500
        self.assertFalse(rhealth.apply_signal(lane, json.dumps(
            {"count": 0, "state": "queued", "attempt": "arm-2", "evidence": "r/a2.json", "since": t_arm2}), "", t_arm2, 0))

        # Arm 2 stepping 0 -> 15 IS real forward progress even though 15 < arm-1's 172!
        self.assertTrue(rhealth.apply_signal(lane, json.dumps(
            {"count": 15, "state": "running", "attempt": "arm-2", "evidence": "r/a2.json", "since": t_arm2 + 120}), "", t_arm2 + 120, 0))
        self.assertEqual(lane["since"], t_arm2 + 120)

        # Metrics-only progress (inferred stuck at 135 while judged rises 10 -> 30) advances too.
        eval_lane = {"contract": ["eval", None, True], "since": t0, "best": None, "sampled_at": None,
                     "value": None, "detail": "", "title": "Eval", "wait": None, "met": False}
        rhealth.apply_signal(eval_lane, json.dumps(
            {"count": 135, "state": "running", "attempt": "eval-1", "evidence": "r/e1.json",
             "metrics": {"inferred": 135, "judged": 10}, "waiting_on": "KR1", "since": t0 + 10}), "", t0 + 10, 0)
        self.assertTrue(rhealth.apply_signal(eval_lane, json.dumps(
            {"count": 135, "state": "running", "attempt": "eval-1", "evidence": "r/e1.json",
             "metrics": {"inferred": 135, "judged": 30}, "waiting_on": "KR1", "since": t0 + 200}), "", t0 + 200, 0))

        # Waiting on healthy upstream KR1 yields WAITING_UPSTREAM instead of false NO_OUTPUT.
        eval_lane["since"] = t0  # > 1h quiet
        rep = rhealth.health({"cycle": 1, "last_status": "WORKING", "lanes": {"KR1": lane, "KR2": eval_lane}},
                             at=t_arm2 + 300)
        self.assertEqual(rep["lanes"]["KR2"]["state"], "WAITING_UPSTREAM")
        self.assertFalse(any(a["kr"] == "KR2" for a in rep["alerts"]))

        # Advisor RECHECK_DUE preserves original owner ('worker') and supports --handback + longer recheck.
        alert = {"owner": "worker", "handoff": {"state": "RECHECK_DUE", "by": "advisor", "due_at": t0}}
        self.assertEqual(handoff.receivers(alert, t0 + 60), {"worker", "advisor"})

        # End-to-end ack --handback --recheck-min 90 via okr-check CLI.
        (self.root / "train.sig").write_text(json.dumps(
            {"count": 0, "state": "failed", "attempt": "arm-fail", "evidence": "r/f.json",
             "since": time.time() - 1200, "detail": "OOM"}))
        self.write_basic_okr(
            "# OKR\n\n## Objective\nTrain.\n\n"
            "## KR1 Train\n- check: `python3.12 \"$OKR_DIR/score.py\"`\n- signal: `cat train.sig`\n- target: >= 80\n\n"
            "## 规则\n- stall: 3\n- patience: 6h\n- review: 2\n"
        )
        self.run_bin("okr-check", "lock", self.root)
        pat = json.loads(self.run_bin("okr-check", "patrol", self.root).stdout)
        inc_id = pat["alerts"][0]["id"]
        ack = json.loads(self.run_bin(
            "okr-check", "ack", self.root, inc_id, "--note", "Reviewed; returning to worker for 90m batch",
            "--recheck-min", "90", "--handback", role="advisor",
        ).stdout)
        self.assertEqual(ack["by"], "worker")
        self.assertEqual(ack["reviewed_by"], "advisor")
        self.assertEqual(ack["minutes"], 90)

    # 5. Daemon background tasks & verified work receipt visibility
    def test_daemon_classification_and_verified_work_receipt(self):
        self.write_basic_okr()
        self.run_bin("okr-check", "lock", self.root)
        sid = self.enroll_worker()

        # Persistent sentinel/refresh_loop should NOT be counted as blocking wait (idle).
        stop_payload = {
            "background_tasks": [
                {"type": "shell", "name": "refresh_loop.py", "status": "running"},
                {"type": "shell", "name": "frozen_sentinel.py", "status": "running", "persistent": True},
            ]
        }
        self.run_bin("okr-check", "hook", "stop", "--dir", self.root, role="worker",
                     stdin_text=json.dumps(stop_payload), rc=2)
        st = json.loads((Path(rlib.run_home(str(self.root))) / "state.json").read_text())
        self.assertNotIn("idle", st)
        self.assertEqual(len(st.get("daemons") or []), 2)
        status_md = (self.meta / "STATUS.md").read_text()
        self.assertIn("Persistent background daemons", status_md)
        self.assertNotIn("干活的会话在等后台任务", status_md)

        # Verified platform receipt appears in STATUS.md and prevents spurious STALLED without faking real_progress.
        ev_file = self.root / "receipt_sub.json"
        ev_file.write_text('{"task":"t1","status":"submitted"}\n')
        self.run_bin("rsearch-work", "offer", self.root, "ord-1",
                     "--goal", "run train", "--bounds", "safe", "--first", "submitted")
        self.run_bin("rsearch-work", "claim", self.root, "ord-1", role="worker", sid=sid)
        self.run_bin("rsearch-work", "report", self.root, "ord-1", "--lane", "arm-a",
                     "--stage", "submitted", "--task-id", "t1", "--instance-id", "i1",
                     "--note", "submitted arm-a", "--evidence", "receipt_sub.json", role="worker", sid=sid)
        self.run_bin("okr-check", self.root)
        st2 = json.loads((Path(rlib.run_home(str(self.root))) / "state.json").read_text())
        self.assertIn("verified work receipt", st2["progress"]["what"])
        self.assertEqual(st2["real_progress"]["what"], "no real KR progress yet")
        self.assertIn("latest verified work receipt", (self.meta / "STATUS.md").read_text())

    # 6. Continuous SLA Guards & rsearch-run --summary
    def test_continuous_sla_guards_and_summary_dashboard(self):
        (self.meta / "okr" / "gpu_guard.py").write_text("print(open('gpu_idle_min.txt').read().strip())\n")
        (self.root / "gpu_idle_min.txt").write_text("10\n")
        self.write_basic_okr(
            "# OKR\n\n## Objective\nReach score >= 80 with healthy GPU utilization.\n\n"
            "## KR1 Validation score\n- check: `python3.12 \"$OKR_DIR/score.py\"`\n- target: >= 80\n\n"
            "## Guard1 GPU idle gap <= 30m\n- check: `python3.12 \"$OKR_DIR/gpu_guard.py\"`\n"
            "- target: <= 30\n- interval: 1m\n- severity: alarm\n\n"
            "## 规则\n- stall: 3\n- patience: 6h\n- review: 2\n"
        )
        self.run_bin("okr-check", "lock", self.root)
        p_ok = json.loads(self.run_bin("okr-check", "patrol", self.root).stdout)
        self.assertEqual(p_ok["guards"]["Guard1"]["state"], "OK")
        self.assertFalse(any(a["reason"] == "GUARD_BREACH" for a in p_ok["alerts"]))

        # Breach Guard1 -> GUARD_BREACH alarm appears in patrol & STATUS.md.
        (self.root / "gpu_idle_min.txt").write_text("45\n")
        self.run_bin("okr-check", self.root)
        self.assertIn("Operational Guards", (self.meta / "STATUS.md").read_text())
        p_bad = json.loads(self.run_bin("okr-check", "patrol", self.root).stdout)
        self.assertEqual(p_bad["guards"]["Guard1"]["state"], "GUARD_BREACH")
        self.assertTrue(any(a["reason"] == "GUARD_BREACH" for a in p_bad["alerts"]))

        # Removing Guard1 in draft is refused by lock (constitutional protection).
        draft = Path(self.run_bin("okr-check", "draft", self.root).stdout.strip())
        (draft / "OKR.md").write_text(
            "# OKR\n\n## Objective\nReach score >= 80.\n\n"
            "## KR1 Validation score\n- check: `python3.12 \"$OKR_DIR/score.py\"`\n- target: >= 80\n\n"
            "## 规则\n- stall: 3\n- patience: 6h\n- review: 2\n"
        )
        refused = self.run_bin("okr-check", "lock", self.root, rc=1)
        self.assertIn("Guard1 was removed", refused.stderr)

        # rsearch-run --summary produces concise human and JSON dashboards.
        self.run_bin("rsearch-run", self.root, "--go", "--json")
        txt = self.run_bin("rsearch-run", self.root, "--summary").stdout
        self.assertIn("=== rsearch summary:", txt)
        self.assertIn("KR1", txt)
        self.assertIn("Guard1", txt)
        self.assertIn("GUARD_BREACH", txt)
        js = json.loads(self.run_bin("rsearch-run", self.root, "--summary", "--json").stdout)
        self.assertTrue(js["ok"])
        self.assertEqual(js["krs"][0]["id"], "KR1")
        self.assertTrue(any(a["reason"] == "GUARD_BREACH" for a in js["alerts"]))

    # 7. rsearch-work amend, cancel, idempotent external event & ack-event
    def test_work_amend_cancel_and_idempotent_events(self):
        self.write_basic_okr()
        self.run_bin("okr-check", "lock", self.root)
        sid = self.enroll_worker()
        (self.root / "ev.json").write_text('{"ok":true}\n')

        self.run_bin("rsearch-work", "offer", self.root, "batch-1",
                     "--goal", "train v1", "--bounds", "2 nodes", "--first", "submitted")
        self.run_bin("rsearch-work", "claim", self.root, "batch-1", role="worker", sid=sid)
        self.assertFalse((self.meta / "runtime" / "work.pending").exists())

        # Amend claimed order records revision history and sets work.pending again.
        am = json.loads(self.run_bin(
            "rsearch-work", "amend", self.root, "batch-1",
            "--bounds", "4 nodes; drop arm-B", "--reason", "waived arm-B", "--json",
        ).stdout)
        self.assertTrue(am["changed"])
        self.assertEqual(am["amended_revision"], 1)
        self.assertEqual(am["revisions"][0]["changes"]["bounds"]["to"], "4 nodes; drop arm-B")
        self.assertTrue((self.meta / "runtime" / "work.pending").exists())

        # Identical amend retry is idempotent.
        am2 = json.loads(self.run_bin(
            "rsearch-work", "amend", self.root, "batch-1",
            "--bounds", "4 nodes; drop arm-B", "--reason", "waived arm-B", "--json",
        ).stdout)
        self.assertFalse(am2["changed"])

        # Worker reporting acknowledges the amendment and clears work.pending.
        self.run_bin("rsearch-work", "report", self.root, "batch-1", "--lane", "arm-a",
                     "--stage", "done", "--note", "arm-a finished", "--evidence", "ev.json", role="worker", sid=sid)
        self.assertFalse((self.meta / "runtime" / "work.pending").exists())

        # External event on already-done lane is automatically ignored (no alert spam!).
        ign = json.loads(self.run_bin(
            "rsearch-work", "event", self.root, "--key", "arm-a-idle", "--kind", "alert",
            "--summary", "arm-a idle", "--lane", "arm-a", "--order", "batch-1", "--json",
        ).stdout)
        self.assertTrue(ign["ignored"])
        self.assertFalse((self.meta / "runtime" / "work.pending").exists())

        # External event on active lane is delivered once, deduplicated on repeat, and acked by Worker.
        ev1 = json.loads(self.run_bin(
            "rsearch-work", "event", self.root, "--key", "gpu-gap-1", "--kind", "gpu-idle",
            "--summary", "node-3 idle for 35m", "--lane", "arm-c", "--order", "batch-1", "--json",
        ).stdout)
        self.assertTrue(ev1["changed"])
        self.assertFalse(ev1["deduplicated"])
        ev1_dup = json.loads(self.run_bin(
            "rsearch-work", "event", self.root, "--key", "gpu-gap-1", "--kind", "gpu-idle",
            "--summary", "node-3 idle for 35m", "--lane", "arm-c", "--order", "batch-1", "--json",
        ).stdout)
        self.assertFalse(ev1_dup["changed"])
        self.assertTrue(ev1_dup["deduplicated"])

        ack = json.loads(self.run_bin(
            "rsearch-work", "ack-event", self.root, "--key", "gpu-gap-1",
            "--note", "dispatched arm-c on node-3", "--json", role="worker", sid=sid,
        ).stdout)
        self.assertEqual(ack["status"], "acked")
        self.assertFalse((self.meta / "runtime" / "work.pending").exists())

        # Cancel order is idempotent and ignores future external events targeting it.
        c1 = json.loads(self.run_bin(
            "rsearch-work", "cancel", self.root, "batch-1",
            "--reason", "superseded by round 2", "--superseded-by", "batch-2", "--json",
        ).stdout)
        self.assertEqual(c1["state"], "cancelled")
        self.assertTrue(c1["changed"])
        c2 = json.loads(self.run_bin(
            "rsearch-work", "cancel", self.root, "batch-1",
            "--reason", "superseded by round 2", "--superseded-by", "batch-2", "--json",
        ).stdout)
        self.assertFalse(c2["changed"])
        ign2 = json.loads(self.run_bin(
            "rsearch-work", "event", self.root, "--key", "late-ping", "--kind", "alert",
            "--summary", "late", "--order", "batch-1", "--json",
        ).stdout)
        self.assertTrue(ign2["ignored"])


if __name__ == "__main__":
    unittest.main()
