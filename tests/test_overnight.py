"""Replay the overnight standstill and the 10:41 partial failure; no model, GPU or network."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'
GOAL = '''## Objective
Train and evaluate independently; don't ever modify the evaluation dataset.
## KR1 training
- check: `test -f train.complete`
- signal: `cat train.receipt`
## KR2 evaluation
- check: `test -f eval.complete`
- signal: `cat eval.receipt`
## KR3 guard
- check: `true`
## 规则
- review: 2
- patience: 6h
'''


class Overnight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'goal'
        self.meta = self.root / '.rsearch'; self.meta.mkdir(parents=True)
        self.runtime = self.meta / 'runtime'
        self.env = dict(PATH=os.environ['PATH'], HOME=tmp.name, RSEARCH_LOGIN_ENV='0',
                        RSEARCH_PYTHON=sys.executable, RSEARCH_POLL='.10', PYTHONDONTWRITEBYTECODE='1')
        # Only read-only listing of existing live roles is allowed in these fixtures.
        fake = Path(tmp.name) / 'native.py'
        fake.write_text('''import json, pathlib, sys
p=pathlib.Path.cwd()
if sys.argv[1:] == ['--','agents','--json','--all']: print((p/'native.json').read_text())
else:
    with (p/'unexpected-action').open('a') as f: print(sys.argv[1:],file=f)
    sys.exit(9)
''')
        self.env['RSEARCH_CLI'] = f'{sys.executable} -I {fake}'
        (self.meta / 'OKR.md').write_text(GOAL)
        self.receipt('train', 0); self.receipt('eval', 0)
        self.cli('okr-check', 'lock', self.root)
        self.state_path, = (self.meta / 'state' / 'runs').glob('*/state.json')
        self.events = self.state_path.with_name('events.log')
        self.runtime.mkdir(exist_ok=True)
        self.roles = ('worker', 'advisor', 'flower')
        roles = {r: {'name': f'rs-{self.state_path.parent.name}-{r}', 'session_id': r} for r in self.roles}
        (self.runtime / 'sessions.json').write_text(json.dumps({'root': str(self.root), 'roles': roles}))
        (self.root / 'native.json').write_text(json.dumps([dict(name=v['name'], sessionId=r, id=r, cwd=str(self.root),
            pid=i+50, kind='background', state='working') for i,(r,v) in enumerate(roles.items())]))

    def cli(self, command, *args, rc=0, body=None, role=None):
        env = dict(self.env, RSEARCH_ROLE=role) if role else self.env
        res = subprocess.run([sys.executable, '-B', BIN / command, *map(str, args)], cwd=self.root, env=env,
                             text=True, capture_output=True, input=json.dumps(body or {}), timeout=12)
        self.assertEqual(res.returncode, rc, res.stdout + res.stderr)
        return res

    def receipt(self, lane, count, **fields):
        (self.root / f'{lane}.receipt').write_text(json.dumps(dict(count=count, **fields)))

    def tick(self):
        return json.loads(self.cli('okr-check', 'patrol', self.root).stdout)

    def age(self, minutes):
        st = json.loads(self.state_path.read_text()); at = time.time() - minutes * 60
        for lane in st['lanes'].values(): lane['since'] = at
        snap_path = self.state_path.with_name('output-health.json')
        if snap_path.exists():
            snap = json.loads(snap_path.read_text()); snap['cycle_start'] = at
            for lane in snap['lanes'].values(): lane['since'] = at
            snap_path.write_text(json.dumps(snap))
        st['cycle_start'] = at
        self.state_path.write_text(json.dumps(st))

    def status(self):
        return json.loads(self.cli('rsearch-run', self.root, '--status', '--json').stdout)

    def test_overnight_no_output_then_one_lane_moves(self):
        self.tick(); self.age(480)
        (self.meta / 'ADVISOR.md').write_text('New advice, more audits and a queued listener.')
        p = self.tick(); self.assertEqual(set(p['lanes']), {'KR1','KR2'})
        self.assertEqual([a['reason'] for a in p['alerts']], ['NO_OUTPUT'] * 2)
        self.tick(); self.assertEqual(self.events.read_text().count('\tNO_OUTPUT\t'), 2)
        self.receipt('train', 1); p = self.tick()
        self.assertEqual([a['kr'] for a in p['alerts']], ['KR2'])
        self.assertGreaterEqual(p['lanes']['KR2']['quiet_minutes'], 479)
        self.assertEqual(p['lanes']['KR1']['quiet_minutes'], 0)
        self.assertIn('watch-cleared\tKR1', self.events.read_text())
        self.receipt('eval', 1); self.assertEqual(self.tick()['state'], 'OK')
        self.assertEqual((self.runtime / 'watchdog-alert.json').read_text(), '')

    def test_counterfactual_numpy_failure_without_replacement(self):
        self.tick()
        failed_at = time.time() - 19 * 60
        failed = dict(state='failed', attempt='train-2', evidence='receipts/train-2', detail='numpy has no attribute product')
        self.receipt('train', 0, **failed, since=failed_at)
        self.receipt('eval', 0, state='queued', attempt='eval-8', evidence='receipts/eval-8', detail='config receipt verified')
        p = self.tick(); a, = p['alerts']; self.assertEqual((a['kr'], a['reason'],a['owner']), ('KR1','REPAIR_OVERDUE','worker'))
        self.assertIn('numpy', a['detail']); self.assertEqual(a['evidence'], 'receipts/train-2')
        self.assertEqual(p['lanes']['KR2']['value'], 0)
        # Signing a plan, observing the same failed attempt again, or progressing evaluation is not a training restart.
        (self.meta / 'ADVISOR.md').write_text('Agreed to pin numpy, no receipt yet.')
        self.receipt('eval', 1); self.receipt('train', 0, **failed, since=time.time()); self.assertEqual(self.tick()['alerts'][0]['since'], failed_at)
        self.receipt('train', 0); self.assertEqual(self.tick()['state'], 'REPAIR_OVERDUE')
        self.receipt('train', 0, state='running', attempt='train-2', evidence='stale readback'); self.assertEqual(self.tick()['state'],'REPAIR_OVERDUE')
        self.receipt('train', 0, state='running', attempt='train-1', evidence='old/one', since=failed_at-600)
        self.assertEqual(self.tick()['state'], 'REPAIR_OVERDUE')
        self.age(80); self.receipt('train', 0, state='queued', attempt='train-3', evidence='receipts/train-3', since=time.time())
        p=self.tick(); self.assertEqual(p['lanes']['KR1']['state'], 'NO_OUTPUT')  # retry != optimizer step
        self.receipt('train', 1); self.assertEqual(self.tick()['lanes']['KR1']['state'], 'PENDING')

    def test_fault_clears_on_same_attempt_progress_and_completion(self):
        self.tick()
        self.receipt('eval', 0, state='failed', attempt='native:svc-1', evidence='launch/eval_runner.json',
                     detail='stopped_reconcile_before_resume')
        self.assertEqual(self.tick()['lanes']['KR2']['state'], 'REPAIR_REQUIRED')
        # Unchanged count, stale running readback without since, or cross-scope count cannot clear the fault.
        self.receipt('eval', 0); self.assertEqual(self.tick()['lanes']['KR2']['state'], 'REPAIR_REQUIRED')
        self.receipt('eval', 0, state='running', attempt='native:svc-1', evidence='launch/eval_runner.json')
        self.assertEqual(self.tick()['lanes']['KR2']['state'], 'REPAIR_REQUIRED')
        self.receipt('eval', 4, scope='smoke'); self.assertEqual(self.tick()['lanes']['KR2']['state'], 'REPAIR_REQUIRED')
        # Real same-scope progress on the same resumable attempt clears repair immediately.
        self.receipt('eval', 135, state='observed', attempt='native:svc-1', evidence='launch/eval_runner.json',
                     detail='135/1080 complete')
        p = self.tick()
        self.assertEqual(p['lanes']['KR2']['state'], 'PENDING')
        self.assertEqual(p['lanes']['KR2']['value'], 135)
        self.assertIn('135/1080', p['lanes']['KR2']['detail'])
        # Same-attempt succeeded (even without since) also clears an active fault.
        self.receipt('eval', 135, state='failed', attempt='native:svc-1', evidence='launch/eval_runner.json',
                     detail='transient error')
        self.assertEqual(self.tick()['lanes']['KR2']['state'], 'REPAIR_REQUIRED')
        self.receipt('eval', 135, state='succeeded', attempt='native:svc-1', evidence='launch/eval_runner.json',
                     detail='all done')
        self.assertEqual(self.tick()['lanes']['KR2']['state'], 'PENDING')

    def test_failure_immediate_then_overdue_even_without_more_input(self):
        self.receipt('train', 0, state='failed', attempt='one', evidence='logs/one', detail='one of eight joined')
        self.assertEqual(self.tick()['state'], 'REPAIR_REQUIRED'); self.tick()
        snap_path = self.state_path.with_name('output-health.json')
        s = json.loads(snap_path.read_text()); s['lanes']['KR1']['fault']['since'] -= 16*60
        snap_path.write_text(json.dumps(s))
        self.assertEqual(self.tick()['state'], 'REPAIR_OVERDUE'); self.tick()
        for reason in ('REPAIR_REQUIRED','REPAIR_OVERDUE'):
            self.assertEqual(self.events.read_text().count('\t'+reason+'\t'),1)
        res = self.cli('okr-check','hook','alert','--dir',self.root,role='worker',body={'session_id':'s'})
        self.assertIn('REPAIR_OVERDUE',json.loads(res.stdout)['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.cli('okr-check','hook','alert','--dir',self.root,body={'session_id':'s'}).stdout,'')
        self.assertTrue(self.cli('okr-check','hook','alert','--dir',self.root,body={'session_id':'advisor'}).stdout)
        (self.runtime / 'PAUSED').touch()
        self.assertEqual(self.tick()['state'],'PAUSED')
        self.assertEqual(self.cli('okr-check','hook','alert','--dir',self.root,body={'session_id':'paused'}).stdout,'')

    def test_monitor_wait_reviews_handoffs_once_not_once_per_row(self):
        self.receipt('eval', 1080, state='running', attempt='A', evidence='eval.receipt', stage='infer_drained')
        self.tick()
        monitor = {'background_tasks': [{'type': 'monitor', 'name': 'watch B ready', 'status': 'running'}]}
        def stop(rc):
            return self.cli('okr-check', 'hook', 'stop', '--dir', self.root, rc=rc, role='worker', body=monitor)
        self.assertIn('Before waiting, check every lane', stop(2).stderr)
        stop(0)  # no requirement to obtain flow/advisor approval
        self.receipt('eval', 1081, state='running', attempt='A', evidence='eval.receipt', stage='infer_drained')
        self.tick(); stop(0)  # judge wrote a row; do not spin
        monitor['background_tasks'][0].update(type='workflow', name='A judging')
        self.receipt('eval', 1081, state='queued', attempt='B', evidence='eval.receipt', stage='deploying')
        self.tick(); self.assertIn('Before waiting, check every lane', stop(2).stderr); stop(0)
        self.assertEqual(json.loads(self.state_path.read_text())['last_status'], 'WORKING')
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_stage_transition_wakes_idle_worker_while_judging_continues(self):
        # No incident and no cron: the sampler sees A's inference finish while the judge is still busy.
        def sample(count, stage):
            self.receipt('eval', count, state='running', attempt='A', evidence='eval.receipt', stage=stage)
            self.tick()
        sample(1080, 'inferring')
        workflow = {'background_tasks': [{'type': 'workflow', 'name': 'judge', 'status': 'running'}]}
        for rc in (2, 0):
            self.cli('okr-check', 'hook', 'stop', '--dir', self.root, role='worker', body=workflow, rc=rc)
        sample(1081, 'infer_drained')
        wake = self.cli('okr-check', 'hook', 'wake', '--dir', self.root, role='worker', rc=2)
        self.assertIn('Stage transition detected', wake.stderr)
        self.assertNotIn('okr-check ack', wake.stderr)
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_each_entry_into_review_wakes_the_advisor_once(self):
        def gate(*done):
            for lane in ('train', 'eval'):
                (self.root / f'{lane}.complete').unlink(missing_ok=True)
            for lane in done:
                (self.root / f'{lane}.complete').touch()
            self.cli('okr-check', self.root)
        def listen(role):
            proc = subprocess.Popen([sys.executable, '-B', BIN / 'okr-check', 'hook', 'wake', '--dir', self.root],
                                    cwd=self.root, env=dict(self.env, RSEARCH_ROLE=role), text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.addCleanup(proc.kill)
            proc.stdin.write('{}'); proc.stdin.close()
            return proc
        gate('train', 'eval')
        first = listen('advisor')
        self.assertEqual(first.wait(timeout=10), 2)
        self.assertIn('Entered REVIEW', first.stderr.read())
        self.assertEqual(listen('worker').wait(timeout=10), 0)
        # The same entry is not repeated; the armed listener waits for the next one.
        waiting = listen('advisor')
        time.sleep(.5)
        self.assertIsNone(waiting.poll())
        gate('train')
        gate('train', 'eval')
        self.assertEqual(waiting.wait(timeout=10), 2)
        self.assertIn('Entered REVIEW', waiting.stderr.read())

    def test_approval_blocks_only_its_lane_and_workflow_is_not_output(self):
        self.receipt('train',0,state='blocked',attempt='restricted',detail='needs owner decision',evidence='request/one')
        self.receipt('eval',2); self.assertEqual(self.tick()['alerts'][0]['owner'],'advisor')
        self.receipt('eval',3); self.assertEqual(self.tick()['state'],'BLOCKED')
        res=self.cli('okr-check','hook','stop','--dir',self.root,rc=2,role='worker',
                     body={'background_tasks':[{'type':'workflow','name':'eval configuration','status':'running'}]})
        self.assertIn('BLOCKED KR1',res.stderr)
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_go_arms_watchdog_even_when_outer_ui_never_runs_again(self):
        self.tick(); self.age(480)
        self.addCleanup(self.stop_supervisor)
        self.cli('rsearch-run',self.root,'--go','--json')
        end=time.monotonic()+6
        while '\tNO_OUTPUT\t' not in self.events.read_text() and time.monotonic()<end: time.sleep(.04)
        self.assertEqual(self.events.read_text().count('\tNO_OUTPUT\t'),2)
        self.cli('rsearch-run',self.root,'--recover','--json'); report=self.status()
        self.assertTrue(report['watchdog']['live']); self.assertEqual(report['health']['state'],'NO_OUTPUT')
        self.assertTrue(all(role['live'] for role in report['sessions'].values()))
        self.assertFalse((self.root/'unexpected-action').exists())

    def stop_supervisor(self):
        (self.runtime/'PAUSED').touch()
        path=self.runtime/'watchdog.lock'
        if path.exists():
            with path.open('r') as f:
                end=time.monotonic()+6
                while True:
                    try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); return
                    except BlockingIOError:
                        if time.monotonic()>=end: self.fail('detached test watchdog did not exit after PAUSED')
                        time.sleep(.04)

    def test_slow_acceptance_does_not_block_incident_sampling(self):
        self.receipt('train', 0, state='failed', attempt='train-2', evidence='logs/2', detail='startup error')
        before = self.state_path.read_bytes()
        with self.state_path.with_name('lockfile').open('a+') as slow:
            fcntl.flock(slow, fcntl.LOCK_EX)
            self.assertEqual(self.tick()['state'], 'REPAIR_REQUIRED')
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertIn('REPAIR_REQUIRED', (self.runtime/'watchdog-alert.json').read_text())

    def test_wait_reports_both_stalls_without_model_or_gate_stop(self):
        self.tick()
        self.age(480)
        self.addCleanup(self.stop_supervisor)
        proc = subprocess.Popen([sys.executable, '-B', BIN/'rsearch-run', self.root, '--wait'],
                                cwd=self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            end = time.monotonic()+5
            while not (self.runtime/'watchdog-alert.json').exists() and time.monotonic() < end:
                time.sleep(.04)
        finally:
            (self.runtime/'PAUSED').touch()
            out, err = proc.communicate(timeout=6)
        self.assertEqual(proc.returncode, 3, out+err)
        self.assertIn('NO_OUTPUT KR1', out)
        self.assertIn('NO_OUTPUT KR2', out)
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_legacy_human_state_recalculates_and_resumes_autonomously(self):
        st = json.loads(self.state_path.read_text())
        st['last_status'] = 'HUMAN'
        self.state_path.write_text(json.dumps(st))
        self.addCleanup(self.stop_supervisor)
        resp = self.cli('rsearch-run', self.root, '--recover', '--json', rc=0)
        data = json.loads(resp.stdout)
        self.assertEqual(data['status'], 'WORKING')
        self.assertEqual({(s['role'], s['action']) for s in data['started']}, {(r, 'adopted') for r in self.roles})
        self.assertEqual(self.status()['status'], 'WORKING')
        self.assertNotEqual(self.status()['health']['state'], 'LEGACY_HOLD')
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_asleep_frontend_idle_worker_wakes_and_claims(self):
        # Only --go is called by the launcher. No frontend cron, SendMessage or worker tool call
        # drives discovery. Exercise the actual commands installed in both roles' native settings.
        self.tick(); self.age(480)
        entries = json.loads((self.root/'native.json').read_text())
        for entry in entries:
            entry.update(status='idle', state='done')
        (self.root/'native.json').write_text(json.dumps(entries))
        self.addCleanup(self.stop_supervisor)
        self.cli('rsearch-run', self.root, '--go', '--json')
        def native(role, event='Stop'):
            cfg=json.loads((self.runtime/f'settings-{role}.json').read_text())
            wake, = [h for g in cfg['hooks'][event] for h in g['hooks'] if h.get('asyncRewake')]
            return subprocess.run(wake['command'], shell=True, input=json.dumps({'session_id':role}),
                                  cwd=self.root, env={**self.env, **cfg['env']}, text=True, capture_output=True, timeout=5)
        res=native('worker', 'SessionStart')  # exit 2 is the harness contract for waking the idle role
        self.assertEqual(res.returncode, 2, res.stderr); self.assertIn('NO_OUTPUT KR1', res.stderr)
        alerts=self.status()['health']['alerts']; train, ev=alerts
        self.assertEqual(train['handoff']['state'], 'UNCLAIMED')  # delivery is not pickup
        self.assertIn(train['id'], res.stderr)
        self.cli('okr-check','ack',self.root,train['id'],'--note','A receipt is held for a scoped release; check the owner response',
                 '--recheck-min','15',role='worker')
        h=self.status()['health']['alerts'][0]['handoff']
        self.assertEqual((h['by'], h['state'], h['due_at']-h['at']), ('worker','CLAIMED',900))
        # Independent evaluation has still been unclaimed since overnight. Advisor wakes for that
        # incident, not for the claimed training line; a claim never grants permission or starts work.
        res=native('advisor'); self.assertEqual(res.returncode,2,res.stderr)
        self.assertIn(ev['id'],res.stderr); self.assertNotIn(train['id'],res.stderr)
        self.cli('okr-check','ack',self.root,ev['id'],'--note','Investigate native service readback',role='advisor')
        self.receipt('eval',1)
        self.assertEqual([a['kr'] for a in self.tick()['alerts']],['KR1'])
        self.assertEqual(self.status()['health']['lanes']['KR1']['value'],0)
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_receiver_already_idle_before_failure_takes_ownership(self):
        # Fake only the CLI's event dispatcher and responder. No --wait loop, foreground calls to
        # patrol/ack or model turn. The real detached sampler, generated Stop hook, and ack CLI run.
        self.addCleanup(self.stop_supervisor)
        self.tick(); self.cli('rsearch-run',self.root,'--go','--json')
        responder = '''import json, os, re, subprocess, sys
from pathlib import Path
cfg=json.loads(Path('.rsearch/runtime/settings-worker.json').read_text())
os.environ.update(cfg['env'])
h, = [h for group in cfg['hooks']['Stop'] for h in group['hooks'] if h.get('asyncRewake')]
w=subprocess.run(h['command'], shell=True, input='{"session_id":"idle-fixture"}', text=True, capture_output=True, timeout=10)
assert w.returncode == 2, (w.returncode, w.stderr)
incident, = set(re.findall(r'KR1-[a-f0-9]{16}', w.stderr))
subprocess.run([sys.executable,'-B',sys.argv[1],'ack',os.getcwd(),incident,'--note',
                'Confirmed data release is outstanding; review the scoped receipt in 10 minutes','--recheck-min','10'], check=True)
'''
        proc=subprocess.Popen([sys.executable,'-IB','-c',responder,str(BIN/'okr-check')], cwd=self.root,
                              env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            end=time.monotonic()+7
            while not self.status()['watchdog']['wake_armed']['worker']:
                self.assertLess(time.monotonic(),end,'idle hook did not arm'); time.sleep(.04)
            # An independent platform receipt arrives while the foreground remains asleep.
            self.receipt('train',0,state='failed',attempt='last-attempt',since=time.time(),evidence='train.receipt',detail='init failed')
            out,err=proc.communicate(timeout=8)
            self.assertEqual(proc.returncode,0,out+err)
            a,=self.status()['health']['alerts']
            self.assertEqual((a['handoff']['by'],a['handoff']['state'],a['handoff']['due_at']-a['handoff']['at']),('worker','CLAIMED',600))
            self.assertEqual((a['reason'],a['value']),('REPAIR_REQUIRED',0))
            self.assertFalse((self.root/'unexpected-action').exists())
        finally:
            (self.runtime/'PAUSED').touch()
            if proc.poll() is None:
                proc.communicate(timeout=12)

    def test_ack_waits_for_a_short_concurrent_sampling_tick(self):
        self.receipt('train',0,state='failed',attempt='failure',evidence='train.receipt',detail='loader failure')
        a,=self.tick()['alerts']
        with self.state_path.with_name('patrol.lock').open('a+') as tick:
            fcntl.flock(tick,fcntl.LOCK_EX)
            proc=subprocess.Popen([sys.executable,'-B',BIN/'okr-check','ack',self.root,a['id'],'--note','Inspect loader receipt'],
                                  cwd=self.root,env=dict(self.env,RSEARCH_ROLE='worker'),stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,text=True)
            time.sleep(.25)
        out,err=proc.communicate(timeout=8)
        self.assertEqual(proc.returncode,0,out+err)
        self.assertEqual(json.loads(out)['state'],'CLAIMED')

    def test_restart_arrives_between_alarm_and_ack(self):
        # Replay Beijing platform timestamps, not the time a listener or step_signals was last written.
        from datetime import datetime
        epoch=lambda t:datetime.fromisoformat('2026-11-22T'+t+'+08:00').timestamp()
        failed, restarted=epoch('10:27:22'),epoch('10:40:52')
        self.assertEqual(restarted-failed,810)
        shift = time.time() - restarted - 60  # preserve receipt intervals on any CI clock
        failed += shift; restarted += shift
        self.tick(); self.age(480)
        self.receipt('train',0,state='failed',attempt='instance-2',since=failed,evidence='receipts/instance-2',detail='numpy.product')
        bad=self.tick()['alerts'][0]
        self.receipt('train',0,state='queued',attempt='instance-3',since=restarted,evidence='receipts/restart',detail='start accepted')
        # No intervening patrol. ack MUST sample again instead of acting on the 10:10 projection.
        rejected=self.cli('okr-check','ack',self.root,bad['id'],'--note','would retry',role='worker',rc=1)
        self.assertIn('no longer current',rejected.stderr)
        p=self.status()['health']; self.assertEqual(p['lanes']['KR1']['execution'],'queued')
        self.assertEqual((p['lanes']['KR1']['attempt'],p['lanes']['KR1']['value']), ('instance-3',0))
        self.assertNotIn('REPAIR',p['lanes']['KR1']['state']); self.assertIn('do not duplicate',p['alerts'][0]['next_action'])
        self.assertEqual(p['lanes']['KR2']['state'],'NO_OUTPUT')
        self.assertFalse((self.root/'unexpected-action').exists())

    def test_receipt_timeline_in_locked_probes(self):
        self.tick(); self.age(480)
        p = self.tick()
        self.assertEqual(p['lanes']['KR2']['state'], 'NO_OUTPUT')
        t0 = time.time() - 60
        self.receipt('train', 0, state='failed', attempt='arm-1', evidence='receipts/fail.json',
                     detail='numpy has no attribute product', since=t0)
        failure = self.tick()['alerts'][0]
        self.assertIn('numpy', failure['detail'])
        self.receipt('train', 0, state='queued', attempt='arm-2', scope='smoke', evidence='receipts/retry.json', since=t0 + 10)
        p = self.tick(); tr = p['lanes']['KR1']
        self.assertEqual((tr['attempt'], tr['value'], tr['execution']), ('arm-2', 0, 'queued'))
        self.assertNotIn('REPAIR', tr['state'])
        self.assertEqual(p['lanes']['KR2']['state'], 'NO_OUTPUT')
        self.receipt('train', 4, state='running', attempt='arm-2', scope='smoke', evidence='receipts/smoke.json',
                     metrics={'smoke_steps': 4}, since=t0 + 20)
        p = self.tick(); self.assertEqual(p['lanes']['KR1']['metrics']['smoke_steps'], 4)
        self.receipt('train', 6, state='running', attempt='arm-3', scope='formal', evidence='receipts/formal.json',
                     metrics={'formal_steps': 6}, since=t0 + 30)
        p = self.tick(); self.assertEqual(p['lanes']['KR1']['metrics']['formal_steps'], 6)
        self.assertEqual(p['lanes']['KR2']['state'], 'NO_OUTPUT')
        self.assertFalse((self.root / 'unexpected-action').exists())

    def test_unknown_source_is_not_no_work_or_a_reason_to_submit(self):
        self.tick(); self.age(480)
        self.receipt('train',None,state='unknown',stage='formal',detail='current instance log missing',metrics={'formal_steps':None})
        p=self.tick(); lane=p['lanes']['KR1']; self.assertEqual(lane['state'],'SIGNAL_UNKNOWN')
        self.assertIsNone(lane['value']); self.assertEqual(lane['metrics'],{'formal_steps':None})
        self.assertEqual(p['lanes']['KR2']['state'],'NO_OUTPUT')
        self.assertIn('does not authorize resubmission',p['alerts'][0]['next_action'])
        self.cli('okr-check','try',self.root)  # an honest, typed unknown is a valid contract

    def test_invalid_signal_cannot_be_locked(self):
        draft = Path(self.cli('okr-check','draft',self.root).stdout.strip())
        (draft/'OKR.md').write_text(GOAL.replace('cat train.receipt', 'echo invalid-metric'))
        for action in ('try', 'lock'):
            res = self.cli('okr-check',action,self.root,rc=1)
            self.assertIn('KR1 signal:',res.stderr)
        self.assertEqual(self.state_path.with_name('current').read_text().strip(), '1')

    def test_done_and_locked_evidence(self):
        self.tick(); self.age(480)
        # Unlocked edits to the source cannot change a monitored command or hide an alarm.
        (self.meta/'OKR.md').write_text(GOAL.replace('cat train.receipt','echo 12345'))
        self.assertEqual(self.tick()['lanes']['KR1']['value'],0)
        (self.root/'train.complete').touch(); (self.root/'eval.complete').touch()
        self.cli('okr-check', self.root)
        self.cli('okr-check', 'accept', self.root, rc=1)  # Main coordinates; never signs for Advisor.
        self.cli('okr-check', 'accept', self.root, role='advisor')
        self.assertEqual(self.tick()['state'],'DONE'); self.assertFalse((self.runtime/'watchdog-alert.json').read_text())


if __name__ == '__main__': unittest.main()
