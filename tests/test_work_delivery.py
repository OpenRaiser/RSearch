"""Durable Main → primary Worker delivery. Only local receipts and a fake native CLI."""
import json
import os
import shlex
import signal
import subprocess
import tempfile
import unittest

from test_governance import FakeNativeProject
from rsearch_handoff import armed
from rsearch_lib import run_id


class WorkDelivery(FakeNativeProject):
    def setUp(self):
        super().setUp()
        self.init_and_lock()
        (self.root / 'inspection.txt').write_text('Local inspection complete; no external work performed.\n')

    def start_roles(self):
        go = json.loads(self.run_bin('rsearch-run', self.root, '--go', '--main-session', 'main-win', '--json').stdout)
        self.assertEqual((go['locked'], go['status']), (True, 'WORKING'))
        return next(row for row in go['started'] if row['role'] == 'worker')

    def work(self, verb, *args, rc=0, **actor):
        res = self.run_bin('rsearch-work', verb, self.root, *args, '--json', rc=rc, **actor)
        if rc == 0:
            return json.loads(res.stdout)

    def offer(self, key, goal=None, **opts):
        return self.work('offer', key, '--goal', goal or f'Check {key} inputs', '--bounds', 'Local files only',
                         '--first', f'Inspect {key} manifest', **opts)

    def report(self, key, stage, *extra, evidence='inspection.txt', role='worker', **opts):
        return self.work('report', key, '--stage', stage, '--note', f'{stage}: see local receipt',
                         '--evidence', evidence, *extra, role=role, **opts)

    def assert_record(self, record, key, state):
        self.assertEqual((record['id'], record['state']), (key, state), record)

    def assert_orders(self, rows, expected):
        self.assertCountEqual([(r['id'], r['state']) for r in rows], expected.items())

    def native_calls(self):
        path = self.tmp / 'calls'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def arm_idle_worker(self, worker):
        settings = json.loads((self.runtime / 'settings-worker.json').read_text())
        wake, = [h for group in settings['hooks']['Stop'] for h in group['hooks'] if h.get('asyncRewake')]
        sid = worker['session_id']
        with tempfile.TemporaryFile(mode='w+', dir=self.tmp) as event:
            json.dump({'hook_event_name': 'Stop', 'cwd': str(self.root), 'session_id': sid}, event)
            event.seek(0)
            hook = subprocess.Popen(wake['command'], shell=True, cwd=self.root, stdin=event,
                                    env={**self.env, **settings['env'], 'CLAUDE_CODE_SESSION_ID': sid},
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

        def reap():
            if hook.poll() is None:
                os.killpg(hook.pid, signal.SIGKILL)  # just this fixture's shell and its hook
            hook.communicate(timeout=3)
        self.addCleanup(reap)
        # Fixture-only readiness barrier, before any offers. No Main status/patrol drives delivery.
        self.wait_for(lambda: armed(self.root, 'worker') or hook.poll() is not None, 'Worker hook did not arm')
        if hook.poll() is not None:
            self.fail(f'Worker woke without work: {hook.communicate()}')
        return hook

    def test_full_inbox_two_offers_and_worker_replay(self):
        worker = self.start_roles()  # the only --go; no recover, patrol or Main listener
        entries = self.tmp / 'entries'
        roster = json.loads(entries.read_text())
        next(e for e in roster if e['sessionId'] == worker['session_id']).update(status='idle', state='done')
        entries.write_text(json.dumps(roster))
        hook = self.arm_idle_worker(worker)
        baseline = len(self.native_calls())
        train, evaluate = 'train-audit', 'eval-audit'
        self.assert_record(self.offer(train), train, 'open')
        # One optional nudge hits a FULL fake inbox; no nudge at all for the other offer.
        full = subprocess.run([*shlex.split(self.env['RSEARCH_CLI']), '--', 'send', worker['name'], train],
                              cwd=self.root, env=self.env, text=True, capture_output=True, timeout=3)
        self.assertNotEqual(full.returncode, 0)
        self.assertIn('FULL', full.stderr)
        self.assert_record(self.offer(evaluate), evaluate, 'open')
        self.assert_record(self.offer(train), train, 'open')  # lost command response; retry exactly once
        self.offer(train, 'Replace the original objective', rc='rejected')

        # Main goes idle here. Only the installed hook discovers work; waking is not a claim.
        out, err = hook.communicate(timeout=6)
        self.assertEqual(hook.returncode, 2, out + err)
        self.assertTrue(train in err or evaluate in err or 'rsearch-work' in err, err)
        rows = self.work('list', role='worker')['orders']
        self.assert_orders(rows, {train: 'open', evaluate: 'open'})
        for row in rows:
            self.assertEqual((row['goal'], row['bounds'], row['first']),
                             (f"Check {row['id']} inputs", 'Local files only', f"Inspect {row['id']} manifest"))
        self.assertFalse(any(a[0] == '--bg' for a in self.native_calls()[baseline:]), 'Main dispatched a lane')

        # Lose the Worker turn after native spawn, before recording progress. Its rerun adopts the same lane.
        starts = []
        for _ in range(2):
            self.assert_record(self.work('claim', train, role='worker'), train, 'claimed')
            res = self.run_bin('rsearch-run', self.root, '--spawn', train, '--scope', 'Inspect the training manifest',
                               '--json', role='worker')
            starts.append(json.loads(res.stdout)['started'][0])
        self.assertEqual([s['action'] for s in starts], ['created', 'adopted'])
        self.assertEqual(starts[0]['session_id'], starts[1]['session_id'])
        launches = [a[a.index('--name') + 1] for a in self.native_calls()[baseline:] if a[0] == '--bg']
        self.assertEqual(launches, [starts[0]['name']])  # the fake roster alone would hide a double launch
        self.assert_record(self.report(train, 'progress', '--lane', train), train, 'claimed')
        self.assert_record(self.work('claim', evaluate, role='worker'), evaluate, 'claimed')
        blocked = self.report(evaluate, 'blocked')
        self.assert_record(blocked, evaluate, 'claimed')
        self.assertEqual(blocked['owner'], worker['session_id'])
        self.assert_orders(self.work('list', role='worker')['orders'], {train: 'claimed', evaluate: 'claimed'})

    def test_evidence_backed_stage_reports_and_terminal_offer_replay(self):
        self.start_roles()
        key = 'sample-run'
        self.offer(key)
        self.assert_record(self.work('claim', key, role='worker'), key, 'claimed')
        self.report(key, 'done', evidence='nonexistent.txt', rc='rejected')
        (self.tmp / 'outside.txt').write_text('not project evidence')
        self.report(key, 'done', evidence='../outside.txt', rc='rejected')
        self.report(key, 'submitted', '--task-id', 'task-7', rc='rejected')  # IDs are a pair
        for stage in ('submitted', 'allocated', 'step', 'done'):
            evidence = f'{stage}.json'
            local = dict(stage=stage, task_id='task-7', instance_id='instance-3', steps=int(stage in ('step', 'done')))
            (self.root / evidence).write_text(json.dumps(local))
            record = self.report(key, stage, '--task-id', 'task-7', '--instance-id', 'instance-3', evidence=evidence)
            self.assert_record(record, key, 'done' if stage == 'done' else 'claimed')
            receipt = record['receipts'][-1]
            self.assertEqual((receipt['stage'], receipt['task_id'], receipt['instance_id']), (stage, 'task-7', 'instance-3'))
            self.assertEqual((receipt['note'], receipt['evidence']['path']), (f'{stage}: see local receipt', evidence))
        self.assert_record(self.offer(key), key, 'done')  # stale Main retry must not reopen work
        status = json.loads(self.run_bin('rsearch-run', self.root, '--status', '--json').stdout)
        self.assert_orders(status['work']['orders'], {key: 'done'})
        self.assertEqual(status['status'], 'WORKING')  # a done order is not OKR acceptance

    def test_list_and_status_neither_create_nor_consume_work(self):
        def snapshot():
            return {p.relative_to(self.root): (p.stat().st_ino, p.stat().st_mtime_ns,
                    p.read_bytes() if p.is_file() else None) for p in self.root.rglob('*')}

        def check(expected):
            before, calls = snapshot(), len(self.native_calls())
            self.assert_orders(self.work('list')['orders'], expected)
            status = json.loads(self.run_bin('rsearch-run', self.root, '--status', '--json').stdout)
            self.assert_orders(status['work']['orders'], expected)
            self.assertEqual(snapshot(), before)
            self.assertTrue(all(a == ['--', 'agents', '--json', '--all'] for a in self.native_calls()[calls:]))

        check({})  # lazy read must not even create queue files
        self.start_roles()
        self.offer('still-open')
        self.stop_sampler()  # exclude legitimate concurrent health-clock writes from the file comparison
        (self.runtime / 'PAUSED').unlink()
        check({'still-open': 'open'})

    def test_wrong_principal_or_project_cannot_mutate_orders(self):
        self.start_roles()
        key = 'owned-work'
        self.offer(key)
        self.run_bin('rsearch-run', self.root, '--spawn', 'specialist', '--scope', 'Check local inputs', role='worker')
        for role in ('worker', 'advisor', 'flower', 'worker-specialist'):
            with self.subTest(verb='offer', role=role):
                self.offer('not-from-main', role=role, rc='rejected')
        # Test claim while open and report while claimed, so lifecycle errors cannot mask missing authorization.
        invalid = [(role, {}) for role in (None, 'advisor', 'flower', 'worker-specialist')]
        invalid += [('worker', env) for env in (
            {'RSEARCH_ROLE': 'advisor'}, {'RSEARCH_DIR': str(self.tmp)}, {'RSEARCH_RUN': run_id(self.tmp)},
            {'RSEARCH_DIR': ''}, {'RSEARCH_RUN': ''}, {'CLAUDE_CODE_SESSION_ID': ''},
            {'CLAUDE_CODE_SESSION_ID': self.actor_env('advisor')['CLAUDE_CODE_SESSION_ID']})]
        for verb in ('claim', 'report'):
            for role, env in invalid:
                with self.subTest(verb=verb, role=role, binding=env):
                    actor = dict(role=role, extra_env=env, rc='rejected')
                    if verb == 'claim':
                        self.work('claim', key, **actor)
                    else:
                        self.report(key, 'done', **actor)
            if verb == 'claim':
                self.assert_orders(self.work('list')['orders'], {key: 'open'})
                self.assert_record(self.work('claim', key, role='worker'), key, 'claimed')
        self.assert_orders(self.work('list')['orders'], {key: 'claimed'})
        self.assert_record(self.report(key, 'done'), key, 'done')


if __name__ == '__main__':
    unittest.main()
