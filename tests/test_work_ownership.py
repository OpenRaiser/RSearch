"""Ownership changes, durable wake hints, and failure cases use only temporary local state."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess

from test_governance import FakeNativeProject
from rsearch_lib import run_home


class WorkOwnership(FakeNativeProject):
    def setUp(self):
        super().setUp()
        self.init_and_lock()
        self.run_bin('rsearch-run', self.root, '--go', '--main-session', 'test-main', '--json')
        (self.root / 'reconcile.txt').write_text('No new platform action; existing instance recorded locally.\n')

    def invoke(self, op, *args, **opts):
        result = self.run_bin('rsearch-work', op, self.root, *args, '--json', **opts)
        return json.loads(result.stdout) if result.returncode == 0 else None

    def offer(self, key='A', **opts):
        return self.invoke('offer', key, '--goal', 'Get an independent result', '--bounds', 'Use local receipts',
                           '--first', 'Trace the first observation', **opts)

    def test_transfer_fences_both_sessions_and_preserves_inflight_receipts(self):
        self.offer()
        old = self.invoke('claim', 'A', role='worker')['owner']
        args = ['A', '--stage', 'submitted', '--task-id', 'task-a', '--instance-id', 'instance-a',
                '--note', 'Accepted, not necessarily allocated', '--evidence', 'reconcile.txt']
        receipt = self.invoke('report', *args, role='worker')['receipts']
        manifest = self.runtime / 'sessions.json'
        m = json.loads(manifest.read_text()); m['roles']['worker']['session_id'] = 'new-worker'; manifest.write_text(json.dumps(m))
        new = dict(role='worker', extra_env={'CLAUDE_CODE_SESSION_ID': 'new-worker'})
        self.invoke('report', *args, role='worker', extra_env={'CLAUDE_CODE_SESSION_ID': old}, rc='rejected')
        self.assertEqual(self.invoke('list')['needs_transfer'], ['A'])
        self.invoke('claim', 'A', **new, rc='rejected')
        self.invoke('report', *args, **new, rc='rejected')
        tx = ['A', '--from-session', old, '--reason', 'Replacement after checking the existing instance',
              '--evidence', 'reconcile.txt']
        self.invoke('transfer', *tx, **new, rc='rejected')
        self.assertEqual(self.invoke('transfer', *tx)['state'], 'open')
        claimed = self.invoke('claim', 'A', **new)
        self.assertEqual((claimed['owner'], claimed['receipts']), ('new-worker', receipt))
        replay = self.invoke('transfer', *tx)
        self.assertEqual((replay['changed'], replay['state']), (False, 'claimed'))
        self.assertFalse(self.invoke('report', *args, **new)['changed'])

    def test_two_simultaneous_writers_same_request_only_one_creation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            out = list(pool.map(self.offer, ('one', 'one', 'two', 'two')))
        self.assertCountEqual([(v['id'], v['changed']) for v in out],
                              [('one', True), ('one', False), ('two', True), ('two', False)])

    def test_busy_hook_coalesces_does_not_ack_and_pause_holds(self):
        self.offer('alpha'); self.offer('beta')
        cfg = json.loads((self.runtime / 'settings-worker.json').read_text()); worker = self.actor_env('worker')
        hook = cfg['hooks']['PostToolUse'][0]['hooks'][0]['command']
        def after_tool(sid):
            proc = subprocess.run(hook, shell=True, input=json.dumps({'session_id': sid}), cwd=self.root,
                                  env={**self.env, **cfg['env'], **worker}, capture_output=True, text=True, timeout=6)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout
        note = after_tool(worker['CLAUDE_CODE_SESSION_ID'])
        self.assertIn('alpha', note); self.assertIn('beta', note)
        self.assertEqual(after_tool(worker['CLAUDE_CODE_SESSION_ID']), '')
        self.assertEqual({o['state'] for o in self.invoke('list')['orders']}, {'open'})
        (self.runtime / 'PAUSED').touch()
        self.assertNotIn('alpha', after_tool('another-turn'))
        self.offer('not-while-paused', rc='rejected'); self.invoke('claim', 'alpha', role='worker', rc='rejected')

    def test_new_cycle_does_not_replay_old_work_and_corruption_is_not_empty(self):
        self.offer(); st = Path(run_home(self.root)) / 'state.json'
        d = json.loads(st.read_text()); d['cycle'] += 1; st.write_text(json.dumps(d))
        self.assertFalse(self.invoke('list')['orders'])
        new = self.offer(); self.assertEqual(new['cycle'], d['cycle'])
        path = self.runtime / 'work' / str(d['cycle']) / 'A.json'; path.write_text('corrupt')
        self.offer(rc='rejected'); self.invoke('list', rc='rejected')
        self.assertEqual(path.read_text(), 'corrupt')
