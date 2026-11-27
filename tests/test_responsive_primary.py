"""Drive the real generated primary hooks with no model, real job, or live workspace."""
import fcntl
import json
import subprocess
import sys
from pathlib import Path

from test_governance import FakeNativeProject
from rsearch_lib import run_home


class ResponsivePrimary(FakeNativeProject):
    def setUp(self):
        super().setUp()
        self.init_and_lock()
        self.run_bin('rsearch-run', self.root, '--go', '--main-session', 'main', '--json')

    def hook(self, role, tool, args, event='PreToolUse', **extra):
        conf = json.loads((self.runtime / f'settings-{role}.json').read_bytes())
        cmd = conf['hooks'][event][0]['hooks'][0]['command']
        actor = self.actor_env(role)
        payload = dict(hook_event_name=event, tool_name=tool, tool_input=args,
                       session_id=actor['CLAUDE_CODE_SESSION_ID'], cwd=str(self.root), **extra)
        return subprocess.run(cmd, shell=True, input=json.dumps(payload), cwd=self.root, timeout=5,
                              env={**self.env, **conf['env'], **actor}, capture_output=True, text=True)

    def work(self, cmd, *args, role=None):
        return json.loads(self.run_bin('rsearch-work', cmd, self.root, *args, '--json', role=role).stdout)

    def offer(self, key):
        return self.work('offer', key, '--goal', f'Handle {key}', '--bounds', 'Local fixture only', '--first', 'An evidence file')

    def spawn(self, slug):
        return json.loads(self.run_bin('rsearch-run', self.root, '--spawn', slug, '--scope', f'Own {slug} receipt',
                                       '--resource', slug, '--json', role='worker').stdout)['started'][0]

    def test_primary_pre_hook_rejects_wait_before_command_runs(self):
        self.offer('new-order')
        # Reproduce the actual foreground Python polling shape without ever running the poll.
        cmd = "python3.12 - <<'PY'\nimport time\nwhile not done():\n    time.sleep(15)\nPY"
        for tool, args in [('Bash', {'command': cmd, 'timeout': 1300000}), ('Bash', {'command': cmd}),
                           ('Bash', {'command': 'until test -s output; do sleep 4; done'}),
                           ('Bash', {'command': 'tail -F job.log'}), ('Bash', {'command': '/usr/bin/python3 -c "import time; time.sleep(90)"'}),
                           ('Bash', {'command': 'bash -c "until test -s result; do sleep 1; done"'}),
                           ('Bash', {'command': 'python3.12 /tmp/wait_for_result.py'}),
                           ('Bash', {'command': 'opaque-tool', 'timeout': 1300000}), ('TaskOutput', {'task_id': 'a'})]:
            with self.subTest(tool=tool,args=args):
                h=self.hook('worker',tool,args); self.assertEqual(h.returncode,2,h.stdout+h.stderr)
                self.assertEqual(h.stdout,'');self.assertIn('new-order',h.stderr);self.assertIn('--spawn',h.stderr)
        self.assertEqual(self.work('list')['orders'][0]['state'],'open')
        # Same permission policy for ordinary operations; no input rewrite or implicit background write.
        for tool,args in [('Bash',{'command':'rg "time.sleep" source.py'}), ('Bash',{'command':'sleep 0.1; stat receipt'}), ('Bash',{'command':'read-once; sleep .25s'}), ('Bash',{'command':'read-receipt','timeout':120000}),
                          ('Bash',{'command':'''python3.12 -c "print('time.sleep(90)')"'''}),
                          ('Bash',{'command':'python3.12 -c "import time; time.sleep(.05)"'}),
                          ('Bash',{'command':cmd,'run_in_background':True,'timeout':1300000}),
                          ('Monitor',{'command':'watch logs'}),('TaskOutput',{'task_id':'a','block':False}),('Read',{'file_path':'/x'})]:
            h=self.hook('worker',tool,args);self.assertEqual(h.returncode,0,h.stderr)
            out=json.loads(h.stdout)['hookSpecificOutput'];self.assertEqual(out['permissionDecision'],'allow');self.assertNotIn('updatedInput',out)
        self.assertEqual(self.hook('worker','Bash',{'command':cmd},agent_id='native-subagent').returncode,0)
        self.assertEqual(self.hook('advisor','Bash',{'command':cmd}).returncode,0)

    def test_legacy_guard_migrates_but_custom_permission_hook_is_preserved(self):
        from rsearch_policy import settings_bytes
        f = self.runtime/'settings-worker.json'; cfg=json.loads(f.read_bytes())
        pre=cfg['hooks']['PreToolUse'][0]['hooks'][0]; current=pre['command']; self.assertIn('rsearch_primary.py',current)
        pre['command']=current.split(' || exit 2; ',1)[1]  # exact previous generated image
        mfile=self.runtime/'sessions.json';m=json.loads(mfile.read_bytes()); del m['roles']['worker']['generated_policy']['files']['settings'];mfile.write_text(json.dumps(m));f.write_bytes(settings_bytes(cfg))
        def state():
            return json.loads(self.run_bin('rsearch-run',self.root,'--status','--json').stdout)['sessions']['worker']['generated_policy']['files']['settings']['state']
        self.assertEqual(state(),'drift'); pre['command']+=' # project hook'; f.write_bytes(settings_bytes(cfg));before=f.read_bytes()
        self.assertEqual(state(),'conflict');self.assertEqual(f.read_bytes(),before)

    def test_stage_worker_changes_only_its_owned_files_not_its_process(self):
        from rsearch_policy import digest, settings_bytes
        self.spawn('watch-a'); self.offer('in-flight'); order=self.work('claim','in-flight',role='worker')
        manifest=self.runtime/'sessions.json'; m=json.loads(manifest.read_bytes()); w=m['roles']['worker'];sid=w['session_id'];pol=w['generated_policy']
        settings=self.runtime/'settings-worker.json'; old=json.loads(settings.read_bytes()); hook=old['hooks']['PreToolUse'][0]['hooks'][0];hook['command']=hook['command'].split(' || exit 2; ',1)[1]
        settings.write_bytes(settings_bytes(old));pol['files']['settings']=pol['launch']['sha256']=digest(settings.read_bytes())
        brief=self.runtime/'worker-brief.md';brief.write_text('previous generated brief');pol['files']['brief']=digest(brief.read_bytes());manifest.write_text(json.dumps(m))
        peers={k:v for k,v in m['roles'].items() if k!='worker'}; entries=(self.tmp/'entries').read_bytes(); calls=self.tmp/'calls';pos=calls.stat().st_size
        custom=self.root/'.claude/rules/rsearch.md';custom.parent.mkdir(parents=True,exist_ok=True);custom.write_text('unrelated project-specific rule')
        res=json.loads(self.run_bin('rsearch-run',self.root,'--stage-worker',sid,'--json').stdout)
        self.assertCountEqual(res['changed'],['brief','settings']);self.assertEqual(res['live_settings'],'reload_required');self.assertIn('rsearch_primary.py',settings.read_text());self.assertIn('Stay responsive',brief.read_text())
        self.assertEqual(json.loads(self.run_bin('rsearch-run',self.root,'--stage-worker',sid,'--json').stdout)['changed'],[])
        after=json.loads(manifest.read_bytes());self.assertEqual({k:v for k,v in after['roles'].items() if k!='worker'},peers)
        self.assertEqual(after['roles']['worker']['session_id'],sid);self.assertEqual(after['roles']['worker']['generated_policy']['launch'],pol['launch']);self.assertEqual((self.tmp/'entries').read_bytes(),entries);self.assertEqual(custom.read_text(),'unrelated project-specific rule')
        actions=[json.loads(l) for l in calls.read_bytes()[pos:].splitlines()];self.assertTrue(all(a==['--','agents','--json','--all'] for a in actions),actions)
        self.assertEqual(self.work('list')['orders'][0]['owner'],order['owner'])

    def test_stage_requires_registered_main_exact_worker_and_no_hold(self):
        m=self.runtime/'sessions.json'; sid=json.loads(m.read_bytes())['roles']['worker']['session_id']; before=m.read_bytes(); f=self.runtime/'settings-worker.json'; original=f.read_bytes()
        def stage(s, rc=2, **kw):return self.run_bin('rsearch-run',self.root,'--stage-worker',s,'--json',rc=rc,**kw)
        stage(sid[:8]); stage(sid,extra_env={'CLAUDE_CODE_SESSION_ID':'not-main'}); stage(sid,role='advisor')
        (self.runtime/'PAUSED').touch();stage(sid,rc=3);(self.runtime/'PAUSED').unlink()
        roster=self.tmp/'entries'; rows=json.loads(roster.read_bytes());e=next(x for x in rows if x.get('sessionId')==sid);e.update(waitingFor='permission');roster.write_text(json.dumps(rows));stage(sid,rc=1)
        del e['waitingFor'];roster.write_text(json.dumps(rows));f.write_text('custom worker settings');stage(sid,rc=1);self.assertEqual(f.read_text(),'custom worker settings');self.assertEqual(m.read_bytes(),before)

    def test_pending_work_precedes_a_slow_gate_lock_at_stop(self):
        self.offer('accept-b-now')
        home = Path(run_home(self.root)); state = home / 'state.json'; before = state.read_bytes()
        with (home/'lockfile').open('a+') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            stop=self.run_bin('okr-check','hook','stop','--dir',self.root,role='worker',rc=2,
                              stdin=json.dumps({'background_tasks':[{'name':'A','type':'monitor','status':'running'}]}),
                              extra_env={'RSEARCH_LOCK_WAIT':'0'})
        self.assertIn('accept-b-now',stop.stderr);self.assertEqual(before,state.read_bytes())
        self.assertEqual(self.work('list')['orders'][0]['state'],'open')

    def test_accept_and_delegate_b_while_a_really_still_waits(self):
        self.offer('a'); a=self.work('claim','a',role='worker');owner=a['owner']
        # Execute a legitimate bounded poll under the specialist's generated settings; no inference or network.
        waiter=self.tmp/'waiter.py'
        waiter.write_text("from pathlib import Path\nimport time\nPath('watching').touch()\nend=time.monotonic()+12\nwhile not Path('finish-a').exists() and time.monotonic()<end: time.sleep(.03)\nraise SystemExit(0 if Path('finish-a').exists() else 1)\n")
        call={'command':f'{sys.executable} -IB {waiter}', 'description':'Wait for old result', 'timeout':300000}
        self.assertEqual(self.hook('worker','Bash',call).returncode,2)  # no synchronous waiter was started
        self.spawn('watch-a')
        self.assertEqual(self.hook('worker-watch-a','Bash',call).returncode,0)
        job=subprocess.Popen([sys.executable,'-IB',str(waiter)],cwd=self.root,env=self.env)
        try:
            self.wait_for(lambda:(self.root/'watching').exists(),'specialist did not start')
            self.offer('b')
            h=self.hook('worker','Bash',{'command':'read-once'},'PostToolUse')
            self.assertIn('b',json.loads(h.stdout)['hookSpecificOutput']['additionalContext'])
            # Even a legacy primary's routine work receipt now lists B at the next command boundary.
            (self.root/'observed').write_text('watch-a owns the still-running task')
            report=self.work('report','a','--stage','progress','--note','watch-a is waiting','--evidence','observed',role='worker')
            self.assertIn('Unclaimed orders: b',report['inbox_notice']); self.assertNotIn('inbox_notice',self.work('list')['orders'][0])
            self.assertEqual(self.work('claim','b',role='worker')['owner'],owner)
            self.assertEqual(self.spawn('execute-b')['action'],'created')
            self.assertEqual(self.spawn('execute-b')['action'],'adopted')
            self.assertEqual(job.poll(),None,'A must not finish before B is assigned')
            self.assertFalse((self.root/'finish-a').exists());rows=self.work('list')['orders']
            self.assertEqual({r['id']:r['state'] for r in rows},{'a':'claimed','b':'claimed'})
            actions=[json.loads(l) for l in (self.tmp/'calls').read_text().splitlines()];self.assertFalse(any(a[:2]==['--','stop'] for a in actions))
            self.assertEqual(sum(a[:1]==['--bg'] and a[a.index('--name')+1].endswith('-worker-execute-b') for a in actions),1)
        finally:
            (self.root/'finish-a').touch();job.wait(timeout=5)
        self.assertEqual(job.returncode,0)
