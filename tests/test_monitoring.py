"""Output monitoring uses local receipts and the existing fake CLI; no model or network."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
from rsearch_health import apply_signal, health, parse_signal, track_lanes, watcher_live

GOAL = '''## Objective
Build the index and evaluate it independently.

## KR1 index ready
- check: `test -f index.done`
- signal: `cat index.json`

## KR2 evaluation complete
- check: `test -f eval.done`
- signal: `cat eval.json`

## KR3 preserve inputs
- check: `true`

## Rules
- review: 1
'''


class Clocks(unittest.TestCase):
    def setUp(self):
        self.st = dict(cycle=1, cycle_start=100, last_status='WORKING')
        krs = [dict(id=k, text=k, signal=k, target=None, wait=None, closed=None) for k in ('index', 'eval')]
        self.lanes = track_lanes(self.st, krs, 100)
        for key in self.lanes:
            self.reading(key, 100, 0)

    def reading(self, key, at, count, **receipt):
        apply_signal(self.lanes[key], parse_signal(json.dumps(dict(count=count, **receipt))), at)

    def test_progress_in_one_lane_does_not_clear_the_other(self):
        at = 100 + 8 * 3600
        self.assertEqual([a['reason'] for a in health(self.st, at=at)['alerts']], ['NO_OUTPUT'] * 2)
        self.reading('index', at, 1)
        remaining, = health(self.st, at=at)['alerts']
        self.assertEqual((remaining['kr'], remaining['quiet_minutes']), ('eval', 480))
        self.reading('eval', at, None, state='unknown', detail='receipt unavailable', metrics={'finished': None})
        missing, = health(self.st, at=at)['alerts']
        self.assertEqual(missing['reason'], 'SIGNAL_UNKNOWN')
        self.assertIsNone(missing['value'])

    def test_same_attempt_can_recover_without_resubmission(self):
        self.reading('eval', 120, 3, state='failed', attempt='job', evidence='job.json', since=120)
        self.reading('eval', 121, 3, state='running', attempt='job', evidence='job.json')
        self.reading('eval', 122, 20, scope='pilot')
        self.reading('eval', 123, 20, state='observed', attempt='other', evidence='other.json')
        self.assertEqual(health(self.st, at=123)['lanes']['eval']['state'], 'REPAIR_REQUIRED')
        self.reading('eval', 124, 4, state='observed', attempt='job', evidence='job.json')
        self.assertFalse(health(self.st, at=124)['alerts'])
        self.reading('eval', 125, 4, state='failed', attempt='job', evidence='job.json', since=125)
        self.reading('eval', 126, 4, state='succeeded', attempt='job', evidence='old.json', since=119)
        self.assertEqual(health(self.st, at=126)['lanes']['eval']['state'], 'REPAIR_REQUIRED')
        clock = self.lanes['eval']['since']
        self.reading('eval', 127, 4, state='succeeded', attempt='job', evidence='final.json')
        self.assertFalse(health(self.st, at=127)['alerts'])
        self.assertEqual(self.lanes['eval']['since'], clock)

    def test_new_running_transition_clears_a_hold_but_counts_do_not_authorize(self):
        self.reading('index', 120, 0, state='blocked', attempt='job', evidence='hold.json', since=120)
        self.reading('index', 121, 2)
        self.assertEqual(health(self.st, at=121)['lanes']['index']['state'], 'BLOCKED')
        self.reading('index', 122, 2, state='running', attempt='job', evidence='release.json', since=122)
        self.assertFalse(health(self.st, at=122)['alerts'])

    def test_replacement_receipt_is_not_output(self):
        self.reading('index', 120, 0, state='failed', attempt='first', evidence='first.json', since=120)
        initial, = health(self.st, at=121)['alerts']
        overdue, = health(self.st, at=120+900)['alerts']
        self.assertEqual((initial['reason'], overdue['reason']), ('REPAIR_REQUIRED', 'REPAIR_OVERDUE'))
        self.assertEqual(initial['id'], overdue['id'])
        self.reading('index', 930, 0, state='queued', attempt='second', evidence='second.json', since=930)
        self.reading('index', 950, 99, state='running', attempt='first', evidence='old.json', since=110)
        lane = health(self.st, at=950)['lanes']['index']
        self.assertEqual((lane['attempt'], lane['value'], lane['quiet_minutes']), ('second', 0, 14.2))
        self.assertFalse(health(self.st, at=950)['alerts'])


class MonitorCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'demo project'
        self.meta = self.root / '.rsearch'
        self.meta.mkdir(parents=True)
        self.runtime = self.meta / 'runtime'
        self.env = dict(PATH=os.environ['PATH'], HOME=tmp.name, RSEARCH_LOGIN_ENV='0', RSEARCH_POLL='0.1',
                        FAKE_NATIVE_STATE=str(Path(tmp.name) / 'cli.json'),
                        RSEARCH_CLI=shlex.join([sys.executable, '-IB', str(Path(__file__).with_name('fake_cli.py'))]))
        (self.meta / 'OKR.md').write_text(GOAL)
        self.report('index', count=0)
        self.report('eval', count=0)
        self.cli('okr-check', 'lock', self.root)

    def cli(self, command, *args, role=None, ok=True):
        env = dict(self.env, RSEARCH_ROLE=role, RSEARCH_DIR=str(self.root)) if role else self.env
        p = subprocess.run([sys.executable, '-B', BIN / command, *args], env=env, cwd=self.root,
                           input='', text=True, capture_output=True, timeout=15)
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p.stdout if ok else p.stderr

    def report(self, key, **data):
        (self.root / (key + '.json')).write_text(json.dumps(data))

    def test_invalid_probe_cannot_be_locked_but_missing_evidence_is_valid(self):
        draft = Path(self.cli('okr-check', 'draft', self.root).strip())
        (draft / 'OKR.md').write_text(GOAL.replace('cat index.json', 'echo not-a-counter'))
        for action in ('try', 'lock'):
            self.assertIn('KR1 signal:', self.cli('okr-check', action, self.root, ok=False))
        self.report('index', count=None, state='unknown', detail='no index receipt')
        p = json.loads(self.cli('okr-check', 'patrol', self.root))
        self.assertEqual(set(p['lanes']), {'KR1', 'KR2'})
        self.assertEqual(p['lanes']['KR1']['state'], 'SIGNAL_UNKNOWN')

    def test_stale_claim_is_refused_even_before_next_tick(self):
        since = time.time() - 1000
        self.report('index', count=0, state='failed', attempt='first', since=since, evidence='failure.json')
        a, = json.loads(self.cli('okr-check', 'patrol', self.root))['alerts']
        self.report('index', count=0, state='queued', attempt='second', since=since+810, evidence='retry.json')
        err = self.cli('okr-check', 'ack', self.root, a['id'], '--note', 'investigate failure', role='worker', ok=False)
        self.assertIn('no longer current', err)
        self.assertFalse((self.runtime / 'handoffs.json').exists())

    def test_handoff_has_one_responder_and_a_deadline(self):
        self.report('index', count=0, state='failed', attempt='first', since=time.time(), evidence='failure.json')
        a, = json.loads(self.cli('okr-check', 'patrol', self.root))['alerts']
        args = ('okr-check', 'ack', self.root, a['id'], '--note', 'inspect the failed input')
        first = json.loads(self.cli(*args, role='worker'))
        self.assertEqual(first, json.loads(self.cli(*args, role='worker')))
        self.assertIn('another responder', self.cli(*args, role='advisor', ok=False))
        records = self.runtime / 'handoffs.json'
        saved = json.loads(records.read_text())
        saved['KR1']['due_at'] = time.time() - 1
        records.write_text(json.dumps(saved))
        self.assertEqual(json.loads(self.cli(*args, role='advisor'))['by'], 'advisor')
        (self.runtime / 'PAUSED').touch()
        self.assertIn('no longer current', self.cli(*args, role='advisor', ok=False))

    def test_corrupt_handoff_is_not_an_unclaimed_incident(self):
        self.report('index', count=0, state='failed', attempt='job', evidence='error.json')
        a, = json.loads(self.cli('okr-check', 'patrol', self.root))['alerts']
        path = self.runtime / 'handoffs.json'
        path.write_text('{broken')
        p = json.loads(self.cli('okr-check', 'patrol', self.root))
        self.assertEqual(p['alerts'][0]['handoff']['state'], 'UNKNOWN')
        self.assertIn('unreadable', self.cli('okr-check', 'ack', self.root, a['id'], '--note', 'inspect receipt', role='advisor', ok=False))
        self.assertEqual(path.read_text(), '{broken')

    def test_acceptance_lock_does_not_delay_a_failure_signal(self):
        import fcntl
        state, = (self.meta / 'state' / 'runs').glob('*/state.json')
        before = state.read_bytes()
        self.report('index', count=0, state='failed', attempt='one', evidence='log.json')
        with state.with_name('lockfile').open('r') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = json.loads(self.cli('okr-check', 'patrol', self.root))
        self.assertEqual(p['state'], 'REPAIR_REQUIRED')
        self.assertEqual(state.read_bytes(), before)

    def stop_sampler(self):
        (self.runtime / 'PAUSED').touch()
        until = time.monotonic() + 5
        while watcher_live(self.runtime) and time.monotonic() < until:
            time.sleep(.05)
        self.assertFalse(watcher_live(self.runtime))

    def test_idle_role_is_woken_and_can_claim_without_a_foreground_patrol(self):
        self.cli('rsearch-run', self.root, '--go', '--json')
        self.addCleanup(self.stop_sampler)
        cfg = json.loads((self.runtime / 'settings-worker.json').read_text())
        wake, = [h for group in cfg['hooks']['Stop'] for h in group['hooks'] if h.get('asyncRewake')]
        proc = subprocess.Popen(['/bin/sh', '-c', wake['command']], cwd=self.root, env={**self.env, **cfg['env']},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            until = time.monotonic() + 5
            while not watcher_live(self.runtime, 'wake-worker.lock'):
                self.assertLess(time.monotonic(), until, 'worker wake hook did not arm')
                time.sleep(.02)
            self.report('index', count=0, state='failed', attempt='first', since=time.time(), evidence='failure.json')
            out, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 2, out + err)
            status = json.loads(self.cli('rsearch-run', self.root, '--status', '--json'))
            a, = status['health']['alerts']
            self.assertIn(a['id'], err)
            self.assertEqual(a['handoff']['state'], 'UNCLAIMED')
            h = json.loads(self.cli('okr-check', 'ack', self.root, a['id'], '--note', 'check input receipt',
                                    '--recheck-min', '10', role='worker'))
            self.assertEqual((h['by'], h['state'], h['due_at']-h['at']), ('worker', 'CLAIMED', 600))
            p = json.loads(self.cli('okr-check', 'patrol', self.root))
            self.assertEqual(p['alerts'][0]['reason'], 'REPAIR_REQUIRED')
            self.assertEqual(p['lanes']['KR1']['value'], 0)
        finally:
            if proc.poll() is None:
                (self.runtime / 'PAUSED').touch()
                proc.communicate(timeout=8)


if __name__ == '__main__':
    unittest.main()
