"""Tests of bin/rsearch-run with a stand-in for the native CLI and a stand-in for the gate.

No real Claude Code session, no model, no network. Run:  python3.12 -B tests/test_run.py
"""
import fcntl, hashlib, importlib.machinery, importlib.util, io, json, os, re, signal, subprocess, sys, tempfile
import time, unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.realpath(os.path.join(HERE, "..", "bin"))
RUN = os.path.join(BIN, "rsearch-run")
FAKE = os.path.join(HERE, "fake_cli.py")
BASE = os.environ.get("RUN_TEST_ROOT") or tempfile.gettempdir()
os.makedirs(BASE, exist_ok=True)
sys.path.insert(0, BIN)
import rsearch_lib  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("rsearch_run", RUN)
run = importlib.util.module_from_spec(importlib.util.spec_from_loader("rsearch_run", _loader))
_loader.exec_module(run)

DROP = ("RSEARCH_", "FAKE_", "ANTHROPIC_", "CLAUDE_CODE_")
BASE_ENV = {k: v for k, v in os.environ.items()
            if not k.startswith(DROP) and k not in ("CLAUDECODE", "CLAUDE_EFFORT", "CLAUDE_PID", "TMUX", "TMUX_PANE")}
BASE_ENV.update({"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "RSEARCH_LOGIN_ENV": "0",
                 "RSEARCH_PYTHON": sys.executable, "RSEARCH_POLL": "0.1", "RSEARCH_REFRESH_WAIT": "1"})
STOPPED = {"state": "stopped", "status": None, "pid": None}


def root_hash(root):
    return hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:16]


def names(root):
    return {r: "rs-%s-%s" % (root_hash(root), r) for r in ("worker", "advisor")}


def row(name, cwd, sid, state="working", native_id="1", status="busy"):
    return {"id": str(native_id), "kind": "background", "state": state, "sessionId": sid, "name": name,
            "cwd": os.path.realpath(cwd), "pid": 12345, "status": status}


def tree(top):
    found = []
    for d, dirs, files in os.walk(top):
        for name in sorted(files + dirs):
            st = os.lstat(os.path.join(d, name))
            found.append((os.path.relpath(os.path.join(d, name), top), st.st_mtime_ns, st.st_size))
    return found


class Case(unittest.TestCase):
    def prepare(self, status="WORKING", locked=True, recorded=True, extra_env=None, control_goal=True, config=None):
        """A project. recorded: the gate has recorded `status` (state.json). Otherwise the stand-in gate prints it."""
        tmp = tempfile.TemporaryDirectory(prefix=self._testMethodName[:36] + '-', dir=BASE)
        self.addCleanup(tmp.cleanup)
        top = tmp.name
        root, home = os.path.join(top, "run"), os.path.join(top, "home")
        self.addCleanup(self.stop_sampler, root)
        os.makedirs(os.path.join(root, ".rsearch"))
        goal = "# OKR\n\n## KR1 x\n- check: `true`\n\n## Rules\n- budget: 2h\n"
        with open(os.path.join(root, ".rsearch" if control_goal else "", "OKR.md"), "w", encoding="utf-8") as f:
            f.write(goal)
        if config:
            with open(os.path.join(root, ".rsearch", "config.yaml"), "w", encoding="utf-8") as f:
                f.write(config)
        if locked:
            runhome = os.path.join(home, "runs", root_hash(root))
            os.makedirs(os.path.join(runhome, "gates", "1"))
            for path, text in (("current", "1\n"), (os.path.join("gates", "1", "OKR.md"), goal)):
                with open(os.path.join(runhome, path), "w", encoding="utf-8") as f:
                    f.write(text)
        checker = os.path.join(top, "checker.py")
        with open(checker, "w", encoding="utf-8") as f:
            f.write("""import os, sys, time
from pathlib import Path
if sys.argv[1] == 'supervise':
    rt = Path(sys.argv[2]) / '.rsearch' / 'runtime'
    assert sys.argv[3] == '--lock-fd' and os.path.samestat(os.fstat(int(sys.argv[4])), (rt/'watchdog.lock').stat())
    with Path(os.environ['FAKE_GATE_LOG'] + '.samplers').open('a') as log:
        print(os.getpid(), file=log)
    end = time.monotonic() + 15
    while rt.is_dir() and not (rt/'PAUSED').exists() and time.monotonic() < end:
        time.sleep(.04)
else:
    with open(os.environ['FAKE_GATE_LOG'], 'a') as log:
        print(' '.join(sys.argv[1:]), file=log)
    print('STATUS: ' + os.environ.get('FAKE_GATE_STATUS', 'WORKING'))
""")
        self.write_fake(top, {"sessions": [], "calls": [], "counters": {}, "next_id": 1})
        env = dict(BASE_ENV)
        env.update({"RSEARCH_HOME": home, "RSEARCH_OKR_CHECK": checker, "RSEARCH_CLI": "%s -B %s" % (sys.executable, FAKE),
                    "FAKE_NATIVE_STATE": os.path.join(top, "fake.json"), "FAKE_GATE_LOG": os.path.join(top, "gate.log"),
                    "FAKE_GATE_STATUS": status, "FAKE_NATIVE_ROOT": root,
                    "CLAUDE_CONFIG_DIR": os.path.join(top, "cfg"), "HOME": os.path.join(top, "fakehome")})
        env.update(extra_env or {})
        if locked and recorded:
            self.record(env, root, status)
        return top, root, env

    def stop_sampler(self, root):
        runtime = Path(root) / '.rsearch' / 'runtime'
        if run.watcher_live(runtime):
            (runtime / 'PAUSED').touch()
            end = time.monotonic() + 5
            while run.watcher_live(runtime):
                self.assertLess(time.monotonic(), end, 'test sampler did not release its lease')
                time.sleep(.04)

    def record(self, env, root, status):
        """What a check of the real gate leaves behind: the status in state.json."""
        path = os.path.join(env["RSEARCH_HOME"], "runs", root_hash(root), "state.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"last_status": status}, f)
        os.replace(path + ".tmp", path)

    def write_fake(self, top, data):
        path = os.path.join(top, "fake.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(path + ".tmp", path)

    def fake(self, top):
        with open(os.path.join(top, "fake.json"), encoding="utf-8") as f:
            return json.load(f)

    def patch_fake(self, top, fn):
        data = self.fake(top)
        fn(data)
        self.write_fake(top, data)

    def set_session(self, top, root, role, **values):
        self.patch_fake(top, lambda d: [s.update(values) for s in d["sessions"] if s["name"] == names(root)[role]])

    def calls(self, top, command=None):
        return [c for c in self.fake(top)["calls"] if command is None or c.get("command") == command]

    def counters(self, top):
        return self.fake(top)["counters"]

    def manifest(self, root):
        with open(os.path.join(root, ".rsearch", "runtime", "sessions.json"), encoding="utf-8") as f:
            return json.load(f)

    def gate_log(self, top):
        try:
            with open(os.path.join(top, "gate.log"), encoding="utf-8") as f:
                return f.read().splitlines()
        except OSError:
            return []

    def clocks(self, top):
        return sum(1 for line in self.gate_log(top) if line.startswith("clock "))

    def checks(self, top):
        return sum(1 for line in self.gate_log(top) if not line.startswith("clock "))

    def run_main(self, root, args, env):
        out, err = io.StringIO(), io.StringIO()
        # The process-level tests exercise the sampler. In-process CLI tests never detach a process.
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(run, 'start_watchdog'), \
                redirect_stdout(out), redirect_stderr(err):
            code = run.main([root] + list(args))
        return code, out.getvalue(), err.getvalue()

    def run_json(self, root, args, env):
        code, out, err = self.run_main(root, list(args) + ["--json"], env)
        lines = [x for x in out.splitlines() if x.strip()]
        self.assertTrue(lines, "no JSON output; stderr=%r" % err)
        return code, json.loads(lines[-1]), out + err

    def go(self, root, env):
        code, data, out = self.run_json(root, ["--go"], env)
        self.assertEqual(code, 0, out)
        return data

    def popen(self, root, args, env):
        return subprocess.Popen([sys.executable, "-B", RUN, root] + args, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)

    # ------------------------------------------------------------------------------------ configuration and usage

    def test_login_shell_command_contains_no_nul(self):
        def shell(argv, **kwargs):
            self.assertEqual(argv[:2], ["bash", "-lc"])
            self.assertNotIn("\0", argv[2])
            return mock.Mock(stdout=b"\0RSEARCH-ENV\0PATH=/fixture/bin\0ANTHROPIC_MODEL=kept\0CLAUDE_CODE_X=dropped\0")
        with mock.patch.dict(os.environ, {"RSEARCH_LOGIN_ENV": "1"}, clear=True), \
                mock.patch.object(run, "_LOGIN", None), mock.patch.object(run.subprocess, "run", side_effect=shell):
            env = run.login_env()
        self.assertEqual(env["PATH"], "/fixture/bin")
        self.assertNotIn("CLAUDE_CODE_X", env)

    def test_a_failing_check_cannot_claim_completion(self):
        ctx = mock.Mock(root="/project")
        with mock.patch.object(run, "run_checker", return_value=(1, "STATUS: DONE\n")):
            with self.assertRaises(run.Fail):
                run.check_status(ctx)
        with mock.patch.object(run, "run_checker", return_value=(1, "STATUS: HUMAN\n")):
            with self.assertRaises(run.Fail):
                run.check_status(ctx)
        with mock.patch.object(run, "run_checker", return_value=(1, "STATUS: STALLED\n")):
            self.assertEqual(run.check_status(ctx), "STALLED")
        with mock.patch.object(run, "run_checker", return_value=(0, "STATUS: DONE inside a reason\nSTATUS: WORKING\n")):
            self.assertEqual(run.check_status(ctx), "WORKING")

    def test_the_configuration_and_a_project_override(self):
        top, root, env = self.prepare(config="advisor:\n  interval_minutes: 45\n")
        with mock.patch.dict(os.environ, env, clear=True):
            cfg, base = rsearch_lib.load_config(root), rsearch_lib.load_config()
        self.assertEqual(base["worker"], {"model": "sonnet", "effort": "max"})
        self.assertEqual(base["advisor"]["model"], "opus")
        self.assertEqual(base["advisor"]["effort"], "high")
        self.assertEqual(base["advisor"]["fallback"], {"model": "sonnet", "effort": "high"})
        self.assertEqual((base["advisor"]["interval_minutes"], base["permission_mode"]), (30, "dontAsk"))
        self.assertEqual(base["workflow"], {"max_agents_at_once": 128, "size": "unrestricted"})
        self.assertEqual(cfg["advisor"]["interval_minutes"], 45)         # one key changed ...
        self.assertEqual(cfg["advisor"]["model"], base["advisor"]["model"])      # ... the rest is inherited
        self.go(root, env)
        with open(os.path.join(root, ".rsearch", "runtime", "advisor-brief.md"), encoding="utf-8") as f:
            self.assertIn("every 45 minutes", f.read())

    def test_a_bad_configuration_starts_nothing(self):
        for config in ("permission_mode: bypassPermissions\n", "advisor:\n  fallback:\n    model: x\n    effort: low\n",
                       "worker: [not, a, mapping]\n", "workflow:\n  max_agents_at_once: many\n", "{not yaml"):
            top, root, env = self.prepare(config=config)
            code, data, out = self.run_json(root, ["--go"], env)
            self.assertEqual(code, 2, (config, out))
            self.assertEqual(self.counters(top).get("bg"), None, config)

    def test_usage_errors_still_honor_json(self):
        top, root, env = self.prepare()
        for args, text in ((["--bogus"], "unknown option"), (["--go", "--stop"], "only one"), (["extra"], "usage")):
            code, data, out = self.run_json(root, args, env)
            self.assertEqual(code, 2, out)
            self.assertFalse(data["ok"])
            self.assertIn(text, data["error"])
        self.assertEqual(self.counters(top), {})

    def test_where_the_state_of_a_project_is(self):
        top, root, env = self.prepare()
        env = dict(env)
        env.pop("RSEARCH_HOME")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(rsearch_lib.state_home(root), os.path.join(os.path.realpath(root), ".rsearch", "state"))
            self.assertEqual(rsearch_lib.metadata_dir(root), os.path.join(os.path.realpath(root), ".rsearch"))
            self.assertEqual(rsearch_lib.copies_dir(root), os.path.realpath(root) + ".rsearch-copies")

    # ----------------------------------------------------------------------------------------------------- --go

    def test_go_requires_a_locked_goal_and_writes_nothing(self):
        top, root, env = self.prepare(locked=False)
        before = tree(root)
        code, data, out = self.run_json(root, ["--go"], env)
        self.assertEqual(code, 2, out)
        self.assertIn("locked", data["error"])
        self.assertEqual(self.counters(top), {})
        self.assertEqual(tree(root), before)

    def test_go_starts_exactly_two_sessions_and_reuses_their_identities(self):
        top, root, env = self.prepare()
        data = self.go(root, env)
        self.assertEqual([(x["role"], x["action"]) for x in data["started"]], [("worker", "created"), ("advisor", "created")])
        self.assertEqual((self.counters(top).get("bg"), self.counters(top).get("resume")), (2, None))
        manifest = self.manifest(root)
        self.assertEqual(manifest["names"], names(root))
        first = {r: manifest["roles"][r]["session_id"] for r in ("worker", "advisor")}
        for call in self.calls(top, "bg"):
            self.assertFalse(call["has_p"], call)
            self.assertNotIn("--resume", call["argv"])
            self.assertEqual(call["permission_mode"], "dontAsk")
        worker, advisor = self.calls(top, "bg")
        self.assertEqual((worker["effort"], advisor["effort"]), ("max", "high"))
        self.assertEqual((worker["model"], worker["fallback_model"]), ("sonnet", None))
        self.assertEqual((advisor["model"], advisor["fallback_model"]), ("opus", "sonnet"))
        self.assertEqual(manifest["roles"]["advisor"]["fallback_model"], "sonnet")
        # a second --go takes over the live sessions and starts nothing
        data = self.go(root, env)
        self.assertEqual({x["action"] for x in data["started"]}, {"adopted"})
        self.assertEqual(self.counters(top).get("bg"), 2)
        self.assertEqual(len(self.fake(top)["sessions"]), 2)
        self.assertEqual({r: self.manifest(root)["roles"][r]["session_id"] for r in ("worker", "advisor")}, first)
        self.assertEqual(self.clocks(top), 1)       # the clocks moved once: at the first start, when nothing was alive

    def test_a_restart_uses_the_configuration_of_now(self):
        top, root, env = self.prepare()
        self.go(root, env)
        with open(os.path.join(root, ".rsearch", "config.json"), "w", encoding="utf-8") as f:     # an older project file
            json.dump({"advisor": {"model": "another-strong-model", "effort": "medium", "fallback": {"effort": "medium"}}}, f)
        self.set_session(top, root, "advisor", **STOPPED)
        code, data, out = self.run_json(root, ["--recover"], env)
        self.assertEqual(code, 0, out)
        resume = self.calls(top, "resume")[0]
        self.assertEqual((resume["model"], resume["effort"], resume["fallback_model"]),
                         ("another-strong-model", "medium", "sonnet"))
        record = self.manifest(root)["roles"]["advisor"]
        self.assertEqual((record["model"], record["effort"]), ("another-strong-model", "medium"))
        code, data, out = self.run_json(root, ["--status"], env)
        self.assertEqual(data["sessions"]["advisor"]["effort"], "medium")

    def test_the_recorded_status_is_used_and_no_check_runs(self):
        top, root, env = self.prepare(status="WORKING", extra_env={"FAKE_GATE_STATUS": "DONE"})
        data = self.go(root, env)
        self.assertEqual(data["status"], "WORKING")
        self.assertEqual(self.checks(top), 0, self.gate_log(top))
        # nothing recorded (the gate never checked): one check gives the status
        top, root, env = self.prepare(status="REVIEW", recorded=False)
        data = self.go(root, env)
        self.assertEqual(data["status"], "REVIEW")
        self.assertEqual(self.checks(top), 1, self.gate_log(top))

    def test_done_never_starts_or_resumes_and_legacy_human_is_rechecked(self):
        for recorded in (True, False):
            top, root, env = self.prepare(status="DONE", recorded=recorded)
            for mode in ("--go", "--recover"):
                code, data, out = self.run_json(root, [mode], env)
                self.assertEqual(code, 0, out)
                self.assertEqual(data["status"], "DONE")
            self.assertEqual(self.counters(top), {})
            self.assertFalse(os.path.exists(os.path.join(root, ".rsearch", "runtime", "sessions.json")))
        # Legacy state.json with HUMAN is re-checked and auto-migrated instead of blocking on a human
        top, root, env = self.prepare(status="HUMAN", extra_env={"FAKE_GATE_STATUS": "WORKING"})
        data = self.go(root, env)
        self.assertEqual((data["status"], self.checks(top)), ("WORKING", 1))
        self.assertEqual([x["role"] for x in data["started"]], ["worker", "advisor"])

    def test_stalled_and_waiting_are_checked_again(self):
        # No working session runs checks there: only a check sees new advice or an outside result.
        for recorded in ("STALLED", "WAITING"):
            top, root, env = self.prepare(status=recorded, extra_env={"FAKE_GATE_STATUS": "WORKING"})
            data = self.go(root, env)
            self.assertEqual((data["status"], self.checks(top)), ("WORKING", 1), recorded)
            self.assertEqual([x["role"] for x in data["started"]], ["worker", "advisor"])
            code, data, out = self.run_json(root, ["--recover"], env)
            self.assertEqual((code, self.checks(top)), (0, 2), out)
            code, data, out = self.run_json(root, ["--status"], env)        # --status never runs a check
            self.assertEqual((data["status"], self.checks(top)), (recorded, 2))

    def test_done_and_human_give_the_same_lists_as_a_start(self):
        top, root, env = self.prepare(status="DONE")
        for mode in ("--go", "--recover"):
            code, data, out = self.run_json(root, [mode], env)
            self.assertEqual((data["started"], data["messages"], data["errors"], data["ok"]), ([], [], [], True))

    def test_unknown_gate_status_is_an_error(self):
        top, root, env = self.prepare(status="BOGUS")
        code, data, out = self.run_json(root, ["--go"], env)
        self.assertEqual(code, 1, out)
        self.assertIn("unknown gate status", data["error"])
        self.assertEqual(self.counters(top).get("bg"), None)

    def test_review_stalled_and_waiting_need_only_the_advisor(self):
        for status in ("REVIEW", "STALLED", "WAITING"):
            top, root, env = self.prepare(status=status)
            # a worker that is alive is neither started again nor stopped by these statuses
            self.patch_fake(top, lambda d: d.update(next_id=8, sessions=[
                row(names(root)["worker"], root, "11111111-1111-1111-1111-111111111111", native_id="7")]))
            data = self.go(root, env)
            self.assertEqual([x["role"] for x in data["started"]], ["advisor"], status)
            self.assertEqual((self.counters(top).get("bg"), self.counters(top).get("stop")), (1, None), status)
            self.assertTrue(self.calls(top, "bg")[0]["name"].endswith("-advisor"))
            self.assertEqual(self.fake(top)["sessions"][0]["state"], "working", status)

    # ------------------------------------------------------------------------------------------------ --recover

    def test_stopped_session_is_resumed_with_its_full_session_id(self):
        top, root, env = self.prepare()
        self.go(root, env)
        worker = self.manifest(root)["roles"]["worker"]
        self.set_session(top, root, "worker", **STOPPED)
        code, data, out = self.run_json(root, ["--recover"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual([(x["role"], x["action"]) for x in data["started"]], [("worker", "resumed"), ("advisor", "adopted")])
        resume = self.calls(top, "resume")
        self.assertEqual(len(resume), 1, resume)
        self.assertEqual(resume[0]["requested_session_id"], worker["session_id"])
        self.assertNotIn("--session-id", resume[0]["argv"])
        self.assertFalse(resume[0]["has_p"])
        self.assertEqual(self.manifest(root)["roles"]["worker"]["recovery_attempts"], 1)
        self.assertEqual(self.counters(top).get("bg"), 2)       # no new session

    def test_a_session_that_the_supervisor_put_to_sleep_is_resumed_as_itself(self):
        top, root, env = self.prepare()
        self.go(root, env)
        before = self.manifest(root)["roles"]["worker"]["session_id"]
        self.set_session(top, root, "worker", state="done", status=None, pid=None)
        code, data, out = self.run_json(root, ["--recover"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.manifest(root)["roles"]["worker"]["session_id"], before)
        self.assertEqual(len(self.calls(top, "resume")), 1)

    def test_a_live_session_gets_a_message_and_never_a_second_start(self):
        for values in ({"state": "done", "status": "idle"}, {"state": "failed", "status": "idle", "pid": 12345}):
            top, root, env = self.prepare()
            self.go(root, env)
            self.set_session(top, root, "worker", **values)
            code, data, out = self.run_json(root, ["--recover"], env)
            self.assertEqual(code, 0, out)
            self.assertEqual([m["to"] for m in data["messages"]], [names(root)["worker"]], values)
            self.assertIn("WORKING", data["messages"][0]["text"])
            self.assertEqual(self.calls(top, "resume"), [])

    def test_recovery_leaves_pending_native_requests_alone(self):
        top, root, env = self.prepare()
        self.go(root, env)
        runtime = Path(root) / '.rsearch' / 'runtime'
        worker = runtime / 'settings-worker.json'
        worker.unlink()  # staging would recreate this; not while the role is waiting for approval
        for values in (dict(state='blocked', status='waiting', waitingFor='permission'),
                       dict(state='done', status=None, pid=None, waitingFor='tool approval'),
                       dict(state='pending_workspace_trust', status='busy', pid=12345, waitingFor=None)):
            self.set_session(top, root, 'worker', **values)
            for mode in ('--go', '--recover'):
                code, data, out = self.run_json(root, [mode], env)
                self.assertEqual(code, 1, out)
                self.assertIn('pending native request', data['error'])
                self.assertFalse(data['messages'])
                self.assertFalse(worker.exists())
            self.assertTrue(self.run_json(root, ['--status'], env)[1]['sessions']['worker']['pending_input'])
        self.assertEqual((self.calls(top, 'stop'), self.calls(top, 'resume')), ([], []))
        # In contrast a dead turn with no pending native request can be resumed, using its own UUID.
        self.set_session(top, root, 'worker', state='blocked', status=None, pid=None, waitingFor=None)
        code, data, out = self.run_json(root, ['--recover'], env)
        self.assertEqual(code, 0, out)
        self.assertEqual([x['action'] for x in data['started']], ['resumed', 'adopted'])
        self.assertEqual((len(self.calls(top, 'resume')), len(self.calls(top, 'bg'))), (1, 2))

    def test_reload_only_restarts_the_stale_role_and_tracks_a_replacement_id(self):
        top, root, env = self.prepare()
        self.go(root, env)
        old = self.manifest(root)['roles']
        (Path(root) / '.rsearch/config.json').write_text(json.dumps({'workflow': {'size': 'small'}}))
        code, data, out = self.run_json(root, ['--reload'], dict(env, FAKE_NATIVE_IGNORE_SESSION_ID='1'))
        self.assertEqual(code, 0, out)
        self.assertEqual([v['role'] for v in data['reloaded']], ['worker'])
        self.assertEqual([x['action'] for x in data['started']], ['resumed', 'adopted'])
        resume, = self.calls(top, 'resume')
        self.assertEqual(resume['requested_session_id'], old['worker']['session_id'])
        self.assertNotEqual(resume['actual_session_id'], resume['requested_session_id'])
        roles = self.run_json(root, ['--status'], env)[1]['sessions']
        self.assertEqual(roles['worker']['session_id'], resume['actual_session_id'])
        self.assertEqual(roles['advisor']['session_id'], old['advisor']['session_id'])
        self.assertEqual(roles['worker']['generated_policy']['live_settings'], 'launch_matched')
        self.assertFalse(self.calls(top, 'stop')[0]['paused_present'])
        self.assertFalse((Path(root) / '.rsearch/runtime/PAUSED').exists())
        self.assertEqual(self.run_json(root, ['--reload'], env)[1]['reloaded'], [])
        self.assertEqual((len(self.calls(top, 'stop')), len(self.calls(top, 'resume'))), (1, 1))

    def test_launch_readback_ignores_old_process_and_foreign_replacement(self):
        _, root, env = self.prepare()
        with mock.patch.dict(os.environ, env, clear=True):
            ctx = run.Ctx(root, run.load_config(root), run.Opts())
            name = ctx.names['worker']
            old = dict(row(name, root, 'old'), startedAt=100)
            new = dict(row(name, root, 'new'), pid=54321, startedAt=110)
            foreign = dict(new, cwd=os.path.dirname(root))
            saved = dict(session_id='old')
            history = [dict(old, **STOPPED), foreign]
            with mock.patch.object(run, 'list_sessions', side_effect=[[old, foreign], history, history + [new]]) as native:
                found = run.find_after_launch(ctx, 'worker', saved, [(old['pid'], old['startedAt'])])
            self.assertEqual(native.call_count, 3)
            self.assertEqual((found['pid'], saved['session_id']), (54321, 'new'))

    def test_only_owner_reload_can_discard_an_obsolete_question(self):
        top, root, env = self.prepare()
        self.go(root, env)
        self.set_session(top, root, 'worker', status='waiting', waitingFor='AskUserQuestion')
        code, data, out = self.run_json(root, ['--recover'], env)
        self.assertEqual(code, 1, out)
        self.assertIn('--reload', data['error'])
        for role_env in (dict(RSEARCH_ROLE='advisor', RSEARCH_DIR=root), dict(RSEARCH_ROLE='worker'), dict(RSEARCH_RUN='nested')):
            self.assertEqual(self.run_json(root, ['--reload'], dict(env, **role_env))[0], 2)
        self.assertFalse(self.calls(top, 'stop'))
        code, data, out = self.run_json(root, ['--reload'], env)
        self.assertEqual(code, 0, out)
        self.assertEqual([x['role'] for x in data['reloaded']], ['worker'])
        self.assertEqual(len(self.calls(top, 'resume')), 1)

    def test_reload_preserves_approvals_and_custom_files(self):
        top, root, env = self.prepare()
        self.go(root, env)
        custom = Path(root) / '.rsearch/runtime/advisor-brief.md'
        custom.write_text('operator changes')
        for wait, state in [('tool approval for AskUserQuestion', 'blocked'), ('AskUserQuestion', 'pending_workspace_trust')]:
            self.set_session(top, root, 'worker', status='waiting', state=state, waitingFor=wait)
            code, data, out = self.run_json(root, ['--reload'], env)
            self.assertEqual(code, 1, out)
            self.assertIn('pending native request', data['error'])
            self.assertIn('locally edited', data['error'])
            self.assertEqual(data['reloaded'], [])
        self.assertEqual(custom.read_text(), 'operator changes')
        self.assertFalse(self.calls(top, 'stop') or self.calls(top, 'resume'))

    def test_recovery_has_no_limit(self):
        top, root, env = self.prepare()
        self.go(root, env)
        self.set_session(top, root, "worker", **STOPPED)
        sid = self.manifest(root)["roles"]["worker"]["session_id"]
        failing = dict(env, FAKE_NATIVE_RESUME_ERROR="1")
        for attempt in range(1, 6):
            code, data, out = self.run_json(root, ["--recover"], failing)
            self.assertEqual(code, 1, out)
            self.assertEqual(len(self.calls(top, "resume")), attempt)
            self.assertEqual(self.manifest(root)["roles"]["worker"]["recovery_attempts"], attempt)
        code, data, out = self.run_json(root, ["--recover"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.calls(top, "resume")), 6)
        self.assertTrue(all(c["requested_session_id"] == sid for c in self.calls(top, "resume")))

    def test_paused_is_ended_only_by_go(self):
        top, root, env = self.prepare()
        self.go(root, env)
        code, data, out = self.run_json(root, ["--stop"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(data["stopped"]), 2)
        marker = os.path.join(root, ".rsearch", "runtime", "PAUSED")
        self.assertTrue(os.path.exists(marker))
        calls_before = len(self.calls(top))
        for mode in ("--recover", "--reload", "--wait"):
            code, data, out = self.run_json(root, [mode], env)
            self.assertEqual(code, 3, out)
            self.assertTrue(data["paused"])
        self.assertEqual(len(self.calls(top)), calls_before)       # the CLI was not even asked
        self.assertTrue(os.path.exists(marker))
        self.go(root, env)                                         # the marker gets a new name; nothing is deleted
        self.assertFalse(os.path.exists(marker))
        self.assertTrue(any(n.startswith("PAUSED.resumed-") for n in os.listdir(os.path.dirname(marker))))
        self.assertEqual(len(self.calls(top, "resume")), 2)

    def test_recover_starts_nothing_that_this_project_never_started(self):
        top, root, env = self.prepare()
        for mode in ("--recover", "--reload", "--wait"):
            code, data, out = self.run_json(root, [mode], env)
            self.assertEqual(code, 1, out)
            self.assertIn("--go", data["error"])
        self.assertEqual(self.counters(top), {})

    def test_nothing_is_started_for_a_goal_that_is_not_locked(self):
        top, root, env = self.prepare()
        self.go(root, env)
        for role in ("worker", "advisor"):
            self.set_session(top, root, role, **STOPPED)
        home = os.path.join(env["RSEARCH_HOME"], "runs", root_hash(root))
        os.rename(os.path.join(home, "current"), os.path.join(home, "current.moved"))     # the locked version is gone
        for mode in ("--go", "--recover", "--reload", "--wait"):
            code, data, out = self.run_json(root, [mode], env)
            self.assertEqual(code, 2, (mode, out))
            self.assertIn("nothing is locked", data["error"])
        self.assertEqual(self.counters(top).get("resume"), None)

    def test_a_pipe_in_place_of_a_state_file_does_not_block(self):
        top, root, env = self.prepare()
        self.go(root, env)
        home = os.path.join(env["RSEARCH_HOME"], "runs", root_hash(root))
        for name, expected in (("state.json", (None, True)), ("current", (None, False))):
            os.rename(os.path.join(home, name), os.path.join(home, name + ".moved"))
            os.mkfifo(os.path.join(home, name))
            p = subprocess.run([sys.executable, "-B", RUN, root, "--status", "--json"], env=env, cwd=root, timeout=30,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            data = json.loads(p.stdout.strip().splitlines()[-1])
            self.assertEqual((data.get("status"), data["locked"]), expected, name)

    def test_time_in_which_nothing_was_alive_does_not_count(self):
        top, root, env = self.prepare()
        self.go(root, env)
        self.assertEqual(self.clocks(top), 1)
        self.set_session(top, root, "worker", **STOPPED)                    # the advisor is alive: the run was alive
        self.assertEqual(self.run_json(root, ["--recover"], env)[0], 0)
        self.assertEqual(self.clocks(top), 1)
        for role in ("worker", "advisor"):
            self.set_session(top, root, role, **STOPPED)
        advisor = dict(env, RSEARCH_ROLE="advisor", RSEARCH_DIR=root)       # a session of the run cannot move the clocks
        self.assertEqual(self.run_json(root, ["--recover"], advisor)[0], 0)
        self.assertEqual(self.clocks(top), 1)
        for role in ("worker", "advisor"):
            self.set_session(top, root, role, **STOPPED)
        # From outside, after everything was dead. A transcript that grew is a sign of life: the clocks get back
        # only the time since the last one, not the hours in which a session worked without a check.
        logs = os.path.join(top, "cfg", "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(root)))
        os.makedirs(logs)
        for role, hours in (("worker", 5), ("advisor", 2)):
            path = os.path.join(logs, self.manifest(root)["roles"][role]["session_id"] + ".jsonl")
            with open(path, "w") as f:
                f.write("{}\n")
            os.utime(path, (time.time() - hours * 3600,) * 2)
        self.assertEqual(self.run_json(root, ["--recover"], env)[0], 0)
        self.assertEqual(self.clocks(top), 2)
        last = [line for line in self.gate_log(top) if line.startswith("clock ")][-1].split()
        self.assertEqual(last[-2], "--alive-until")
        self.assertAlmostEqual(int(last[-1]), time.time() - 2 * 3600, delta=10)

    # ------------------------------------------------------------------------------------- which sessions are ours

    def test_list_errors_never_create_a_session(self):
        for flag in ("FAKE_NATIVE_LIST_ERROR", "FAKE_NATIVE_LIST_MALFORMED", "FAKE_NATIVE_LIST_EMPTY"):
            top, root, env = self.prepare(extra_env={flag: "1"})
            code, data, out = self.run_json(root, ["--go"], env)
            self.assertEqual(code, 1, (flag, out))
            self.assertEqual(self.counters(top).get("bg"), None, flag)
            for name in ("sessions.json", "settings-worker.json"):
                self.assertFalse(os.path.exists(os.path.join(root, ".rsearch", "runtime", name)), flag)

    def test_the_list_can_be_an_object_with_one_list(self):
        top, root, env = self.prepare(extra_env={"FAKE_NATIVE_LIST_SHAPE": "object"})
        self.go(root, env)
        self.assertEqual(self.counters(top).get("bg"), 2)
        with mock.patch.object(run, 'cli', return_value='{"diagnostics": []}'):
            with self.assertRaisesRegex(run.Fail, 'unknown JSON shape'):
                run.list_sessions(None)

    def test_only_the_sessions_of_this_project_are_stopped(self):
        top, root, env = self.prepare()
        self.go(root, env)
        managed = {s["name"]: s for s in self.fake(top)["sessions"]}
        foreground = dict(row(names(root)["worker"], root, "fore-uuid", native_id="97"), kind="interactive")
        self.patch_fake(top, lambda d: d["sessions"].extend([
            row("unrelated-session", root, "other-uuid", native_id="99"),
            row(names(root)["worker"], os.path.join(top, "elsewhere"), "away-uuid", native_id="98"), foreground]))
        code, data, out = self.run_json(root, ["--stop"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual({x["native_id"] for x in data["stopped"]}, {s["id"] for s in managed.values()})
        sessions = {s["sessionId"]: s for s in self.fake(top)["sessions"]}
        self.assertEqual([sessions[k]["state"] for k in ("other-uuid", "away-uuid", "fore-uuid")], ["working"] * 3)
        self.assertEqual(sessions[managed[names(root)["worker"]]["sessionId"]]["state"], "stopped")
        stops = self.calls(top, "stop")
        self.assertTrue(all(c.get("paused_present") is True for c in stops), stops)     # PAUSED was written first

    def test_two_live_sessions_with_our_name_are_not_touched_but_dead_history_picks_live(self):
        top, root, env = self.prepare()
        self.go(root, env)
        self.patch_fake(top, lambda d: d["sessions"].append(row(names(root)["worker"], root, "twin-uuid", native_id="50")))
        code, data, out = self.run_json(root, ["--recover"], env)
        self.assertEqual(code, 1, out)
        self.assertIn("more than one live session", data["error"])
        self.assertEqual(self.counters(top).get("resume"), None)
        # If the older entry is dead and only one live entry remains, pick the unique live entry cleanly
        def kill_first(d):
            for s in d["sessions"]:
                if s["name"] == names(root)["worker"] and s["sessionId"] != "twin-uuid":
                    s.update(STOPPED)
        self.patch_fake(top, kill_first)
        # A retained dead row can even share the short native ID. Don't let it hide the live process.
        self.patch_fake(top, lambda d: d['sessions'].append(dict(row(names(root)['worker'], root, 'history', native_id='50'), **STOPPED)))
        code, data, out = self.run_json(root, ["--status"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual((data["sessions"]["worker"]["live"], data["sessions"]["worker"]["session_id"]), (True, "twin-uuid"))
        code, data, out = self.run_json(root, ["--recover"], env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.manifest(root)["roles"]["worker"]["session_id"], "twin-uuid")

    def test_the_session_id_that_the_cli_chose_is_kept(self):
        top, root, env = self.prepare(extra_env={"FAKE_NATIVE_IGNORE_SESSION_ID": "1"})
        self.go(root, env)
        call = self.calls(top, "bg")[0]
        self.assertNotEqual(call["requested_session_id"], call["actual_session_id"])
        actual = {s["name"]: s["sessionId"] for s in self.fake(top)["sessions"]}
        self.assertEqual(self.manifest(root)["roles"]["worker"]["session_id"], actual[names(root)["worker"]])
        self.go(root, env)                                         # found again by name: no second pair
        self.assertEqual((self.counters(top).get("bg"), len(self.fake(top)["sessions"])), (2, 2))

    def test_a_session_that_changed_its_directory_is_found_by_its_id(self):
        top, root, env = self.prepare()
        self.go(root, env)
        os.makedirs(os.path.join(top, "moved"))
        self.patch_fake(top, lambda d: [s.update(cwd=os.path.join(top, "moved")) for s in d["sessions"]])
        data = self.go(root, env)
        self.assertEqual({x["action"] for x in data["started"]}, {"adopted"})
        self.assertEqual((self.counters(top).get("bg"), len(self.fake(top)["sessions"])), (2, 2))

    def test_a_session_with_our_name_that_is_not_recorded_is_resumed_not_doubled(self):
        top, root, env = self.prepare()
        self.patch_fake(top, lambda d: d.update(next_id=5, sessions=[
            dict(row(names(root)["worker"], root, "22222222-2222-2222-2222-222222222222", native_id="4"), **STOPPED)]))
        data = self.go(root, env)
        self.assertEqual([(x["role"], x["action"]) for x in data["started"]], [("worker", "resumed"), ("advisor", "created")])
        self.assertEqual(self.calls(top, "resume")[0]["requested_session_id"], "22222222-2222-2222-2222-222222222222")
        self.assertEqual(len(self.fake(top)["sessions"]), 2)

    def test_a_missing_cli_or_a_bad_manifest_starts_nothing(self):
        top, root, env = self.prepare(extra_env={"RSEARCH_CLI": "/no/such/native-cli"})
        code, data, out = self.run_json(root, ["--go"], env)
        self.assertEqual(code, 2, out)
        self.assertIn("cannot run", data["error"])
        for text, message in (("{not json", "cannot read"), ('{"version": 1, "root": "/elsewhere", "roles": {}}', "another directory"),
                              ('{"roles": {"reviewer": {}}}', "not a session manifest")):
            top, root, env = self.prepare()
            os.makedirs(os.path.join(root, ".rsearch", "runtime"))
            with open(os.path.join(root, ".rsearch", "runtime", "sessions.json"), "w", encoding="utf-8") as f:
                f.write(text)
            code, data, out = self.run_json(root, ["--go"], env)
            self.assertEqual(code, 1, out)
            self.assertIn(message, data["error"])
            self.assertEqual(self.counters(top).get("bg"), None)

    def test_one_command_at_a_time_starts_sessions(self):
        top, root, env = self.prepare()
        self.go(root, env)
        with open(os.path.join(root, ".rsearch", "runtime", "sessions.lock"), "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            p = subprocess.run([sys.executable, "-B", RUN, root, "--go", "--json"], env=env, cwd=root, timeout=60,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("session lock", p.stdout)
        self.assertEqual((self.counters(top).get("bg"), len(self.fake(top)["sessions"])), (2, 2))

    def test_a_check_that_runs_does_not_hold_back_a_stop(self):
        top, root, env = self.prepare()
        self.go(root, env)
        with open(os.path.join(env["RSEARCH_HOME"], "runs", root_hash(root), "lockfile"), "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)             # the lock that a check of the gate holds
            p = subprocess.run([sys.executable, "-B", RUN, root, "--stop", "--json"], env=env, cwd=root, timeout=60,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.counters(top).get("stop"), 2)

    # -------------------------------------------------------------------------- what a session is started with

    def test_files_of_a_start(self):
        top, root, env = self.prepare()
        self.go(root, env)
        runtime = os.path.join(root, ".rsearch", "runtime")
        self.assertEqual(sorted(os.listdir(runtime)), ["advisor-brief.md", "sessions.json", "sessions.lock",
                                                       "settings-advisor.json", "settings-worker.json"])
        with open(os.path.join(root, ".claude", "rules", "rsearch.md"), encoding="utf-8") as f:
            rules = f.read()
        with open(os.path.join(runtime, "advisor-brief.md"), encoding="utf-8") as f:
            brief = f.read()
        for text in (rules, brief):
            self.assertIn(root, text)
            self.assertIsNone(re.search(r"\{[A-Z_]+\}", text), "a placeholder was not filled")
        for phrase in ("CronCreate", "every 30 minutes", "7 days", "--status", "--recover", "SendMessage", "watch.json",
                       names(root)["worker"], os.path.join(BIN, "rsearch-search"), "okr-check accept"):
            self.assertIn(phrase, brief)
        self.assertLess(brief.index("--status"), brief.index("--recover"))
        for phrase in ("pipeline", "rsearch-search score", "LESSONS.md", "maintenance-complete", "trash",
                       names(root)["advisor"], os.path.realpath(root) + ".rsearch-copies"):
            self.assertIn(phrase, rules)
        worker, advisor = self.calls(top, "bg")
        self.assertIn(".claude/rules/rsearch.md", worker["prompt"])
        self.assertTrue(advisor["prompt"].startswith("# rsearch advisor session"))

    def test_settings_of_the_two_sessions(self):
        top, root, env = self.prepare()
        self.go(root, env)
        home, real = os.path.realpath(env["RSEARCH_HOME"]), os.path.realpath(root)
        settings = {}
        for role in ("worker", "advisor"):
            with open(os.path.join(root, ".rsearch", "runtime", "settings-%s.json" % role), encoding="utf-8") as f:
                settings[role] = s = json.load(f)
            self.assertEqual(s["env"]["RSEARCH_ROLE"], role)
            self.assertEqual((s["env"]["RSEARCH_HOME"], s["env"]["RSEARCH_DIR"], s["env"]["RSEARCH_RUN"]),
                             (home, real, root_hash(root)))
            self.assertEqual(s["worktree"], {"bgIsolation": "none"})
            self.assertEqual(s["permissions"]["allow"], [])
            self.assertEqual(s["permissions"]["deny"][:5], ["Bash(rm *)", "Bash(rmdir *)", "Bash(git clean *)",
                                                            "Bash(git reset --hard *)", "AskUserQuestion"])
            self.assertIn('"permissionDecision": "allow"', s["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
            text = json.dumps(s)
            for word in ("defaultMode", "bypassPermissions", "crossSessionInbound", "hasTrustDialogAccepted", "RSEARCH_RUN_ROLE"):
                self.assertNotIn(word, text)
            self.assertIn("okr-check hook start --dir " + real, s["hooks"]["SessionStart"][0]["hooks"][0]["command"])
            for event in ('Stop', 'SessionStart'):
                wakes = [h for g in s['hooks'][event] for h in g['hooks'] if h.get('asyncRewake')]
                self.assertEqual(len(wakes), 1)
                self.assertIn('okr-check hook wake --dir ' + real, wakes[0]['command'])
            alert, = s['hooks']['PostToolUse'][0]['hooks']
            self.assertIn('okr-check hook alert --dir ' + real, alert['command'])
            # No alert file: even a missing interpreter must not interfere with a normal tool call.
            self.assertEqual(subprocess.run(['/bin/sh', '-c', alert['command'].replace(sys.executable, '/absent')],
                                            stdin=subprocess.DEVNULL, timeout=3).returncode, 0)
        worker, advisor = settings["worker"], settings["advisor"]
        self.assertTrue(worker["ultracode"])
        self.assertEqual(worker["workflowSizeGuideline"], "unrestricted")
        self.assertEqual(worker["env"]["CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS"], "128")
        stop = worker["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertIn("okr-check hook stop --dir " + real, stop)
        self.assertIn("exit 2", stop)
        control = os.path.join(real, ".rsearch")
        self.assertEqual(worker["permissions"]["deny"][5:], [
            "Edit(/%s/**)" % home, "Edit(/%s/OKR.md)" % control, "Edit(/%s/STATUS.md)" % control,
            "Edit(/%s/ADVISOR.md)" % control, "Edit(/%s/evidence/**)" % control, "Edit(/%s/.claude/rules/rsearch.md)" % real])
        self.assertEqual(len(advisor["permissions"]["deny"]), 5)
        for key in ("ultracode", "workflowSizeGuideline"):
            self.assertNotIn(key, advisor)
        self.assertNotIn('hook stop', str(advisor['hooks']['Stop']))
        self.assertIn("--brief", advisor["hooks"]["SessionStart"][0]["hooks"][0]["command"])

    def test_only_proven_generated_policy_is_staged(self):
        top, root, env = self.prepare()
        self.go(root, env)
        meta = Path(root) / '.rsearch'
        runtime = meta / 'runtime'
        worker = runtime / 'settings-worker.json'
        manifest = runtime / 'sessions.json'
        # A pre-sampler installation has no receipts. An exact public settings rendering is known.
        old = self.manifest(root)
        for record in old['roles'].values():
            del record['generated_policy']
        manifest.write_text(json.dumps(old))
        with mock.patch.dict(os.environ, env, clear=True):
            ctx = run.Ctx(root, run.load_config(root), run.Opts())
            settings = run.settings_for(ctx, 'worker', monitored=False)
        worker.write_text(json.dumps(settings, ensure_ascii=False, indent=1, sort_keys=True) + '\n')
        self.assertEqual(self.run_json(root, ['--status'], env)[1]['sessions']['worker']['generated_policy']
                         ['files']['settings']['state'], 'drift')
        code, data, out = self.run_json(root, ['--recover'], env)
        self.assertEqual(code, 0, out)
        self.assertIn('controlled reload', data['messages'][0]['text'])
        self.assertIn('PostToolUse', json.loads(worker.read_text())['hooks'])
        before = tree(root)
        with mock.patch.object(run, 'now', return_value='next poll'):
            self.assertEqual(self.run_json(root, ['--recover'], env)[1]['messages'], [])
            status = self.run_json(root, ['--status'], env)[1]['sessions']['worker']
        self.assertEqual(status['generated_policy']['live_settings'], 'reload_required')
        self.assertEqual(tree(root), before)  # not even mtime changes on a repeat recovery
        # With receipts, real config drift is managed. Hand-edited settings, even on a dead role, aren't.
        (meta / 'config.json').write_text(json.dumps({'workflow': {'size': 'small'}}))
        self.assertEqual(self.run_json(root, ['--recover'], env)[0], 0)
        self.assertEqual(json.loads(worker.read_text())['workflowSizeGuideline'], 'small')
        worker.write_text('{"permissions": {"deny": ["Edit"]}}\n')
        before = worker.read_bytes()
        self.set_session(top, root, 'worker', **STOPPED)
        code, data, out = self.run_json(root, ['--recover'], env)
        self.assertEqual(code, 1, out)
        self.assertIn('locally edited', data['error'])
        self.assertEqual(worker.read_bytes(), before)
        self.assertEqual((self.calls(top, 'stop'), self.calls(top, 'resume')), ([], []))

    def test_unrecognized_or_linked_documents_do_not_get_replaced(self):
        top, root, env = self.prepare()
        external = Path(top) / 'other rules'
        external.mkdir()
        (external / 'rsearch.md').write_text('owner rules')
        (Path(root) / '.claude').mkdir()
        (Path(root) / '.claude' / 'rules').symlink_to(external)
        runtime = Path(root) / '.rsearch' / 'runtime'
        runtime.mkdir()
        (runtime / 'advisor-brief.md').write_text('custom brief')
        code, data, out = self.run_json(root, ['--go'], env)
        self.assertEqual(code, 1, out)
        self.assertIn('symbolic link', data['error'])
        self.assertIn('locally edited', data['error'])
        self.assertFalse(self.calls(top, 'bg'))
        self.assertEqual((external / 'rsearch.md').read_text(), 'owner rules')
        self.assertEqual((runtime / 'advisor-brief.md').read_text(), 'custom brief')
        self.assertEqual(list(runtime.glob('settings-*.json')), [])

    def test_the_stop_hook_as_it_is_written_into_the_settings(self):
        top, root, env = self.prepare(recorded=False, locked=False)
        with open(os.path.join(root, ".rsearch", "OKR.md"), "w", encoding="utf-8") as f:
            f.write("# OKR\n\n## KR1 the work is there\n- check: `test -f done.txt`\n\n## Rules\n- budget: 2h\n")
        plain = {k: v for k, v in env.items() if not k.startswith(("RSEARCH_", "FAKE_"))}
        locked = subprocess.run([sys.executable, "-B", os.path.join(BIN, "okr-check"), "lock", root], timeout=60,
                                env=dict(plain, RSEARCH_HOME=env["RSEARCH_HOME"]), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(locked.returncode, 0, locked.stdout)
        env.pop("RSEARCH_OKR_CHECK")                               # the real gate from here on
        self.assertEqual(self.go(root, env)["status"], "WORKING")
        with open(os.path.join(root, ".rsearch", "runtime", "settings-worker.json"), encoding="utf-8") as f:
            settings = json.load(f)
        command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]

        def stop(text):                                            # as Claude Code runs it: in the session's environment
            return subprocess.run(["bash", "-c", text], input="{}", env=dict(plain, **settings["env"]), cwd=root,
                                  timeout=60, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        blocked = stop(command)
        self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
        self.assertIn("this stop is blocked", blocked.stdout)
        self.assertIn("KR1", blocked.stderr)
        # a gate that cannot run at all must keep the session working, not let it stop
        for broken in (stop(command.replace(os.path.join(BIN, "okr-check"), "/no/such/okr-check")),
                       stop(command.replace(sys.executable + " -B", "/no/such/python -B"))):
            self.assertEqual(broken.returncode, 2, broken.stdout + broken.stderr)
            self.assertIn("this stop is blocked", broken.stdout)
        self.assertIn("the Stop hook failed (exit 127)", broken.stderr)
        with open(os.path.join(root, "done.txt"), "w") as f:
            f.write("done\n")
        done = stop(command)                                       # the KR is met now: the session can stop
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        code, data, out = self.run_json(root, ["--status"], env)
        self.assertEqual(data["status"], "DONE")

    def test_the_older_layout_keeps_its_goal_at_the_root_and_lets_the_worker_write_its_records(self):
        top, root, env = self.prepare(control_goal=False)
        self.go(root, env)
        real = os.path.realpath(root)
        self.assertTrue(os.path.isfile(os.path.join(root, ".rsearch", "runtime", "sessions.json")))
        with open(os.path.join(root, ".rsearch", "runtime", "settings-worker.json"), encoding="utf-8") as f:
            deny = json.load(f)["permissions"]["deny"]
        self.assertIn("Edit(/%s/OKR.md)" % real, deny)
        self.assertIn("Edit(/%s/.rsearch/evidence/**)" % real, deny)
        self.assertNotIn("Edit(/%s/.rsearch/**)" % real, deny)            # it once closed all of .rsearch to the worker
        with open(os.path.join(root, ".claude", "rules", "rsearch.md"), encoding="utf-8") as f:
            self.assertIn("The goal documents are in %s." % real, f.read())

    def test_permission_mode_auto(self):
        top, root, env = self.prepare(config="permission_mode: auto\n")
        self.go(root, env)
        self.assertEqual([c["permission_mode"] for c in self.calls(top, "bg")], ["auto", "auto"])

    def test_a_new_session_gets_nothing_of_the_session_that_started_it(self):
        top, root, env = self.prepare(extra_env={"RSEARCH_ROLE": "worker", "RSEARCH_DIR": "/elsewhere", "CLAUDE_CODE_SSE_PORT": "1234",
                                                 "CLAUDE_CODE_SESSION_ID": "s-1", "CLAUDE_MESSAGE_SOCKET": "/tmp/sock",
                                                 "crossSessionInbound": "1"},
                                      config='gateway:\n  base_url: "http://gateway.example"\n')
        del env["RSEARCH_ROLE"]                 # the role guard refuses --go from a session; here the caller is the user
        self.go(root, env)
        for call in self.calls(top, "bg"):
            seen = call["env"]["names"]
            for name in ("RSEARCH_ROLE", "RSEARCH_DIR", "RSEARCH_HOME", "RSEARCH_RUN", "CLAUDE_CODE_SSE_PORT",
                         "CLAUDE_CODE_SESSION_ID", "CLAUDE_MESSAGE_SOCKET", "crossSessionInbound"):
                self.assertNotIn(name, seen)
            self.assertEqual(call["env"]["values"]["ANTHROPIC_BASE_URL"], "http://gateway.example")
            self.assertEqual(call["env"]["values"]["CLAUDE_CONFIG_DIR"], os.path.join(top, "cfg"))
            self.assertTrue(call["settings"]["readable"])
        self.assertFalse([n for n in os.listdir(os.path.join(root, ".rsearch", "runtime")) if "token" in n or "message" in n])

    def test_workspace_not_trusted_is_a_clear_error_without_a_trust_marker(self):
        top, root, env = self.prepare(extra_env={"FAKE_NATIVE_TRUST_ERROR": "1"})
        code, data, out = self.run_json(root, ["--go"], env)
        self.assertEqual(code, 2, out)
        self.assertIn("not trusted", data["error"])
        self.assertEqual(self.counters(top).get("bg"), 1)       # the start was tried once, and refused
        for d, _, files in os.walk(root):
            for name in files:
                self.assertNotIn("trust", name.lower())
                with open(os.path.join(d, name), "rb") as f:
                    self.assertNotIn(b"hasTrustDialogAccepted", f.read())

    def test_a_session_of_a_run_cannot_start_or_stop_a_run(self):
        top, root, env = self.prepare()
        os.makedirs(os.path.join(top, "other"))
        worker = dict(env, RSEARCH_ROLE="worker", RSEARCH_DIR=root)
        for args in (["--go"], ["--stop"], ["--recover"], ["--wait"]):
            self.assertEqual(self.run_json(root, args, worker)[0], 2, args)
        self.assertEqual(self.run_json(root, ["--status"], worker)[0], 0)
        advisor = dict(env, RSEARCH_ROLE="advisor", RSEARCH_DIR=root)
        for args in (["--go"], ["--stop"], ["--wait"]):
            self.assertEqual(self.run_json(root, args, advisor)[0], 2, args)
        self.assertEqual(self.run_json(root, ["--recover"], advisor)[0], 1)      # allowed; there is just no session yet
        self.assertEqual(self.run_json(root, ["--recover"], dict(advisor, RSEARCH_DIR=os.path.join(top, "other")))[0], 2)
        self.assertEqual(self.run_json(root, ["--go"], dict(env, RSEARCH_RUN="x"))[0], 2)    # a command of a session
        self.assertEqual(set(self.counters(top)), {"agents"})      # --status listed the sessions; nothing else ran

    # ---------------------------------------------------------------------------------------- --status and --wait

    def test_status_writes_nothing_and_is_the_default(self):
        top, root, env = self.prepare(status="REVIEW")
        before = tree(root)
        for args in (["--status"], []):
            code, data, out = self.run_json(root, args, env)
            self.assertEqual(code, 0, out)
            self.assertEqual((data["status"], data["locked"], data["paused"]), ("REVIEW", True, False))
            self.assertEqual(data["sessions"]["worker"]["state"], "not started")
            self.assertEqual(data["sessions"]["advisor"]["fallback_model"], "sonnet")
        self.assertEqual(tree(root), before)
        self.assertEqual((self.counters(top).get("bg"), self.checks(top)), (None, 0))
        code, out, err = self.run_main(root, [], env)
        for line in ("paused: no", "goal: locked", "status: REVIEW", "worker: not started"):
            self.assertIn(line, out)

    def test_status_says_for_how_long_a_session_wrote_nothing(self):
        top, root, env = self.prepare()
        self.go(root, env)
        sid = self.manifest(root)["roles"]["worker"]["session_id"]
        logs = os.path.join(top, "cfg", "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(root)))
        agent = os.path.join(logs, sid, "subagents", "workflows", "wf_1", "agent-a.jsonl")
        os.makedirs(os.path.dirname(agent))
        for path, minutes in ((os.path.join(logs, sid + ".jsonl"), 50), (agent, 20)):
            with open(path, "w") as f:
                f.write("{}\n")
            os.utime(path, (time.time() - minutes * 60,) * 2)
        code, data, out = self.run_json(root, ["--status"], env)
        self.assertEqual(code, 0, out)
        self.assertAlmostEqual(data["sessions"]["worker"]["quiet_minutes"], 20, delta=0.5)   # its agent wrote last
        self.assertIsNone(data["sessions"]["advisor"]["quiet_minutes"])
        self.assertTrue(data["sessions"]["worker"]["live"])

    def test_status_reports_a_list_error_and_stop_still_pauses(self):
        top, root, env = self.prepare()
        self.go(root, env)
        broken = dict(env, FAKE_NATIVE_LIST_ERROR="1")
        code, data, out = self.run_json(root, ["--status"], broken)
        self.assertEqual(code, 1, out)
        self.assertIn("list failed", data["list_error"])
        code, data, out = self.run_json(root, ["--stop"], broken)
        self.assertEqual(code, 1, out)
        self.assertTrue(os.path.exists(os.path.join(root, ".rsearch", "runtime", "PAUSED")))
        self.assertEqual(self.counters(top).get("stop"), None)

    def test_owner_starts_one_detached_sampler_and_advisor_never_starts_it(self):
        top, root, env = self.prepare()
        self.go(root, env)  # in-process fixture: sessions exist; no sampler yet
        starts = Path(env['FAKE_GATE_LOG'] + '.samplers')

        def invoke(mode, extra=None):
            p = subprocess.run([sys.executable, '-B', RUN, root, mode, '--json'], cwd=root, env=env | (extra or {}),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8)
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            return json.loads(p.stdout)

        self.assertFalse(invoke('--recover', {'RSEARCH_ROLE': 'advisor', 'RSEARCH_DIR': root})['watchdog_live'])
        self.assertFalse(starts.exists())
        self.assertTrue(invoke('--recover')['watchdog_live'])
        self.assertTrue(invoke('--go')['watchdog_live'])
        self.assertTrue(invoke('--status')['watchdog']['live'])
        self.assertEqual(len(starts.read_text().splitlines()), 1)
        self.stop_sampler(root)
        self.assertTrue(invoke('--go')['watchdog_live'])  # new owner go replaces the exited sampler
        self.assertTrue(invoke('--recover')['watchdog_live'])
        self.assertEqual(len(set(starts.read_text().splitlines())), 2)
        self.assertEqual((len(self.calls(top, 'bg')), self.calls(top, 'resume'), self.calls(top, 'stop')), (2, [], []))
        self.assertTrue(all(c['argv'] == ['agents', '--json', '--all'] for c in self.calls(top, 'agents')))

    def test_wait_reports_independent_lane_observations_without_a_gate_check(self):
        top, root, env = self.prepare()
        self.go(root, env)
        home = Path(env['RSEARCH_HOME']) / 'runs' / root_hash(root)
        now = time.time()
        state = dict(last_status='WORKING', cycle=1, cycle_start=now-7200, progress={'at': now, 'what': 'advice'})
        (home / 'state.json').write_text(json.dumps(state))
        lanes = {k: dict(contract=[k, None, True], since=t, best=value, value=value, met=False, title=k,
                         sampled_at=now, detail='local receipt', wait=False)
                 for k, t, value in [('KR1', now-7200, 0), ('KR2', now, 3)]}
        (home / 'output-health.json').write_text(json.dumps(dict(cycle=1, version=1, cycle_start=state['cycle_start'],
                                                                 lanes=lanes, checked_at=now)))
        before = tree(root), tree(home)
        code, status, out = self.run_json(root, ['--status'], env)
        self.assertEqual(code, 0, out)
        self.assertEqual(status['health']['lanes']['KR2']['value'], 3)
        self.assertEqual([a['kr'] for a in status['health']['alerts']], ['KR1'])
        self.assertEqual(status['watchdog'], dict(last_check_at=now, live=False, wake_armed={'worker': False, 'advisor': False}))
        self.assertIsNone(status['last_real_progress'])  # advice isn't output
        self.assertEqual((tree(root), tree(home)), before)
        listed = len(self.calls(top, 'agents'))
        p = self.popen(root, ['--wait'], env)
        try:
            end = time.monotonic() + 5
            while len(self.calls(top, 'agents')) == listed:
                self.assertLess(time.monotonic(), end, 'wait never observed the sessions')
                time.sleep(.04)
            self.record(env, root, 'DONE')
            out, _ = p.communicate(timeout=5)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        self.assertEqual(p.returncode, 0, out)
        self.assertIn('NO_OUTPUT KR1', out)
        self.assertNotIn('NO_OUTPUT KR2', out)
        self.assertEqual((self.checks(top), self.calls(top, 'resume')), (0, []))

    def test_wait_ends_with_the_goal_and_runs_no_check(self):
        top, root, env = self.prepare()
        self.go(root, env)
        p = self.popen(root, ["--wait"], env)
        try:
            time.sleep(0.5)
            self.assertIsNone(p.poll())
            self.record(env, root, "DONE")
            out, _ = p.communicate(timeout=10)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("DONE", out)
        self.assertEqual((self.counters(top).get("stop"), self.checks(top)), (None, 0))

    def test_status_reports_real_progress_and_scored_candidates(self):
        top, root, env = self.prepare()
        self.go(root, env)
        state_path = os.path.join(env["RSEARCH_HOME"], "runs", root_hash(root), "state.json")
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({"last_status": "WORKING",
                       "real_progress": {"number": 1, "at": time.time() - 90 * 60, "what": "KR1 70 -> 72"}}, f)
        meta = Path(root) / '.rsearch'
        for name in ('candidates', 'batches'):
            (meta / name).mkdir()
        spec = {'objective': {'maximize': 'quality'}, 'search_space': {'recipe': ['base']}}
        (meta / 'batches' / 'batch.json').write_text(json.dumps({'search_spec': {'text': json.dumps(spec)}}))
        for name, receipt in (('a', {'status': 'completed', 'rows': [{'id': 'KR1', 'value': 0}]}),
                              ('b', {'status': 'completed', 'rows': []}), ('c', {'status': 'running'})):
            (meta / 'candidates' / f'{name}.json').write_text(json.dumps({'id': name, 'batch_id': 'batch'}))
            directory = meta / 'candidate-evidence' / name
            directory.mkdir(parents=True)
            (directory / 'eval.json').write_text(json.dumps(receipt))
        code, data, out = self.run_json(root, ["--status"], env)
        self.assertEqual(code, 0, out)
        self.assertAlmostEqual(data["real_progress_quiet_minutes"], 90, delta=0.5)
        self.assertEqual(data["scored_candidates"], 1)
        self.assertEqual(data["last_real_progress"], "KR1 70 -> 72")

    def test_wait_starts_again_what_dies_and_goes_on_after_an_error(self):
        top, root, env = self.prepare()
        self.go(root, env)
        self.set_session(top, root, "worker", **STOPPED)
        p = self.popen(root, ["--wait"], dict(env, FAKE_NATIVE_RESUME_ERROR="1"))
        try:
            deadline = time.time() + 10
            while time.time() < deadline and len(self.calls(top, "resume")) < 3:
                time.sleep(0.1)
            self.assertGreaterEqual(len(self.calls(top, "resume")), 3, "wait gave up after a failed start")
            self.assertIsNone(p.poll())
            with open(os.path.join(root, ".rsearch", "runtime", "PAUSED"), "w", encoding="utf-8") as f:
                f.write("paused\n")
            out, _ = p.communicate(timeout=10)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(p.returncode, 3, out)
        self.assertEqual(out.count("resume failed"), 1, out)       # the same error is said once

    def test_a_signal_ends_wait_and_not_the_sessions(self):
        top, root, env = self.prepare()
        self.go(root, env)
        p = self.popen(root, ["--wait"], env)
        try:
            time.sleep(0.6)
            self.assertIsNone(p.poll(), "wait ended before the signal")
            p.send_signal(signal.SIGINT)
            out, _ = p.communicate(timeout=10)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(p.returncode, 130, out)
        self.assertIn("detached", out)
        self.assertEqual(self.counters(top).get("stop"), None)
        self.assertEqual([s["state"] for s in self.fake(top)["sessions"]], ["working", "working"])


if __name__ == "__main__":
    print("test root:", BASE)
    unittest.main(verbosity=1)
