"""Runtime policy, legacy compatibility, and three-branch lifecycle tests. All temporary/offline."""
from contextlib import redirect_stdout
import hashlib
import io
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
BIN = SKILL / "bin"
loader = importlib.machinery.SourceFileLoader("policy_runner", str(BIN / "rsearch-run"))
run = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(run)

FAKE_CLI = """import hashlib, json, os, pathlib, sys
p = pathlib.Path.cwd().parent
a = sys.argv[1:]
with (p/'calls').open('a') as f: print(json.dumps(a), file=f)
entries = json.loads((p/'entries').read_text())
if a == ['--', 'agents', '--json', '--all']:
    print(json.dumps(entries))
elif a[0] == '--bg':
    sid, name = a[2], a[a.index('--name')+1]
    prior = [e for e in entries if e['name']==name]
    pid = max((e.get('last_pid') or e.get('pid') or 100 for e in prior), default=100) + 1
    settings = pathlib.Path(a[a.index('--settings')+1]).read_bytes()
    role = json.loads(settings)['env']['RSEARCH_ROLE']
    if role == os.environ.get('FAKE_UNCERTAIN_ROLE'):
        sys.exit('supervisor disconnected during start')
    model = a[a.index('--model')+1]
    if model == 'bad-local-alias':
        sys.exit(f'launch failed: model "{model}" is not available.\\nAvailable models: ' + 'valid-alias, '*80)
    replace_sid = os.environ.get('FAKE_REPLACE_SID') == '1' and a[1] == '--resume'
    new_sid = f'{sid}-resumed-{pid}' if replace_sid else sid
    new = dict(kind='background', name=name, id=f'{name}-{pid}' if replace_sid else name, sessionId=new_sid,
               cwd=str(pathlib.Path.cwd()), state='working', pid=pid, last_pid=pid, startedAt=pid,
               launch_sha=hashlib.sha256(settings).hexdigest())
    kept = entries if replace_sid else [e for e in entries if e['name']!=name]
    (p/'entries').write_text(json.dumps(kept + [new]))
elif a[:2] == ['--', 'stop']:
    target = a[2]
    for e in entries:
        if e.get('id') == target or e.get('sessionId') == target:
            e.pop('pid', None); e['state'] = 'stopped'; e['status'] = 'stopped'
    (p/'entries').write_text(json.dumps(entries))
else:
    sys.exit('unexpected native action: ' + repr(a))
"""


class RuntimePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "project's workspace"
        self.meta = self.root / ".rsearch"
        self.meta.mkdir(parents=True)
        (self.meta / "OKR.md").write_text("owner goal\n")
        native = self.tmp / "fake native.py"
        native.write_text(FAKE_CLI)
        self.entries = self.tmp / "entries"
        self.entries.write_text("[]")
        env = patch.dict(os.environ, {
            "PATH": os.defpath, "HOME": tmp.name, "RSEARCH_LOGIN_ENV": "0",
            "RSEARCH_CLI": shlex.join([sys.executable, "-I", "-B", str(native)]),
            "RSEARCH_PYTHON": sys.executable, "RSEARCH_REFRESH_WAIT": "0", "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.ctx = run.Ctx(str(self.root), run.load_config(self.root), run.Opts())
        checker = patch.object(run, "run_checker", return_value=(0, ""))
        self.checker = checker.start()
        self.addCleanup(checker.stop)

    def old_live(self, *, seed=True, roles=("worker", "advisor")):
        entries = [dict(sessionId=role, id=role, name=self.ctx.names[role], cwd=str(self.root),
                        kind="background", pid=100 + i, startedAt=10, state="working")
                   for i, role in enumerate(roles)]
        self.entries.write_text(json.dumps(entries))
        if seed:
            manifest = run.load_manifest(self.ctx)
            manifest["roles"] = {role: run.new_record(self.ctx, role, role) for role in roles}
            run.save_manifest(self.ctx, manifest)
        return entries

    def lock_goal(self, phase="WORKING"):
        home = Path(run.run_home(self.root))
        gate = home / "gates" / "1"
        gate.mkdir(parents=True, exist_ok=True)
        (gate / "OKR.md").write_text("## KR1 measure the first result\n## KR2 independently measure the second\n")
        (home / "current").write_text("1")
        (home / "state.json").write_text(json.dumps({"last_status": phase, "cycle": 1}))
        run.load_manifest(self.ctx)

    def configure(self, **cfg):
        (self.meta / "config.json").write_text(json.dumps(cfg))
        self.ctx = run.Ctx(str(self.root), run.load_config(self.root), run.Opts())

    def command(self, mode, expected=0):
        self.ctx.opts.mode, self.ctx.opts.json = mode, True
        out = io.StringIO()
        with redirect_stdout(out):
            rc = getattr(run, "cmd_" + mode)(self.ctx)
        self.assertEqual(rc, expected, out.getvalue())
        return json.loads(out.getvalue())

    def state(self, role):
        rec = run.load_manifest(self.ctx)["roles"].get(role)
        entry = run.match_entry(self.ctx, json.loads(self.entries.read_text()), rec, role)
        return run.generated_policy_status(self.ctx, role, rec, entry)

    def ensure(self, mode="recover", status="WORKING"):
        return run.ensure(self.ctx, status, mode)

    def actions(self):
        return [a for a in map(json.loads, (self.tmp / "calls").read_text().splitlines()) if a[:2] != ["--", "agents"]]

    @staticmethod
    def snapshot(paths):
        return {str(p): (Path(p).stat().st_ino, Path(p).stat().st_mtime_ns, Path(p).read_bytes()) for p in paths}

    def test_go_registers_only_the_launching_window(self):
        # The coordinator can launch from outside the target project. A matching cwd is not an identity.
        self.entries.write_text(json.dumps([dict(kind='interactive', name='main-a', sessionId='caller',
                                                cwd=str(self.tmp), pid=42)]))
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'unlisted'}):
            self.ensure('go')
        self.assertIsNone(run.read_main_session(self.root))
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'caller'}):
            self.ensure('go')
            self.assertEqual(run.read_main_session(self.root), 'main-a')
            self.ctx.opts.main_session = 'explicit-main'
            self.ensure('go')
            self.assertEqual(run.read_main_session(self.root), 'explicit-main')
        self.ctx.opts.main_session = None
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'new-unlisted-window'}):
            self.ensure('go')
        self.assertIsNone(run.read_main_session(self.root))

    def test_go_migrates_owned_global_rule_to_a_private_brief(self):
        self.old_live()
        old = Path(self.ctx.rules_path)
        old.parent.mkdir(parents=True)
        old.write_text('previously generated Worker instructions')
        manifest = run.load_manifest(self.ctx)
        manifest['roles']['worker']['generated_policy'] = dict(version=1, files={'rules': run.digest(old.read_bytes())})
        run.save_manifest(self.ctx, manifest)
        self.assertFalse(self.ensure('go')['errors'])
        self.assertNotIn('Worker instructions', old.read_text())
        self.assertIn('primary Worker', Path(self.ctx.instruction('worker')[1]).read_text())
        old.write_text('local policy to preserve')
        self.assertTrue(self.ensure()['errors'])
        self.assertEqual(old.read_text(), 'local policy to preserve')

    def test_status_missing_read_only_and_permission_hold(self):
        entries = self.old_live(seed=False, roles=run.ROLES)
        for role in run.ROLES:
            st = self.state(role)
            self.assertEqual(st["live_settings"], "unknown")
            self.assertEqual({f["state"] for f in st["files"].values()}, {"missing"})
        cli = subprocess.run([sys.executable, "-B", str(BIN / "rsearch-run"), str(self.root), "--status", "--json"],
                             capture_output=True, text=True, cwd=self.tmp, timeout=8)
        self.assertEqual(cli.returncode, 0, cli.stderr + cli.stdout)
        self.assertEqual(json.loads(cli.stdout)["sessions"]["worker"]["generated_policy"], self.state("worker"))
        self.assertFalse(Path(self.ctx.runtime).exists())
        self.assertFalse((self.root / ".claude").exists())
        entries[0].update(state="done", waitingFor="tool approval")
        entries[1].update(pid=0, state="blocked", waitingFor="Permission")
        entries[2].update(status="waiting", waitingFor="tool approval")
        self.entries.write_text(json.dumps(entries))
        result = self.ensure("go")
        self.assertEqual({err.split()[0] for err in result["errors"]}, set(self.ctx.names.values()))
        self.assertFalse(result["messages"])
        self.assertFalse(self.actions())
        self.checker.assert_not_called()

    def test_heuristic_blocked_state_on_idle_or_dead_session_is_not_held(self):
        entries = self.old_live()
        entries[1].update(status="idle", state="blocked")
        entries[0].pop("pid")
        entries[0].update(state="blocked")
        self.entries.write_text(json.dumps(entries))
        result = self.ensure("recover")
        self.assertFalse(result["errors"], result)
        actions = {x["role"]: x["action"] for x in result["started"]}
        self.assertEqual(actions, {"worker": "resumed", "advisor": "adopted"})
        self.assertEqual(self.actions()[-1][1:3], ["--resume", "worker"])

    def test_adopt_legacy_settings_once_and_preserve_unrelated_files(self):
        self.old_live()
        goal = self.meta / "state" / "runs" / self.ctx.run_id / "gates" / "1" / "OKR.md"
        goal.parent.mkdir(parents=True)
        goal.write_text("frozen goal\n")
        owner = self.root / ".claude" / "rules" / "owner.md"
        owner.parent.mkdir(parents=True)
        owner.write_text("owner policy\n")
        before = self.snapshot([goal, owner, self.meta / "OKR.md"])
        for role in ("worker", "advisor"):
            old = run.settings_for(self.ctx, role)
            del old["hooks"]["PostToolUse"]
            Path(self.ctx.settings_path[role]).write_bytes(run.settings_bytes(old))
            self.assertEqual(self.state(role)["files"]["settings"]["state"], "drift")
        result = self.ensure()
        self.assertFalse(result["errors"], result)
        self.assertEqual([a["action"] for a in result["started"]], ["adopted", "adopted"])
        self.assertTrue(any("flower" in m and "--go" in m for m in result["migration_hints"]))
        self.assertFalse(Path(self.ctx.instruction("flower")[1]).exists())
        self.assertFalse(Path(self.ctx.settings_path["flower"]).exists())
        with patch.object(run, "now", return_value="a later poll"):
            again = self.ensure()
            self.assertFalse(again["errors"])
            self.assertFalse(again["messages"])
        self.assertEqual(before, self.snapshot(before))
        self.assertFalse(self.actions())

    def test_overnight_settings_without_post_hook_or_ask_deny(self):
        self.old_live()
        old_bytes = {}
        for role in ("worker", "advisor"):
            old = run.settings_for(self.ctx, role)
            del old["hooks"]["PostToolUse"]
            old["permissions"]["deny"].remove("AskUserQuestion")
            old_bytes[role] = run.settings_bytes(old)
            Path(self.ctx.settings_path[role]).write_bytes(old_bytes[role])
            self.assertEqual(self.state(role)["files"]["settings"]["state"], "drift")
        advisor = Path(self.ctx.settings_path["advisor"])
        custom = json.loads(advisor.read_bytes())
        custom["permissions"]["deny"].append("Edit(/owned/**)")
        advisor.write_bytes(run.settings_bytes(custom))
        before = self.snapshot([advisor])
        result = self.ensure()
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(self.snapshot(before), before)
        worker = Path(self.ctx.settings_path["worker"])
        staged = json.loads(worker.read_bytes())
        self.assertIn("PostToolUse", staged["hooks"])
        self.assertIn("AskUserQuestion", staged["permissions"]["deny"])
        worker.write_bytes(old_bytes["worker"])
        self.assertEqual(self.state("worker")["files"]["settings"]["state"], "conflict")

    def test_launch_receipt_and_reload_and_resume(self):
        first = self.ensure("go")
        self.assertFalse(first["errors"], first)
        for role in run.ROLES:
            self.assertEqual(self.state(role)["live_settings"], "launch_matched")
        starts = self.actions()
        self.assertEqual([a[a.index("--name") + 1] for a in starts],
                         [self.ctx.names[r] for r in ("worker", "advisor", "flower")])
        # Drift worker settings only -> reload restarts only worker, never writes PAUSED.
        self.ctx.cfg["workflow"]["max_agents_at_once"] -= 1
        with patch.dict(os.environ, {"FAKE_REPLACE_SID": "1"}):
            res = self.ensure("reload")
        self.assertFalse(res["errors"], res)
        self.assertFalse(Path(self.ctx.paused_path).exists())
        self.assertEqual([r["role"] for r in res.get("reloaded", [])], ["worker"])
        self.assertEqual({x["role"]: x["action"] for x in res["started"]},
                         {"worker": "resumed", "advisor": "adopted", "flower": "adopted"})
        for role in run.ROLES:
            self.assertEqual(self.state(role)["live_settings"], "launch_matched")
        # Live AskUserQuestion hold -> --recover points to --reload -> --reload recovers cleanly.
        entries = json.loads(self.entries.read_text())
        for e in entries:
            if e["name"] == self.ctx.names["worker"] and e.get("pid"):
                e.update(status="waiting", waitingFor="AskUserQuestion")
        self.entries.write_text(json.dumps(entries))
        rec = self.ensure("recover")
        self.assertTrue(any("--reload" in err for err in rec["errors"]), rec)
        with patch.dict(os.environ, {"FAKE_REPLACE_SID": "1"}):
            rel = self.ensure("reload")
        self.assertFalse(rel["errors"], rel)
        self.assertEqual([r["role"] for r in rel.get("reloaded", [])], ["worker"])

    def test_pause_and_symlink_protection(self):
        self.old_live(roles=run.ROLES)
        pause = Path(self.ctx.paused_path)
        pause.write_text("user pause")
        before = self.snapshot([pause, self.ctx.manifest_path])
        with self.assertRaises(run.Fail) as exc:
            self.ensure()
        self.assertEqual(exc.exception.code, 3)
        self.assertEqual(before, self.snapshot(before))
        external = self.tmp / "external"
        external.mkdir()
        (self.root / ".claude").symlink_to(external, target_is_directory=True)
        target = self.tmp / "owned.json"
        target.write_text("private")
        Path(self.ctx.settings_path["advisor"]).symlink_to(target)
        before_t = self.snapshot([target])
        self.assertTrue(self.ensure("go")["errors"])
        self.assertFalse(pause.exists())
        self.assertEqual(before_t, self.snapshot(before_t))

    def test_legacy_recover_hint_until_explicit_go(self):
        self.lock_goal()
        entries = self.old_live()
        self.entries.write_text(json.dumps(entries + [
            dict(entries[0], name=self.ctx.names["flower"], sessionId="existing-flower", id="existing-flower")
        ]))
        for mode in ("recover", "reload"):
            result = self.ensure(mode)
            self.assertFalse(result["errors"], result)
            self.assertEqual({r["role"] for r in result["started"]}, {"worker", "advisor"})
            self.assertTrue(any("flower" in m and "--go" in m for m in result["migration_hints"]))
        go = self.ensure("go")
        self.assertFalse(go["errors"])
        self.assertEqual({x["role"]: x["action"] for x in go["started"]},
                         {"worker": "adopted", "advisor": "adopted", "flower": "adopted"})
        self.assertEqual(run.load_manifest(self.ctx)["roles"]["flower"]["session_id"], "existing-flower")
        self.assertFalse(self.ensure()["migration_hints"])

    def test_nonworking_pause_and_done_do_not_start_extra_roles(self):
        self.lock_goal()
        phase_file = Path(run.run_home(self.root)) / "state.json"
        for phase in ("REVIEW", "WAITING", "STALLED"):
            phase_file.write_text(json.dumps({"last_status": phase}))
            got = self.ensure("go", phase)
            self.assertEqual([r["role"] for r in got["started"]], ["advisor", "flower"])
        actions = self.actions()
        self.assertEqual(len(actions), 2)
        phase_file.write_text(json.dumps({"last_status": "DONE"}))
        pause = Path(self.ctx.paused_path)
        pause.touch()
        for mode in ("recover", "reload", "wait"):
            with patch.object(run.signal, "signal"):
                self.command(mode, 3)
        self.command("go")
        self.assertTrue(pause.exists())
        self.assertEqual(self.actions(), actions)

    def test_review_covers_flower_recovery_and_defers_the_executive(self):
        self.lock_goal('REVIEW')
        self.assertFalse(self.ensure('go', 'REVIEW')['errors'])
        entries = json.loads(self.entries.read_text())
        flower = next(e for e in entries if e['name'] == self.ctx.names['flower'])
        flower.update(pid=0, state='stopped')
        self.entries.write_text(json.dumps(entries))
        self.assertEqual({r['role']: r['action'] for r in self.ensure('recover', 'REVIEW')['started']},
                         {'advisor': 'adopted', 'flower': 'resumed'})
        self.assertFalse((self.root / '.claude').exists())
        (Path(run.run_home(self.root)) / 'state.json').write_text(json.dumps({'last_status': 'WORKING'}))
        result = self.ensure('recover')
        self.assertFalse(result['errors'], result)
        self.assertEqual(result['started'][0]['action'], 'created')
        self.assertEqual(self.actions()[-1][1], '--session-id')
        self.assertFalse((self.root / '.claude').exists())

    def test_rejected_flower_model_is_retried_once_as_a_fresh_start(self):
        self.configure(flower={'model': 'bad-local-alias'})
        res = self.ensure('go')
        self.assertEqual([s['role'] for s in res['started']], ['worker', 'advisor'])
        self.assertIn('bad-local-alias', res['errors'][0])  # long model lists must not hide the cause
        rec = run.load_manifest(self.ctx)['roles']['flower']
        self.assertEqual(rec['state'], 'model_rejected')
        self.assertNotIn('pending_launch', rec)
        before = self.actions()
        self.assertTrue(self.ensure()['errors'])  # no busy retry while the alias is unchanged
        self.assertEqual(self.actions(), before)
        self.configure(flower={'model': 'gateway-valid'})
        recovered = self.ensure('recover')
        self.assertFalse(recovered['errors'], recovered)
        self.assertEqual([s['action'] for s in recovered['started']], ['adopted', 'adopted', 'created'])
        call, = self.actions()[len(before):]
        self.assertEqual(call[:3], ['--bg', '--session-id', rec['session_id']])
        self.assertEqual(call[call.index('--model')+1], 'gateway-valid')
        self.assertFalse(self.ensure()['errors'])
        self.assertEqual(len(self.actions()), len(before)+1)

    def test_rejected_resume_keeps_flower_history(self):
        self.assertFalse(self.ensure('go')['errors'])
        entries = json.loads(self.entries.read_text())
        flower = next(e for e in entries if e['name'] == self.ctx.names['flower'])
        flower.update(pid=0, state='stopped')
        self.entries.write_text(json.dumps(entries))
        self.configure(flower={'model': 'bad-local-alias'})
        self.assertTrue(self.ensure()['errors'])
        self.configure(flower={'model': 'gateway-valid'})
        self.assertFalse(self.ensure()['errors'])
        self.assertEqual(self.actions()[-1][:3], ['--bg', '--resume', flower['sessionId']])

    def test_repair_legacy_rejected_flower_requires_verified_id_and_no_native_evidence(self):
        self.lock_goal()
        peers = self.old_live()
        sid = 'd8a2997e-0000-4000-8000-00000000000c'
        m = run.load_manifest(self.ctx)
        m['roles']['flower'] = dict(run.new_record(self.ctx, 'flower', sid), model='bad-local-alias', pending_launch=[])
        run.save_manifest(self.ctx, m)
        self.configure(flower={'model': 'bad-local-alias'})
        self.assertTrue(self.ensure()['errors'])  # old reservation is ambiguous to ordinary recover
        def attest(value):
            self.ctx.opts = run.parse_args([str(self.root), '--recover', '--confirm-model-rejected', value])
        attest(sid)
        with self.assertRaises(run.Fail):
            self.ensure()  # the rejected config hasn't been corrected
        self.configure(flower={'model': 'gateway-valid'})
        attest('d8a2997e-0000-4000-8000-00000000000d')
        with self.assertRaises(run.Fail):
            self.ensure()
        self.ctx.opts = run.Opts()
        self.assertEqual(self.command('status')['sessions']['flower']['launch_count'], 0)
        attest(sid)
        pause = Path(self.ctx.paused_path)
        pause.touch()
        with self.assertRaises(run.Fail) as paused:
            self.ensure()
        self.assertEqual(paused.exception.code, 3)
        pause.unlink()
        with patch.dict(os.environ, {'RSEARCH_ROLE': 'advisor', 'RSEARCH_DIR': str(self.root)}), self.assertRaises(run.Fail):
            run.guard_role(self.ctx)
        self.entries.write_text(json.dumps(peers + [dict(peers[0], name=self.ctx.names['flower'], sessionId=sid, pid=0, state='stopped')]))
        with self.assertRaises(run.Fail):
            self.ensure()  # even a stopped native row is evidence the session was created
        self.entries.write_text(json.dumps(peers))
        log = Path(run.session_logs(self.ctx.root)[0]) / (sid + '.jsonl')
        log.parent.mkdir(parents=True); log.touch()
        with self.assertRaises(run.Fail):
            self.ensure()
        log.unlink()
        self.assertFalse(self.actions())
        self.assertIn('pending_launch', run.load_manifest(self.ctx)['roles']['flower'])
        recovered = self.ensure()
        self.assertFalse(recovered['errors'], recovered)
        self.assertEqual([s['role'] for s in recovered['started']], ['flower'])
        self.assertEqual(self.actions()[0][:3], ['--bg', '--session-id', sid])
        self.assertEqual(json.loads(self.entries.read_text())[:2], peers)
        with self.assertRaises(run.Fail):
            self.ensure()  # a stale attestation cannot be reused
        self.assertEqual(len(self.actions()), 1)

    def test_flower_timeout_remains_unconfirmed_after_model_change(self):
        native_run = subprocess.run
        def timeout_at_dispatch(cmd, *args, **kwargs):
            if '--bg' in cmd and self.ctx.names['flower'] in cmd:
                raise subprocess.TimeoutExpired(cmd, 120)
            return native_run(cmd, *args, **kwargs)
        with patch.object(run.subprocess, 'run', side_effect=timeout_at_dispatch):
            self.assertTrue(self.ensure('go')['errors'])
        before = self.actions()
        self.configure(flower={'model': 'another-valid-model'})
        self.assertTrue(self.ensure()['errors'])
        rec = run.load_manifest(self.ctx)['roles']['flower']
        self.ctx.opts = run.parse_args([str(self.root), '--recover', '--confirm-model-rejected', rec['session_id']])
        with self.assertRaises(run.Fail):
            self.ensure()  # a recorded ambiguous dispatch is not a legacy pre-dispatch refusal
        self.assertIn('pending_launch', run.load_manifest(self.ctx)['roles']['flower'])
        self.assertEqual(self.actions(), before)

    def test_unconfirmed_start_and_ambiguous_live_names_never_replayed(self):
        with patch.dict(os.environ, {"FAKE_UNCERTAIN_ROLE": "flower"}):
            self.assertTrue(self.ensure("go")["errors"])
        record = run.load_manifest(self.ctx)["roles"]["flower"]
        self.assertIn("pending_launch", record)
        before = self.actions()
        for mode in ("go", "recover", "reload"):
            res = self.ensure(mode)
            self.assertTrue(any("readback" in e for e in res["errors"]))
            self.assertEqual(self.actions(), before)
        entries = json.loads(self.entries.read_text())
        fl = dict(entries[0], name=self.ctx.names["flower"], id="flower", sessionId=record["session_id"])
        self.entries.write_text(json.dumps(entries + [fl]))
        self.assertFalse(self.ensure()["errors"])
        self.entries.write_text(json.dumps(entries + [fl, dict(fl, pid=fl["pid"] + 1)]))
        with self.assertRaisesRegex(run.Fail, "more than one live session"):
            self.ensure("go")

    def test_alert_hook_fast_path_and_default_trash(self):
        fake_python = self.tmp / "not python's shell"
        fake_python.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > args\n')
        fake_python.chmod(0o755)
        self.ctx.python = str(fake_python)
        alert = Path(self.ctx.runtime) / "watchdog-alert.json"
        alert.parent.mkdir(parents=True)
        for role in ("worker", "advisor"):
            hook, = run.settings_for(self.ctx, role)["hooks"]["PostToolUse"]
            cmd, = hook["hooks"]
            subprocess.run(["/bin/sh", "-c", cmd["command"]], check=True, cwd=self.tmp, timeout=3)
            self.assertFalse((self.tmp / "args").exists())
            alert.write_text("{}")
            subprocess.run(["/bin/sh", "-c", cmd["command"]], check=True, cwd=self.tmp, timeout=3)
            self.assertEqual((self.tmp / "args").read_text().splitlines(),
                             ["-B", str(BIN / "okr-check"), "hook", "alert", "--dir", str(self.root)])
            alert.unlink()
            (self.tmp / "args").unlink()
        default = Path(self.ctx.cfg["trash_dir"])
        self.assertEqual(default, Path(str(self.root) + ".rsearch-trash"))
        (self.root / "discard.txt").write_text("recover me")
        p = subprocess.run([sys.executable, "-B", str(BIN / "rsearch-search"), "trash", str(self.root),
                            "discard.txt", "--reason", "test"], capture_output=True, text=True, cwd=self.tmp, timeout=8)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertEqual(next(default.rglob("*discard.txt")).read_text(), "recover me")


if __name__ == "__main__":
    unittest.main()
