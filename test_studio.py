import tempfile,threading,unittest,subprocess,time,os
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from orbit_runtime import Runtime
from orbit_tools import Tools
import orbit_tools

class Studio(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.addCleanup(setattr,orbit_tools,'WORK',orbit_tools.WORK)
        orbit_tools.WORK=self.root
        self.s=dict(workspace=str(self.root),active=dict(ctx=4096),sessionId='demo')
        self.db={}
        self.lib=SimpleNamespace(p={'id':'demo'},flush=lambda:None)
        self.a=SimpleNamespace(s=self.s,lock=threading.RLock(),check=lambda:None,commit=Mock())
        self.a.tools=Tools(self.s,self.a.check,None,lambda e:True)
        self.rt=Runtime(self.a,self.lib,lambda k,v:deepcopy(self.db.get(k,v)),lambda k,v:self.db.update({k:deepcopy(v)}))
        self.addCleanup(self.rt.close)
        self.f=self.rt.files
        self.t=self.rt.tasks

    def edit(self,name,**args):
        return self.f.run(name,args,lambda diff:True,'test')

    def test_patch_and_undo(self):
        p=self.root/'a.txt'
        p.write_bytes(b'\xef\xbb\xbfone\r\ntwo\r\n')
        self.edit('apply_patch',path='a.txt',patch='@@ -1,2 +1,2 @@\n one\n-two\n+three\n')
        self.assertEqual(p.read_bytes(),b'\xef\xbb\xbfone\r\nthree\r\n')
        self.edit('replace_text',path='a.txt',old='one',new='X')
        self.assertTrue(self.f.search('a','three'))
        self.edit('undo')
        self.assertIn('one',p.read_text(encoding='utf8'))
        self.edit('write_file',path='b.txt',content='new')
        self.edit('rollback')
        self.assertFalse((self.root/'b.txt').exists())
        self.assertEqual(p.read_bytes(),b'\xef\xbb\xbfone\r\ntwo\r\n')

    def test_conflicts(self):
        for name in ('a','b'):
            self.edit('write_file',path=name,content='v1')
        (self.root/'a').write_bytes(b'v2')
        with self.assertRaises(ValueError):
            self.edit('rollback')
        self.assertEqual((self.root/'b').read_bytes(),b'v1')
        with self.assertRaises(ValueError):
            self.edit('write_file',path='b',version='missing',content='bad')
        with self.assertRaises(ValueError):
            self.edit('apply_patch',path='b',patch='@@ -1 +1 @@\n-wrong\n+ok\n')

    def test_permissions(self):
        for path in ('../test','.git/config','C:/test','CON','test:stream'):
            with self.assertRaises(ValueError):
                self.edit('write_file',path=path,content='bad')
        self.f.policy['files']='read'
        with self.assertRaises(PermissionError):
            self.edit('write_file',path='x',content='bad')
        self.f.policy['files']='off'
        with self.assertRaises(PermissionError):
            self.rt.inspect(dict(op='search'))
        self.s['policy']['shell']='off'
        with self.assertRaises(PermissionError):
            self.a.tools.run('terminal',dict(command='Get-Location'),'allow')

    def test_git(self):
        subprocess.run(['git','init','-q'],cwd=self.root,check=True)
        (self.root/'a').write_bytes(b'hello')
        subprocess.run(['git','add','a'],cwd=self.root,check=True)
        self.f.policy['git']=True
        self.assertIn('a',self.edit('git_status'))
        self.assertIn('+hello',self.edit('git_diff'))

    def test_mcp_error_is_failure_evidence_and_is_not_replayed(self):
        import sys
        import orbit_mcp
        from test_mcp import SERVER_SCRIPT

        endpoint=self.root/'fixture.py'
        endpoint.write_text(SERVER_SCRIPT,encoding='utf8')
        config=self.root/'mcp.json'
        orbit_mcp.save_config(config,{'test':dict(transport='stdio',enabled=True,
                                                  command=sys.executable,args=['-u',str(endpoint)])})
        self.a.tools.mcp_mgr=orbit_mcp.MCPManager(config,self.root)
        self.addCleanup(self.a.tools.close_mcp)
        self.a.tools.discover()
        self.t.structured=Mock(return_value={'steps':['调用工具并核验']})
        failed=('mcp.test.ping',{'toolError':True,'length':1500})
        self.a.step=Mock(side_effect=[failed,failed])
        self.t.run('运行工具','human',{})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertEqual(self.t.t['tools'],1)
        self.assertEqual(self.t.t['errors'],1)
        self.assertEqual(self.s['mcpServers'][0]['callCount'],1)
        self.assertIs(self.t.t['log'][0]['isError'],True)
        self.assertIn('"isError": true',self.a.step.call_args.args[0])
        self.assertNotIn('isError',self.t.t['log'][0]['output'])
        self.a.commit.assert_not_called()

    def test_missing_path_hint_is_limited_to_external_paths_in_offline_shell(self):
        executor=Mock()
        self.rt.execute=executor
        self.a.tools.confirm=Mock(return_value=True)
        cases=(
            ('offline','找不到路径“E:\\other folder\\README.md”，因为该路径不存在。',True),
            ('offline',"Cannot find path 'E:\\other folder\\README.md' because it does not exist.",True),
            ('offline',r'Cannot find path "\\server\share\missing.txt" because it does not exist.',True),
            ('offline',"Cannot find path 'relative.txt' because it does not exist.",False),
            ('offline',"Cannot find path 'work:\\missing.txt' because it does not exist.",False),
            ('offline',f"Cannot find path '{self.root / 'missing.txt'}' because it does not exist.",False),
            ('host',"Cannot find path 'E:\\other folder\\README.md' because it does not exist.",False),
        )
        for policy,message,hint in cases:
            with self.subTest(policy=policy,message=message):
                self.s['policy']['shell']=policy
                # Also contains an external absolute path even when the reported missing target is relative.
                command="Get-Item -LiteralPath 'relative.txt', 'E:\\other folder\\README.md'"
                executor.return_value='退出码 1\n'+message
                output=self.a.tools.run('terminal',{'command':command},'human')
                self.assertEqual('可能在沙箱中不可见，也可能确实不存在' in output,hint)
                self.assertEqual('只读附件' in output,hint)
                self.assertEqual(executor.call_args.args[0],command)
        self.assertEqual(self.a.tools.confirm.call_count,len(cases))
        executor.return_value="退出码 0\nCannot find path 'E:\\other folder\\README.md' because it does not exist."
        self.s['policy']['shell']='offline'
        self.assertNotIn('只读附件',self.a.tools.run('terminal',{'command':'Get-Location'},'human'))
        self.a.tools.confirm.return_value=False
        previous=executor.call_count
        self.assertIsNone(self.a.tools.run('terminal',{'command':'Get-Location'},'human'))
        self.assertEqual(executor.call_count,previous)

    def test_pause_recovery(self):
        self.t.structured=Mock(side_effect=[{'steps':['find','answer']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[('search_files',{}),('answer','done')])
        self.t.run('goal','human',{'rounds':1})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.db[self.t.key]['status']='执行中'
        self.t.bind()
        self.assertEqual(self.t.t['status'],'已暂停')
        self.t.control(dict(id=self.t.t['id'],op='inject',text='extra'))
        self.t.run('goal','human',{'rounds':4},True)
        self.a.commit.assert_called_once_with('goal\nextra','done')
        self.assertEqual(self.t.t['tools'],1)

    def test_loop(self):
        self.t.structured=Mock(return_value={'steps':['find']})
        self.a.step=Mock(return_value=('search_files',{}))
        self.t.run('goal','human',{})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertLessEqual(self.t.t['tools'],2)

    def test_inflight_injection(self):
        self.t.structured=Mock(side_effect=[{'steps':['答复']},{'pass':True,'feedback':'ok'}])
        def step(prompt):
            if 'changed' not in prompt:
                self.t.control(dict(id=self.t.t['id'],op='inject',text='changed'))
                return 'write_file',dict(path='not-allowed',content='obsolete')
            return 'answer','ok'
        self.a.step=step
        self.t.run('goal','human',{})
        self.assertFalse((self.root/'not-allowed').exists())
        self.a.commit.assert_called_once_with('goal\nchanged','ok')

    def test_pause_cancel(self):
        self.t.structured=Mock(return_value={'steps':['test']})
        def step(prompt):
            self.t.control(dict(id=self.t.t['id'],op='pause'))
            return 'terminal',dict(command='Get-Location')
        self.a.step=step
        self.t.run('goal','human',{})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertEqual(self.t.t['tools'],0)
        self.t.control(dict(id=self.t.t['id'],op='cancel'))
        self.assertEqual(self.t.t['status'],'已取消')

    def test_denied_diff(self):
        # 1) Single-call diff denial returns feedback instead of killing the task, then recovers
        self.t.structured=Mock(side_effect=[{'steps':['write','recover']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('write_file',dict(path='file',content='new')),
            ('answer','kept workspace clean after denial'),
        ])
        def refuse(event):
            self.assertIn('+new',event['diff'])
            return False
        self.a.tools.confirm=refuse
        self.t.run('goal','human',{})
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertFalse((self.root/'file').exists())
        self.assertEqual(self.s['events'][-1]['status'],'人工拒绝')
        self.assertTrue(self.t.t['turns'][0]['results'][0]['rejected'])

        # 2) Repeating the exact same denied write pauses cleanly without re-prompting confirm
        self.t.t=None
        self.t.structured=Mock(return_value={'steps':['write']})
        self.a.step=Mock(return_value=('write_file',dict(path='file',content='new')))
        prompt_count={'n':0}
        def count_refuse(event):
            prompt_count['n']+=1
            return False
        self.a.tools.confirm=count_refuse
        self.t.run('goal','human',{})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertEqual(prompt_count['n'],1)
        self.assertIn('重复申请已被拒绝',self.t.t['reason'])

        # 3) Explicit cancelTask cancels the task immediately
        self.t.t=None
        self.t.structured=Mock(return_value={'steps':['write']})
        self.a.step=Mock(return_value=('write_file',dict(path='file',content='new')))
        def refuse_cancel(event):
            event['cancelTask']=True
            return False
        self.a.tools.confirm=refuse_cancel
        self.t.run('goal','human',{})
        self.assertEqual(self.t.t['status'],'已取消')
        self.assertFalse((self.root/'file').exists())

    def test_single_tool_denial_recovery_and_consecutive_rejection_pause(self):
        cmd='python -B -m unittest discover -s pkg -v'
        self._make_pkg_fixture(buggy=False)
        self.s['policy']['shell']='host'

        # Single rejection of out-of-scope Get-Location -> model gets rejection note & adapts to run validation -> completes
        seen_obs=[]
        self.t.structured=Mock(side_effect=[{'steps':['verify','answer']},{'pass':True,'feedback':'ok'}])
        def adaptive_step(prompt):
            seen_obs.append(prompt)
            if not self.t.t['turns']:
                return 'terminal',{'command':'Get-Location'}
            if len(self.t.t['turns'])==1:
                return 'terminal',{'command':cmd}
            return 'answer','verified safely'
        self.a.step=adaptive_step
        real_confirm=self.a.tools.confirm
        def deny_get_location(event):
            if 'Get-Location' in str(event.get('args')):
                event['rejectReason']='只允许运行测试命令'
                return False
            return True
        self.a.tools.confirm=deny_get_location
        self.t.run('修复并验证','human',{},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(self.t.t['consecutiveRejections'],0)
        self.assertEqual(self.t.t['turns'][0]['results'][0]['rejectionNote'],'只允许运行测试命令')
        self.assertIn('只允许运行测试命令',self.t.t['turns'][0]['results'][0]['content'])
        self.assertIn(cmd,self.t.t['turns'][0]['results'][0]['content'])

        # 3 distinct consecutive rejections trigger automatic Pause; resume resets counter and succeeds
        self.t.t=None
        self.a.tools.confirm=real_confirm
        self.t.structured=Mock(side_effect=[{'steps':['a','b','c','done']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':'cmd-1'}),
            ('terminal',{'command':'cmd-2'}),
            ('terminal',{'command':'cmd-3'}),
        ])
        self.a.tools.run=Mock(return_value=None)
        self.t.run('连续被拒保护','human',{})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('连续 3 次',self.t.t['reason'])
        self.assertEqual(self.t.t['consecutiveRejections'],3)

        self.a.tools.run=Mock(return_value='退出码 0\nOK')
        self.a.step=Mock(side_effect=[('terminal',{'command':'cmd-4'}),('answer','recovered')])
        self.t.run('连续被拒保护','human',{},resume=True)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(self.t.t['consecutiveRejections'],0)

    def test_validation(self):
        self.t.structured=Mock(side_effect=[{'steps':['verify']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(return_value=('answer','done'))
        self.a.tools.run=Mock(side_effect=['退出码 1\nfailed','退出码 0\nok'])
        self.t.run('goal','allow',{},validation='Get-Location')
        self.assertEqual(self.a.tools.run.call_count,2)
        self.a.tools.run.assert_called_with('terminal',dict(command='Get-Location'),'human')
        self.assertEqual(self.t.t['tools'],2)
        self.assertEqual(self.t.t['status'],'已完成')

    def test_persist(self):
        self.s['policy']['shell']='host'
        (self.root/'inside').mkdir()
        self.a.tools.run('terminal',dict(command='Set-Location inside; $persistence=413'),'human')
        self.lib.p['policy']=self.s['policy']
        self.s['sessionId']='next'
        self.rt.bind(keep=True)
        self.assertIn('413',self.a.tools.run('terminal',dict(command='$persistence'),'human'))
        self.rt.bind()
        self.assertIn('inside',self.rt.start_dir('主终端',False))
        self.assertIn('inside',self.a.tools.run('terminal',dict(command='Get-Location'),'human'))

    def test_host_shell(self):
        self.s['policy']['shell']='host'
        def run(command,key='a',bg=False):
            return self.a.tools.run('terminal',dict(command=command),'human',key,bg)
        run('$demo=123')
        self.assertIn('123',run('$demo'))
        self.assertNotIn('123',run('$demo','b'))
        run('Write-Output "started"; Start-Sleep 5','b',True)
        time.sleep(.4)
        self.assertIn('started',self.s['terminals']['b']['output'])
        self.rt.close('b')
        self.assertNotIn('b',self.s['terminals'])

    def test_host_shell_preserves_native_stderr_and_exit_codes(self):
        import sys
        self.s['policy']['shell']='host'
        py=f"& '{sys.executable}'"
        ok_out=self.a.tools.run('terminal',{'command':f'{py} -B -c "import sys; print(\'normal diagnostic\', file=sys.stderr); print(\'finished\')"'},'human')
        self.assertIn('退出码 0',ok_out)
        self.assertIn('normal diagnostic',ok_out)
        self.assertIn('finished',ok_out)

        (self.root/'test_sample.py').write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_a(self): pass\n    def test_b(self): pass\n",
            encoding='utf8',
        )
        ut_out=self.a.tools.run('terminal',{'command':f'{py} -B -m unittest discover -v'},'human')
        self.assertIn('退出码 0',ut_out)
        self.assertIn('Ran 2 tests',ut_out)
        self.assertIn('OK',ut_out)

        ut_pipe=self.a.tools.run('terminal',{'command':f'{py} -B -m unittest discover -v 2>&1 | Select-Object -Last 8'},'human')
        self.assertIn('退出码 0',ut_pipe)
        self.assertIn('Ran 2 tests',ut_pipe)
        self.assertIn('OK',ut_pipe)

        err_pipe=self.a.tools.run('terminal',{'command':f'$out = {py} -B -c "import sys; print(\'line1\', file=sys.stderr); print(\'line2\', file=sys.stderr); sys.exit(7)" 2>&1; Write-Output "EXIT=$LASTEXITCODE COUNT=$($out.Count)"'},'human')
        self.assertIn('退出码 7',err_pipe)
        self.assertIn('EXIT=7 COUNT=2',err_pipe)

        err_out=self.a.tools.run('terminal',{'command':f'{py} -B -c "import sys; print(\'boom stderr\', file=sys.stderr); sys.exit(7)"'},'human')
        self.assertIn('退出码 7',err_out)
        self.assertIn('boom stderr',err_out)

        ps_throw=self.a.tools.run('terminal',{'command':"throw 'ps terminating error'"},'human')
        self.assertIn('退出码 1',ps_throw)
        self.assertIn('ps terminating error',ps_throw)

        ps_cmdlet=self.a.tools.run('terminal',{'command':"Select-String -LiteralPath 'missing-file.txt' -Pattern 'demo'"},'human')
        self.assertIn('退出码 1',ps_cmdlet)

    def test_short_file_and_separate_error_counters(self):
        import json
        (self.root/'demo.txt').write_text('orbit-9317',encoding='utf8')
        self.t.structured=Mock(side_effect=[
            {'steps':['读取 demo.txt','答复']},
            json.JSONDecodeError('bad','{',1),
            {'pass':False,'feedback':'missing'},
            {'pass':True,'feedback':'ok'},
        ])
        self.a.step=Mock(side_effect=[
            ('read_file',{'path':'demo.txt'}),
            ('answer','orbit-9317'),
            ('answer','orbit-9317'),
            ('answer','文件中的代码是 orbit-9317'),
        ])
        self.t.run('读取 demo.txt','human',{'rounds':8})
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertTrue(self.t.t['log'][0].get('complete_file'))
        self.assertEqual(self.t.t['parseErrors'],1)
        self.assertEqual(self.t.t['verifyErrors'],1)

    def test_duplicate_terminal_pauses_then_resumes_single_history_turn(self):
        self.t.structured=Mock(side_effect=[{'steps':['run cmd','answer']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':'Get-Date'}),
            ('terminal',{'command':'Get-Date'}),
            ('answer','日期是 2026-12-13'),
        ])
        self.a.tools.run=Mock(return_value='退出码 0\n2026-12-13')
        self.t.run('查看日期','human',{'rounds':8})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('有副作用操作',self.t.t['reason'])
        self.assertIsNone(self.t.t['pending'])
        self.assertEqual(self.a.tools.run.call_count,1)
        self.assertEqual(self.a.commit.call_count,0)
        tid=self.t.t['id']
        self.assertTrue(tid)
        self.assertEqual(self.t.t['prompt'],'查看日期')
        self.assertEqual(len(self.t.t['log']),1)
        # Re-bind simulates restart: paused state & reason stay visible
        self.t.bind()
        self.assertEqual(self.t.t['id'],tid)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('有副作用操作',self.t.t['reason'])
        # Inject note and resume -> finishes in one committed turn without re-running terminal
        self.t.control(dict(id=tid,op='inject',text='使用已有输出回答',session='demo'))
        self.t.run('查看日期','human',{'rounds':8},resume=True)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(self.a.tools.run.call_count,1)
        self.a.commit.assert_called_once_with('查看日期\n使用已有输出回答','日期是 2026-12-13')

    def test_pause_blocks_new_agent_allows_chat_and_validates_resume_and_stale_requests(self):
        import io,json
        from unittest.mock import patch
        import manager as m
        fake_state=dict(
            sessionId='sess-a',projectId='proj-1',workspace=str(self.root),
            active={'ctx':4096,'external':True,'model':'local'},capability='schema',
            presets={},routes={},winners={},prefs={},sampling=m.providers.sampling({}),
            busy=False,error='',phase='待机',partial='',partialReasoning='',prompt='',history=[],
            lastRoute='',failover='',
        )
        self.s.update(fake_state)
        self.t.t=self.s['task']=dict(
            id='task-1',sessionId='sess-a',root=str(self.root),prompt='goal A',mode='human',
            plan=['s1'],done=0,notes=[],log=[{'name':'terminal','args':"{'command':'Get-Date'}",'output':'ok'}],
            rounds=1,tools=1,tokens=100,seconds=1.0,pending=None,errors=0,parseErrors=0,verifyErrors=0,
            lastFormatError=None,estimated=False,validation='',status='已暂停',reason='已执行过相同的有副作用操作',pause=False,
            limits=dict(rounds=16,tools=12,seconds=600,tokens=48000),
        )
        self.t.store()
        cfg=dict(external=True,engine='OpenAI Compatible',url='http://127.0.0.1:1234/v1',model='local',ctx=4096)
        with patch.object(m,'state',self.s),patch.object(m,'runtime',self.rt),patch.object(m,'load_for_task') as load_mock,patch.object(m,'load',load_mock),patch.object(m,'generate') as gen_mock,patch.object(m,'persist'):
            # New Agent send while paused: blocked BEFORE loading model, old task untouched
            m.work('send',dict(config=cfg,agent=True,text='new goal',mode='human'))
            self.assertIn('已暂停',self.s['error'])
            load_mock.assert_not_called()
            self.assertEqual(self.t.t['status'],'已暂停')
            self.assertEqual(self.t.t['id'],'task-1')

            # Normal chat while paused: NOT blocked
            self.s['error']=''
            with patch.object(m.agent,'context',return_value=[{'role':'user','content':'hello'}]):
                m.work('send',dict(config=cfg,agent=False,text='hello'))
            self.assertEqual(self.s['error'],'')
            gen_mock.assert_called_once()
            load_mock.reset_mock()

            # Resume with wrong task id or wrong session -> rejected BEFORE load_for_task
            m.work('resume',dict(id='wrong-id',session='sess-a',config=cfg,budget={}))
            self.assertIn('不可恢复',self.s['error'])
            load_mock.assert_not_called()

            m.work('resume',dict(id='task-1',session='stale-tab',config=cfg,budget={}))
            self.assertIn('会话',self.s['error'])
            load_mock.assert_not_called()

            # Pending unknown side-effect without reconciled=True -> rejected BEFORE load_for_task
            self.t.t['pending']=dict(name='terminal',args='Get-Date',key='k1')
            m.work('resume',dict(id='task-1',session='sess-a',config=cfg,budget={},reconciled=False))
            self.assertIn('未知',self.s['error'])
            load_mock.assert_not_called()
            self.t.t['pending']=None

            # HTTP Handler checks: stale session -> 409, paused agent send -> JSON error without busy
            def fake_post(action, payload):
                raw=json.dumps(payload).encode('utf8')
                h=m.Handler.__new__(m.Handler)
                h.path='/'+action
                h.headers={'X-Local':m.TOKEN,'Origin':m.ORIGIN,'Host':'127.0.0.1:8765','Content-Length':str(len(raw))}
                h.rfile=io.BytesIO(raw)
                out=io.BytesIO()
                h.wfile=out
                status=[]
                h.send_response=lambda code: status.append(code)
                h.send_header=lambda k,v: None
                h.end_headers=lambda: None
                h.send_error=lambda code: status.append(code)
                h.do_POST()
                return status[0],out.getvalue()

            code,_=fake_post('resume',dict(id='task-1',session='stale-tab'))
            self.assertEqual(code,409)
            code,body=fake_post('send',dict(session='sess-a',agent=True,text='hi',mode='human',config=cfg))
            self.assertEqual(code,200)
            self.assertIn('已暂停',json.loads(body)['error'])
            self.assertFalse(self.s['busy'])

    def _make_pkg_fixture(self, buggy=True):
        pkg=self.root/'pkg'
        pkg.mkdir(parents=True,exist_ok=True)
        (pkg/'__init__.py').write_text('',encoding='utf8')
        body='return a - b' if buggy else 'return a + b'
        (pkg/'calc.py').write_text(f'def add(a, b):\n    {body}\n',encoding='utf8')
        (pkg/'test_calc.py').write_text(
            'import unittest\nfrom pkg.calc import add\n\n'
            'class CalcTest(unittest.TestCase):\n'
            '    def test_add(self):\n'
            '        self.assertEqual(add(2, 3), 5)\n',
            encoding='utf8',
        )

    def test_validation_baseline_fix_rerun_and_answer_reuse(self):
        import sys
        self.s['policy']['shell']='host'
        self._make_pkg_fixture(buggy=True)
        cmd=f"& '{sys.executable}' -B -m unittest discover -s pkg -v"
        approvals=[]
        self.a.tools.confirm=lambda e: approvals.append((e['name'],e.get('args'))) or True
        real_run=self.a.tools.run
        terminal_calls=[]
        def spy_run(name,args,mode,*rest,**kw):
            if name=='terminal':
                terminal_calls.append((args.get('command'),mode))
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=spy_run

        verify_prompts=[]
        def fake_structured(instructions,prompt,props):
            if 'steps' in props:
                return {'steps':['run baseline','fix calc','re-run tests']}
            verify_prompts.append(prompt)
            return {'pass':True,'feedback':'verified'}
        self.t.structured=fake_structured
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('replace_text',{'path':'pkg/calc.py','old':'return a - b','new':'return a + b'}),
            ('terminal',{'command':cmd}),
            ('answer','已修复 add 并通过全部单测'),
        ])
        self.t.run('修复 add 函数','human',{'rounds':10,'tools':10},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(terminal_calls,[(cmd,'human'),(cmd,'human')])
        self.assertEqual(self.t.t['tools'],3)
        self.assertEqual(len(approvals),3)
        val_entries=[x for x in self.t.t['log'] if x.get('validation')]
        self.assertEqual(len(val_entries),2)
        self.assertEqual([x['cached'] for x in val_entries],[False,False])
        self.assertEqual([x['exitCode'] for x in val_entries],[1,0])
        self.assertEqual([x['passed'] for x in val_entries],[False,True])
        self.assertIn('Validation command passed',verify_prompts[-1])

    def test_validation_same_version_cache_hit_and_noop_invariance(self):
        import sys
        self.s['policy']['shell']='host'
        self._make_pkg_fixture(buggy=False)
        cmd=f"& '{sys.executable}' -B -m unittest discover -s pkg -v"
        real_run=self.a.tools.run
        terminal_calls=[]
        def spy_run(name,args,mode,*rest,**kw):
            if name=='terminal':
                terminal_calls.append(args.get('command'))
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=spy_run

        self.t.structured=Mock(side_effect=[{'steps':['verify','answer']},{'pass':True,'feedback':'ok'}])
        injected=False
        def steps_pass(prompt):
            nonlocal injected
            n=len(self.t.t['log'])
            if n==0:
                return 'terminal',{'command':cmd}
            if n==1:
                return 'read_file',{'path':'pkg/calc.py'}
            if n==2:
                return 'write_file',{'path':'pkg/calc.py','content':'def add(a, b):\n    return a + b\n'}
            if n==3 and not injected:
                injected=True
                self.t.control({'id':self.t.t['id'],'op':'inject','text':'无关补充对话'})
                return 'read_file',{'path':'pkg/test_calc.py'}
            if n==3:
                return 'terminal',{'command':cmd}
            return 'answer','测试已通过'
        self.a.step=steps_pass
        self.t.run('验证计算器','human',{'rounds':12,'tools':12},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(len(terminal_calls),1)
        cached_entries=[x for x in self.t.t['log'] if x.get('validation') and x.get('cached')]
        self.assertEqual(len(cached_entries),1)
        self.assertEqual(cached_entries[0]['exitCode'],0)
        self.assertIs(cached_entries[0]['passed'],True)
        self.assertIn('OK',cached_entries[0]['output'])

        # Same-version repeat after failure reuses failed output and original exit code without re-running
        self.t.t=None
        self._make_pkg_fixture(buggy=True)
        terminal_calls.clear()
        self.t.structured=Mock(return_value={'steps':['run','retry']})
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('terminal',{'command':cmd}),
            ('terminal',{'command':cmd}),
        ])
        self.t.run('检查失败缓存','human',{'rounds':8,'tools':8},validation=cmd)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertEqual(len(terminal_calls),1)
        val_entries=[x for x in self.t.t['log'] if x.get('validation')]
        self.assertEqual(len(val_entries),3)
        self.assertEqual([x['cached'] for x in val_entries],[False,True,True])
        self.assertEqual([x['exitCode'] for x in val_entries],[1,1,1])

    def test_validation_invalidated_by_test_file_edit(self):
        import sys
        self.s['policy']['shell']='host'
        self._make_pkg_fixture(buggy=False)
        cmd=f"& '{sys.executable}' -B -m unittest discover -s pkg -v"
        real_run=self.a.tools.run
        terminal_calls=[]
        def spy_run(name,args,mode,*rest,**kw):
            if name=='terminal':
                terminal_calls.append(args.get('command'))
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=spy_run

        self.t.structured=Mock(side_effect=[{'steps':['verify','update test','answer']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('replace_text',{
                'path':'pkg/test_calc.py',
                'old':'self.assertEqual(add(2, 3), 5)',
                'new':'self.assertEqual(add(2, 3), 6)',
            }),
            ('answer','尝试完成'),
            ('replace_text',{
                'path':'pkg/test_calc.py',
                'old':'self.assertEqual(add(2, 3), 6)',
                'new':'self.assertEqual(add(2, 3), 5)',
            }),
            ('answer','最终完成'),
        ])
        self.t.run('修改测试后必须重新验证','human',{'rounds':10,'tools':10},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(len(terminal_calls),3)
        val_entries=[x for x in self.t.t['log'] if x.get('validation')]
        self.assertEqual([x['exitCode'] for x in val_entries],[0,1,0])

    def test_validation_failure_cancel_midrun_change_and_resume_unverifiable(self):
        cmd='python -B -m unittest discover -s pkg -v'
        self._make_pkg_fixture(buggy=False)

        # 1) Pass on V1, edit file -> V2, single-denial on V2 clears validatedAt without ending task; explicit cancel sets 已取消 & None
        self.t.structured=Mock(side_effect=[{'steps':['run']},{'steps':['run']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('replace_text',{'path':'pkg/calc.py','old':'return a + b','new':'return a * b'}),
            ('terminal',{'command':cmd}),
            ('terminal',{'command':cmd}),
        ])
        real_run=self.a.tools.run
        def deny_then_cancel_second(name,args,mode,*rest,**kw):
            if name=='terminal':
                n=getattr(deny_then_cancel_second,'n',0)
                deny_then_cancel_second.n=n+1
                if n==0:
                    return '退出码 0\nOK'
                if n==1:
                    self.a._last_decision=dict(approved=False,cancelTask=True)
                    return None
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=deny_then_cancel_second
        self.t.run('取消测试','human',{'rounds':8},validation=cmd)
        self.a._last_decision=None
        self.assertEqual(self.t.t['status'],'已取消')
        self.assertIsNone(self.t.t['validatedAt'])

        # 1b) Single denial on V2 validation clears V1 validatedAt, refuses early answer, and completes after resume
        self.t.t=None
        self._make_pkg_fixture(buggy=False)
        self.t.structured=Mock(side_effect=[{'steps':['run']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('replace_text',{'path':'pkg/calc.py','old':'return a + b','new':'return a + b + 0'}),
            ('terminal',{'command':cmd}),
            ('answer','should not trust denied validation'),
            ('answer','done after resume'),
        ])
        def single_deny_then_pass(name,args,mode,*rest,**kw):
            if name=='terminal':
                n=getattr(single_deny_then_pass,'n',0)
                single_deny_then_pass.n=n+1
                if n==0:
                    return '退出码 0\nOK'
                if n==1:
                    return None  # single denial (no cancelTask)
                return '退出码 0\nOK'
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=single_deny_then_pass
        self.t.run('单次拒绝不复用旧验证','human',{'rounds':8},validation=cmd)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIsNone(self.t.t['validatedAt'])
        self.t.run('单次拒绝不复用旧验证','human',{'rounds':8},resume=True,validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(getattr(single_deny_then_pass,'n',0),3)

        # 2) Incomplete output or version change during execution must NOT leave reusable success
        self.t.t=None
        self._make_pkg_fixture(buggy=False)
        self.t.structured=Mock(side_effect=[{'steps':['run']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('terminal',{'command':cmd}),
            ('answer','done'),
        ])
        seq={'n':0}
        def midrun_and_incomplete(name,args,mode,*rest,**kw):
            seq['n']+=1
            if seq['n']==1:
                return '输出超过 32 KiB，已中止\npartial...'
            if seq['n']==2:
                (self.root/'pkg'/'calc.py').write_text('def add(a, b):\n    return a + b + 0\n',encoding='utf8')
                return '退出码 0\nOK'
            return '退出码 0\nOK'
        self.a.tools.run=midrun_and_incomplete
        self.t.run('执行期变更与不完整输出','human',{'rounds':8},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(seq['n'],3)
        self.assertTrue(self.t.t['log'][2].get('versionChanged'))

        # 3) Resume after external workspace edit invalidates old cached validation; missing workspace cannot pass
        self.t.t=None
        self.t.structured=Mock(side_effect=[{'steps':['run','answer']},{'pass':True,'feedback':'ok'}])
        def pause_after_pass(prompt):
            if not self.t.t['log']:
                return 'terminal',{'command':cmd}
            self.t.control({'id':self.t.t['id'],'op':'pause'})
            return 'answer','paused'
        self.a.step=pause_after_pass
        calls={'n':0}
        def count_pass(name,args,mode,*rest,**kw):
            calls['n']+=1
            return '退出码 0\nOK'
        self.a.tools.run=count_pass
        self.t.run('暂停恢复验证','human',{'rounds':8},validation=cmd)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertEqual(calls['n'],1)

        # Modify file externally while paused -> resume must re-run validation on answer
        (self.root/'pkg'/'calc.py').write_text('def add(a, b):\n    return a + b + 1\n',encoding='utf8')
        self.a.step=Mock(return_value=('answer','after external edit'))
        self.t.run('暂停恢复验证','human',{'rounds':8},resume=True)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(calls['n'],2)

        # Legacy list validatedAt or missing workspace root cannot be accepted
        self.t.t.update(status='已暂停',validatedAt=[2,0],pending=None,errors=0)
        import shutil
        shutil.rmtree(self.root)
        self.a.step=Mock(return_value=('answer','missing root'))
        self.t.run('无法核实工作区','human',{'rounds':6},resume=True)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('连续三次失败',self.t.t['reason'])

    def test_non_validation_and_variants_keep_normal_dedup_and_approval(self):
        cmd='python -B -m unittest discover -s pkg -v'
        variant='python -B -m unittest discover -s pkg'
        self._make_pkg_fixture(buggy=False)

        # 1) Normal command & variant command still pause after code edit
        orig_run=self.a.tools.run
        for target_cmd in ('Get-Date',variant):
            with self.subTest(target_cmd=target_cmd):
                self.t.t=None
                self.t.structured=Mock(return_value={'steps':['run']})
                self.a.step=Mock(side_effect=[
                    ('terminal',{'command':target_cmd}),
                    ('write_file',{'path':'pkg/note.txt','content':target_cmd}),
                    ('terminal',{'command':target_cmd}),
                ])
                seen_modes=[]
                def track_mode(name,args,mode,*rest,**kw):
                    seen_modes.append((name,mode))
                    if name=='terminal':
                        return '退出码 0\nok'
                    return orig_run(name,args,mode,*rest,**kw)
                self.a.tools.run=track_mode
                self.t.run('普通与变体命令去重','review',{'rounds':8},validation=cmd)
                self.assertEqual(self.t.t['status'],'已暂停')
                self.assertIn('有副作用操作',self.t.t['reason'])
                self.assertEqual(seen_modes,[('terminal','review'),('write_file','review')])

        # 2) Without registered validation, model-chosen test command still pauses on repeat
        self.t.t=None
        self.t.structured=Mock(return_value={'steps':['test']})
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':'pytest'}),
            ('write_file',{'path':'pkg/note2.txt','content':'changed'}),
            ('terminal',{'command':'pytest'}),
        ])
        self.a.tools.run=lambda name,args,mode,*r,**kw: '退出码 0\nok' if name=='terminal' else orig_run(name,args,mode,*r,**kw)
        self.t.run('未登记验证命令','human',{'rounds':8},validation='')
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('有副作用操作',self.t.t['reason'])

    def test_read_file_after_modification_reads_fresh_content_across_versions(self):
        import sys
        self.s['policy']['shell']='host'
        pkg=self.root/'inv'
        pkg.mkdir()
        (pkg/'__init__.py').write_text('',encoding='utf8')
        (pkg/'core.py').write_text('def val():\n    return 1\n',encoding='utf8')
        (pkg/'cli.py').write_text('from inv.core import val\ndef run():\n    return val() * 2\n',encoding='utf8')
        (pkg/'test_inv.py').write_text(
            'import unittest\nfrom inv.core import val\nfrom inv.cli import run\n'
            'class T(unittest.TestCase):\n'
            '    def test_core(self):\n'
            '        self.assertEqual(val(), 10)\n'
            '    def test_cli(self):\n'
            '        self.assertEqual(run(), 30)\n',
            encoding='utf8',
        )
        cmd=f"& '{sys.executable}' -B -m unittest discover -s inv -v"
        self.t.structured=Mock(side_effect=[{'steps':['read','edit core','edit cli','verify']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('read_file',{'path':'inv/core.py'}),
            ('replace_text',{'path':'inv/core.py','old':'return 1','new':'return 10'}),
            ('read_file',{'path':'inv/core.py'}),
            ('terminal',{'command':cmd}),
            ('read_file',{'path':'inv/cli.py'}),
            ('replace_text',{'path':'inv/cli.py','old':'return val() * 2','new':'return val() * 3'}),
            ('read_file',{'path':'inv/cli.py'}),
            ('terminal',{'command':cmd}),
            ('answer','core and cli fixed'),
        ])
        self.t.run('修复核心与 CLI 并按版本重读','human',{'rounds':16,'tools':16},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        core_reads=[x for x in self.t.t['log'] if x.get('name')=='read_file' and x.get('path')=='inv/core.py']
        cli_reads=[x for x in self.t.t['log'] if x.get('name')=='read_file' and x.get('path')=='inv/cli.py']
        self.assertEqual(len(core_reads),2)
        self.assertEqual(len(cli_reads),2)
        self.assertEqual([x['cached'] for x in core_reads],[False,False])
        self.assertEqual([x['cached'] for x in cli_reads],[False,False])
        self.assertNotEqual(core_reads[0]['fileVersion'],core_reads[1]['fileVersion'])
        self.assertIn('return 10',core_reads[1]['output'])
        self.assertIn('return val() * 3',cli_reads[1]['output'])
        val_entries=[x for x in self.t.t['log'] if x.get('validation')]
        self.assertEqual([x['exitCode'] for x in val_entries],[1,1,0])

        # External edit while paused also triggers a fresh real read on resume
        self.t.t=None
        (pkg/'core.py').write_text('def val():\n    return 10\n',encoding='utf8')
        self.t.structured=Mock(side_effect=[{'steps':['read','pause','read','answer']},{'pass':True,'feedback':'ok'}])
        def pause_after_read(prompt):
            if not self.t.t['log']:
                return 'read_file',{'path':'inv/core.py'}
            self.t.control({'id':self.t.t['id'],'op':'pause'})
            return 'read_file',{'path':'inv/core.py'}
        self.a.step=pause_after_read
        self.t.run('暂停期间外部修改重读','human',{'rounds':8,'tools':8})
        self.assertEqual(self.t.t['status'],'已暂停')
        (pkg/'core.py').write_text('def val():\n    return 99\n',encoding='utf8')
        self.a.step=Mock(side_effect=[('read_file',{'path':'inv/core.py'}),('answer','saw 99')])
        self.t.run('暂停期间外部修改重读','human',{'rounds':8,'tools':8},resume=True)
        self.assertEqual(self.t.t['status'],'已完成')
        reads=[x for x in self.t.t['log'] if x.get('name')=='read_file']
        self.assertEqual(len(reads),2)
        self.assertEqual([x['cached'] for x in reads],[False,False])
        self.assertIn('return 99',reads[1]['output'])

    def test_read_file_same_version_reuse_and_unrelated_edit_or_noop_save(self):
        (self.root/'a.txt').write_text('line1\nline2\nline3\nline4\n',encoding='utf8')
        (self.root/'b.txt').write_text('b-v1\n',encoding='utf8')
        real_run=self.a.tools.run
        read_calls=[]
        def spy_run(name,args,mode,*r,**kw):
            if name=='read_file':
                read_calls.append((args.get('path'),args.get('start',1),args.get('lines',160)))
            return real_run(name,args,mode,*r,**kw)
        self.a.tools.run=spy_run

        self.t.structured=Mock(side_effect=[{'steps':['read','edit b','noop a','reread','next range','answer']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('read_file',{'path':'a.txt','start':1,'lines':2}),
            ('write_file',{'path':'b.txt','content':'b-v2\n'}),
            ('write_file',{'path':'a.txt','content':'line1\nline2\nline3\nline4\n'}),
            ('read_file',{'path':'a.txt','start':1,'lines':2}),
            ('read_file',{'path':'a.txt','start':3,'lines':2}),
            ('answer','done'),
        ])
        self.t.run('同版本复用与范围独立','human',{'rounds':12,'tools':12})
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(read_calls,[('a.txt',1,2),('a.txt',3,2)])
        a_reads=[x for x in self.t.t['log'] if x.get('name')=='read_file']
        self.assertEqual(len(a_reads),3)
        self.assertEqual([x['cached'] for x in a_reads],[False,True,False])
        self.assertTrue(a_reads[1]['cacheSource'].startswith('file:a.txt@'))
        self.assertIn('[还有内容，请从第 3 行继续]',a_reads[1]['output'])
        self.assertIn('line3',a_reads[2]['output'])
        self.assertNotIn('line1',a_reads[2]['output'])

        # Oversized read (>3000 chars clipped in log) MUST NOT reuse truncated log text
        self.t.t=None
        read_calls.clear()
        big_text=''.join(f'row-{i:03d}-' + ('x'*30) + '\n' for i in range(100))
        (self.root/'big.txt').write_text(big_text,encoding='utf8')
        self.t.structured=Mock(side_effect=[{'steps':['read big','edit b','reread big','answer']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=[
            ('read_file',{'path':'big.txt','start':1,'lines':100}),
            ('write_file',{'path':'b.txt','content':'b-v3\n'}),
            ('read_file',{'path':'big.txt','start':1,'lines':100}),
            ('answer','done'),
        ])
        self.t.run('截断日志不复用','human',{'rounds':10,'tools':10})
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(read_calls,[('big.txt',1,100),('big.txt',1,100)])
        big_reads=[x for x in self.t.t['log'] if x.get('name')=='read_file']
        self.assertEqual([x['cached'] for x in big_reads],[False,False])
        self.assertEqual([x['resultComplete'] for x in big_reads],[False,False])

    def test_read_file_boundaries_permission_tightening_and_unverifiable_version(self):
        (self.root/'secret.txt').write_text('top-secret-v1\n',encoding='utf8')
        self.t.structured=Mock(return_value={'steps':['read','pause','deny']})
        def pause_step(prompt):
            if not self.t.t['log']:
                return 'read_file',{'path':'secret.txt'}
            self.t.control({'id':self.t.t['id'],'op':'pause'})
            return 'read_file',{'path':'secret.txt'}
        self.a.step=pause_step
        self.t.run('权限收紧不可复用','human',{'rounds':8,'tools':8})
        self.assertEqual(self.t.t['status'],'已暂停')

        # Tighten files policy to 'off' -> resume read must hit PermissionError, never cached log
        self.s['policy']['files']='off'
        self.f.policy['files']='off'
        self.a.step=Mock(return_value=('read_file',{'path':'secret.txt'}))
        self.t.run('权限收紧不可复用','human',{'rounds':8,'tools':8},resume=True)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('连续三次失败',self.t.t['reason'])
        self.assertIn('项目文件访问已关闭',self.t.t['reason'])
        self.assertFalse(any(x.get('cached') for x in self.t.t['log']))

    def test_read_file_no_progress_loop_interception_and_diagnostics(self):
        (self.root/'a.txt').write_text('alpha\n',encoding='utf8')
        (self.root/'b.txt').write_text('beta\n',encoding='utf8')

        # 1) Consecutive repeat on same version without progress -> pauses on 3rd attempt and logs blocked diagnostic
        self.t.structured=Mock(return_value={'steps':['read']})
        self.a.step=Mock(side_effect=[
            ('read_file',{'path':'a.txt'}),
            ('read_file',{'path':'{"path":"a.txt"}' if False else 'a.txt'}),
            ('read_file',{'path':'a.txt'}),
        ])
        self.t.run('连续无进展重读拦截','human',{'rounds':8,'tools':8})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('重复操作',self.t.t['reason'])
        self.assertEqual(self.t.t['tools'],1)
        blocked=self.t.t['log'][-1]
        self.assertTrue(blocked['blocked'])
        self.assertFalse(blocked['executed'])
        self.assertNotIn('output',blocked)
        self.assertEqual(blocked['name'],'read_file')
        self.assertEqual(blocked['path'],'a.txt')
        self.assertEqual(blocked['rule'],'read_file_consecutive_repeat')
        self.assertEqual(len(blocked['priorCalls']),2)
        self.assertEqual([c['cached'] for c in blocked['priorCalls']],[False,True])
        # Survives restart / bind()
        self.t.bind()
        self.assertEqual(self.t.t['lastBlocked']['rule'],'read_file_consecutive_repeat')
        self.assertTrue(self.t.t['log'][-1]['blocked'])

        # 2) Ping-pong repeat (A -> B -> A -> B) without progress -> pauses on 4th attempt
        self.t.t=None
        self.t.structured=Mock(return_value={'steps':['read']})
        self.a.step=Mock(side_effect=[
            ('read_file',{'path':'a.txt'}),
            ('read_file',{'path':'b.txt'}),
            ('read_file',{'path':'a.txt'}),
            ('read_file',{'path':'b.txt'}),
        ])
        self.t.run('往返无进展重读拦截','human',{'rounds':8,'tools':8})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('重复操作',self.t.t['reason'])
        self.assertEqual(self.t.t['tools'],2)
        pp=self.t.t['lastBlocked']
        self.assertEqual(pp['rule'],'read_file_ping_pong_repeat')
        self.assertTrue(pp['blocked'])
        self.assertFalse(pp['executed'])
        self.assertEqual([c['path'] for c in pp['priorCalls']],['a.txt','b.txt','a.txt'])

        # 3) Secret redaction & length cap on blocked diagnostics
        self.t.t=None
        self.a.tools.mcp_mgr=SimpleNamespace(sessions={'s1':SimpleNamespace(_credentials=('SUPER_SECRET_TOKEN',))})
        self.t.structured=Mock(return_value={'steps':['find']})
        long_q='SUPER_SECRET_TOKEN_' + ('z'*800)
        self.a.step=Mock(return_value=('search_files',{'name':'a','query':long_q}))
        self.t.run('脱敏与截断拦截事件','human',{'rounds':10,'tools':10})
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIsNotNone(self.t.t['lastBlocked'])
        self.assertNotIn('SUPER_SECRET_TOKEN',self.t.t['lastBlocked']['args'])
        self.assertLessEqual(len(self.t.t['lastBlocked']['args']),615)

    def test_live_progress_slow_first_token_long_reasoning_heartbeat_stall_and_recovery(self):
        import io,json
        from unittest.mock import patch
        import orbit_context,providers
        from orbit_agent import Agent

        clock=[100.0]
        def now():
            return clock[0]

        s=dict(
            history=[],memory='',workspace=str(self.root),
            active=dict(ctx=8192,external=True,model='local'),capability='native',
            sessionId='lp-sess',sampling=providers.sampling({'maxOutput':1024}),
            policy=dict(files='confirm',shell='host',git=False,prompt='',replacePrompt=False,domains='',snapshot=''),
        )
        db={}
        lib=SimpleNamespace(p={'id':'lp-proj','policy':dict(s['policy'])},flush=lambda:None)
        ag=Agent(s,threading.RLock(),lambda:None,None,lambda k,d:deepcopy(db.get(k,d)),lambda k,v:db.update({k:deepcopy(v)}))
        ag.size=orbit_context.estimate
        rt=Runtime(ag,lib,lambda k,d:deepcopy(db.get(k,d)),lambda k,v:db.update({k:deepcopy(v)}))
        self.addCleanup(rt.close)
        tasks=rt.tasks

        # 1) Delayed first response + polling /state (refresh_progress) does NOT fabricate output; non-stream fallback shows 等待后端响应
        tasks.t=dict(id='lp1',sessionId='lp-sess',root=str(self.root),prompt='goal',mode='human',plan=['step'],done=0,
                     notes=[],log=[],rounds=1,tools=0,tokens=0,seconds=0,pending=None,errors=0,parseErrors=0,
                     verifyErrors=0,lastFormatError=None,estimated=False,validation='',validatedAt=None,
                     lastCompletedAction=None,lastStoppedStage='',liveProgress=None,
                     limits=dict(rounds=8,tools=8,seconds=600,tokens=48000))
        tasks.live=True
        tasks.start=100.0
        with patch('orbit_tasks.time.monotonic',side_effect=now),patch('orbit_agent.time.monotonic',side_effect=now),patch('orbit_stream.time.monotonic',side_effect=now):
            wait_snapshots=[]
            def slow_req(path,body,timeout):
                clock[0]+=5.0
                wait_snapshots.append(deepcopy(tasks.refresh_progress()))
                clock[0]+=15.0  # total 20s waiting -> stalled=True
                wait_snapshots.append(deepcopy(tasks.refresh_progress()))
                resp=io.BytesIO(json.dumps({
                    'choices':[{'finish_reason':'stop','message':{'content':'直接回答'}}],
                    'usage':{'prompt_tokens':12,'completion_tokens':8,'total_tokens':20},
                }).encode('utf8'))
                resp.headers={'Content-Type':'application/json'}
                return resp
            ag.request=slow_req
            # Non-streaming JSON response
            res=ag.infer(dict(messages=[{'role':'user','content':'hi'}],max_tokens=128),decision=True)
            self.assertEqual(wait_snapshots[0]['stageCode'],'waiting_response')
            self.assertEqual(wait_snapshots[0]['stageSeconds'],5.0)
            self.assertIsNone(wait_snapshots[0]['sinceLastOutputSeconds'])
            self.assertFalse(wait_snapshots[0]['stalled'])
            self.assertEqual(wait_snapshots[1]['stageSeconds'],20.0)
            self.assertTrue(wait_snapshots[1]['stalled'])
            self.assertEqual(wait_snapshots[1]['stallSeconds'],20.0)
            self.assertEqual(s['taskProgress']['finalUsage'],{'input':12,'output':8,'total':20,'estimated':False})

            # 2) Continuous reasoning past 5000-char cap + heartbeat stall + resume output
            tasks._last_output_mono=None
            tasks.set_progress_stage('waiting_response','请求已发出 · 等待首个响应',stream_mode='stream',telemetry_available=True,reset_stream=True)
            long_thought_a='思考A'*2600  # 7800 chars > 5000 cap
            long_thought_b='增量B'*400   # +1200 chars -> 9000 chars
            stream_snaps=[]
            class ControlledStream:
                def __init__(self):
                    self.headers={'Content-Type':'text/event-stream'}
                    self.idx=0
                    self.lines=[
                        b': keep-alive\n',
                        b'data: {"choices":[{"delta":{}}]}\n',
                        b'data: '+json.dumps({'choices':[{'delta':{'reasoning_content':long_thought_a}}]},ensure_ascii=False).encode('utf8')+b'\n',
                        b'data: '+json.dumps({'choices':[{'delta':{'reasoning_content':long_thought_b}}]},ensure_ascii=False).encode('utf8')+b'\n',
                        b': heartbeat-while-stalled\n',
                        b'data: {"choices":[{"delta":{}}]}\n',
                        b'data: '+json.dumps({'choices':[{'delta':{'content':'恢复输出'}}]},ensure_ascii=False).encode('utf8')+b'\n',
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":30,"completion_tokens":40,"total_tokens":70}}\n',
                        b'data: [DONE]\n',
                    ]
                def __enter__(self): return self
                def __exit__(self,*a): pass
                def __iter__(self): return self
                def __next__(self):
                    if self.idx>=len(self.lines):
                        raise StopIteration
                    line=self.lines[self.idx]
                    self.idx+=1
                    if self.idx==3:
                        # Before chunk 1 of reasoning: 2s elapsed, heartbeats did NOT set output
                        clock[0]+=2.0
                        stream_snaps.append(('before_reason',deepcopy(tasks.refresh_progress())))
                    elif self.idx==4:
                        # After 7800-char reasoning chunk
                        clock[0]+=0.5
                        stream_snaps.append(('after_reason_1',deepcopy(tasks.refresh_progress())))
                    elif self.idx==5:
                        # After 9000-char reasoning chunk -> summary capped at 5000, total=9000, still updating!
                        clock[0]+=0.5
                        stream_snaps.append(('after_reason_2',deepcopy(tasks.refresh_progress())))
                    elif self.idx==7:
                        # Advance 16s across heartbeats + /state polls -> stalled=True, sinceLastOutput NOT refreshed by heartbeat
                        clock[0]+=16.0
                        stream_snaps.append(('stalled_heartbeat',deepcopy(tasks.refresh_progress())))
                    elif self.idx==8:
                        # After real content chunk arrived -> stall cleared!
                        stream_snaps.append(('resumed_content',deepcopy(tasks.refresh_progress())))
                    return line

            ag.request=lambda p,b,t: ControlledStream()
            ag.infer(dict(messages=[{'role':'user','content':'hi'}],max_tokens=256),decision=True)
            snaps=dict(stream_snaps)
            self.assertFalse(snaps['before_reason']['hasOutput'])
            self.assertEqual(snaps['after_reason_1']['stageCode'],'receiving_reasoning')
            self.assertEqual(snaps['after_reason_1']['reasoningSummaryChars'],5000)
            self.assertEqual(snaps['after_reason_1']['reasoningTotalChars'],7800)
            self.assertEqual(snaps['after_reason_1']['toolStatus'],'尚未产生工具动作')
            self.assertEqual(snaps['after_reason_2']['reasoningSummaryChars'],5000)
            self.assertEqual(snaps['after_reason_2']['reasoningTotalChars'],9000)
            self.assertEqual(snaps['after_reason_2']['streamDeltas'],2)
            self.assertEqual(snaps['after_reason_2']['sinceLastOutputSeconds'],0.5)
            # Heartbeat + polling did NOT refresh last output -> stalled=True after 16s
            self.assertTrue(snaps['stalled_heartbeat']['stalled'])
            self.assertGreaterEqual(snaps['stalled_heartbeat']['sinceLastOutputSeconds'],16.0)
            self.assertEqual(snaps['stalled_heartbeat']['stageCode'],'receiving_reasoning')
            # Real output cleared stall!
            self.assertFalse(snaps['resumed_content']['stalled'])
            self.assertEqual(snaps['resumed_content']['stageCode'],'receiving_output')
            self.assertEqual(snaps['resumed_content']['sinceLastOutputSeconds'],0.0)
        tasks.live=False

    def test_live_progress_stage_sequence_approval_no_stall_resume_summary_and_validation_stale(self):
        import io,json
        from unittest.mock import patch
        import orbit_context,providers
        from orbit_agent import Agent

        clock=[200.0]
        def now():
            return clock[0]

        (self.root/'app.py').write_text('x = 1\n',encoding='utf8')
        s=dict(
            history=[],memory='',workspace=str(self.root),
            active=dict(ctx=8192,external=True,model='local'),capability='native',
            sessionId='seq-sess',sampling=providers.sampling({'maxOutput':512,'reasoningEffort':'off'}),
            policy=dict(files='confirm',shell='host',git=False,prompt='',replacePrompt=False,domains='',snapshot=''),
        )
        db={}
        lib=SimpleNamespace(p={'id':'seq-proj','policy':dict(s['policy'])},flush=lambda:None)
        ag=Agent(s,threading.RLock(),lambda:None,None,lambda k,d:deepcopy(db.get(k,d)),lambda k,v:db.update({k:deepcopy(v)}))
        ag.size=orbit_context.estimate
        rt=Runtime(ag,lib,lambda k,d:deepcopy(db.get(k,d)),lambda k,v:db.update({k:deepcopy(v)}))
        self.addCleanup(rt.close)

        observed_stages=[]
        orig_set=rt.tasks.set_progress_stage
        def trace_stage(code,label,*a,**kw):
            res=orig_set(code,label,*a,**kw)
            if not observed_stages or observed_stages[-1][0]!=code:
                observed_stages.append((code,label,deepcopy(s['taskProgress'])))
            return res
        rt.tasks.set_progress_stage=trace_stage

        # Let real Agent.confirm run; a watcher thread waits until waiting_approval, advances clock +25s, checks no stall, and approves
        approval_snaps=[]
        stop_watcher=threading.Event()
        def approver():
            while not stop_watcher.is_set():
                pend=s.get('pending')
                if pend and pend.get('id'):
                    clock[0]+=25.0
                    approval_snaps.append(deepcopy(rt.tasks.refresh_progress()))
                    ag.decide({'id':pend['id'],'approved':True})
                time.sleep(0.01)
        watcher=threading.Thread(target=approver,daemon=True)
        watcher.start()
        self.addCleanup(stop_watcher.set)

        def make_sse(items):
            r=io.BytesIO(b''.join(b'data: '+json.dumps(x,ensure_ascii=False).encode('utf8')+b'\n' for x in items))
            r.headers={'Content-Type':'text/event-stream'}
            return r

        sent_prompts=[]
        req_count={'n':0}
        def seq_req(path,body,timeout):
            props=(((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                r=io.BytesIO(json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'{"steps":["edit","validate","answer"]}'}}]}).encode())
                r.headers={'Content-Type':'application/json'}; return r
            if 'pass' in props:
                r=io.BytesIO(json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'{"pass":true,"feedback":"ok"}'}}]}).encode())
                r.headers={'Content-Type':'application/json'}; return r
            req_count['n']+=1
            sent_prompts.append(body['messages'][-1]['content'])
            if req_count['n']==1:
                return make_sse([
                    {'choices':[{'delta':{'reasoning_content':'SECRET_THINKING_SHOULD_NOT_LEAK'}}]},
                    {'choices':[{'delta':{'tool_calls':[{'index':0,'function':{'name':'write_file','arguments':'{"path":"app.py","content":"x = 2\\n"}'}}]}}]},
                    {'choices':[{'delta':{},'finish_reason':'tool_calls'}],'usage':{'total_tokens':50}},
                ])
            if req_count['n']==2:
                return make_sse([
                    {'choices':[{'delta':{'tool_calls':[{'index':0,'function':{'name':'terminal','arguments':'{"command":"echo ok"}'}}]}}]},
                    {'choices':[{'delta':{},'finish_reason':'tool_calls'}],'usage':{'total_tokens':50}},
                ])
            return make_sse([
                {'choices':[{'delta':{'content':'已完成修改与验证'}}]},
                {'choices':[{'delta':{},'finish_reason':'stop'}],'usage':{'total_tokens':40}},
            ])

        ag.request=seq_req
        real_run=ag.tools.run
        def mock_term(name,args,mode,*r,**kw):
            if name=='terminal':
                ag.tools.confirm({'name':'terminal','args':args})
                return '退出码 0\nok'
            return real_run(name,args,mode,*r,**kw)
        ag.tools.run=mock_term

        with patch('orbit_tasks.time.monotonic',side_effect=now),patch('orbit_agent.time.monotonic',side_effect=now),patch('orbit_stream.time.monotonic',side_effect=now):
            rt.tasks.run('修改并验证','human',{'rounds':8,'tools':8},validation='echo ok')
        stop_watcher.set()
        watcher.join(1)

        self.assertEqual(rt.tasks.t['status'],'已完成')
        codes=[c for c,_,_ in observed_stages]
        for expected in ('planning','waiting_response','receiving_reasoning','receiving_output','waiting_approval','tool_running','final_verify','finished'):
            self.assertIn(expected,codes)
        # Approval wait for 25s NEVER shows stalled=True
        self.assertTrue(approval_snaps)
        for snap in approval_snaps:
            self.assertEqual(snap['stageCode'],'waiting_approval')
            self.assertFalse(snap['stalled'])
        # Decision summary in round 2 & 3 has NO raw reasoning and reports real completed actions & validation state
        self.assertNotIn('SECRET_THINKING_SHOULD_NOT_LEAK',sent_prompts[1])
        self.assertIn('Runtime status:',sent_prompts[1])
        self.assertIn('write_file(app.py)',sent_prompts[1])
        self.assertIn('Validation (current version): passed (exit 0)',sent_prompts[2])

        # Modifying a file after validation passed marks current version pending re-validation while preserving prior result
        (self.root/'app.py').write_text('x = 3\n',encoding='utf8')
        rt.tasks.t['status']='已暂停'
        rt.tasks.t['lastStoppedStage']='正在接收思考增量'
        refreshed=rt.tasks.refresh_progress()
        self.assertEqual(refreshed['lastValidation']['status'],'stale')
        self.assertFalse(refreshed['lastValidation']['currentVersion'])
        self.assertTrue(refreshed['lastValidation']['previousPassed'])
        summary=rt.tasks._runtime_summary()
        self.assertIn('Previous stage: 正在接收思考增量',summary)
        self.assertIn('pending re-validation',summary)
        self.assertIn('previous version passed (exit 0)',summary)
        self.assertNotIn('SECRET_THINKING_SHOULD_NOT_LEAK',summary)

        # Switching session clears / switches taskProgress cleanly
        s['sessionId']='other-sess'
        rt.bind()
        self.assertIsNone(s['taskProgress'])

    def test_intermediate_validation_nonzero_returns_neutral_facts_and_strict_answer(self):
        import json,sys
        self.s['policy']['shell']='host'
        self._make_pkg_fixture(buggy=True)
        cmd=f"& '{sys.executable}' -B -m unittest discover -s pkg -v"
        real_run=self.a.tools.run
        terminal_calls=[]
        def spy_run(name,args,mode,*rest,**kw):
            if name=='terminal':
                terminal_calls.append((mode,args.get('command')))
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=spy_run

        seen_prompts=[]
        scripted_actions=[
            ('terminal',{'command':cmd}),  # 1: V1 baseline -> real exit 1 (neutral)
            ('terminal',{'command':cmd}),  # 2: V1 repeat -> cached exit 1 (neutral)
            ('write_file',{'path':'pkg/stage.py','content':'STAGE = 2\n'}),  # V1 -> V2
            ('terminal',{'command':cmd}),  # 3: V2 -> real exit 1 (neutral)
            ('answer','尝试提前提交'),      # 4: strict final answer still runs & blocks completion
            ('replace_text',{'path':'pkg/calc.py','old':'return a - b','new':'return a + b'}),  # V2 -> V3
            ('terminal',{'command':cmd}),  # 5: V3 -> real exit 0
            ('answer','修复并验证完成'),    # 6: reuses V3 passed=True without extra run
        ]
        def step_spy(prompt):
            seen_prompts.append(prompt)
            return scripted_actions.pop(0)

        self.t.structured=Mock(side_effect=[{'steps':['基线','推进','修复','验收']},{'pass':True,'feedback':'ok'}])
        self.a.step=Mock(side_effect=step_spy)
        self.t.run('按阶段推进并验证','human',{'rounds':12,'tools':12},validation=cmd)
        self.assertEqual(self.t.t['status'],'已完成')
        self.assertEqual(len(terminal_calls),4)
        self.assertEqual([m for m,_ in terminal_calls],['human','human','human','human'])

        val_entries=[x for x in self.t.t['log'] if x.get('validation')]
        self.assertEqual([x.get('cached') for x in val_entries],[False,True,False,False,False])
        self.assertEqual([x.get('passed') for x in val_entries],[False,False,False,False,True])
        self.assertEqual([x.get('exitCode') for x in val_entries],[1,1,1,1,0])
        self.assertNotEqual(val_entries[0]['version'],val_entries[2]['version'])

        # Intermediate real non-zero (entry 0) & intermediate cached non-zero (entry 1) & V2 real non-zero (entry 2): strictly neutral
        for idx in (0,1,2):
            self.assertNotIn('error',val_entries[idx])
            self.assertNotIn('instruction',val_entries[idx])
            self.assertEqual(val_entries[idx].get('command'),cmd)
        # Final answer failed attempt (entry 3) remains a strict failure barrier with a failure log entry
        ans_fail_idx=self.t.t['log'].index(val_entries[3])
        self.assertIn('验证命令失败',self.t.t['log'][ans_fail_idx+1].get('error',''))

        # Model prompt after first intermediate non-zero (seen_prompts[1]) and after cached hit (seen_prompts[2])
        for prompt in (seen_prompts[1],seen_prompts[2],seen_prompts[4]):
            for forbidden in ('Analyse the failure','correct the approach','Fix the previous error','验证命令失败','请分析输出并修复问题','请根据输出修正问题'):
                self.assertNotIn(forbidden,prompt)
            self.assertIn('"exitCode": 1',prompt)
            self.assertIn('"passed": false',prompt)
            self.assertIn(f'"command": {json.dumps(cmd)}',prompt)
        self.assertIn('"cached": false',seen_prompts[1])
        self.assertIn('FAILED (failures=1)',seen_prompts[1])
        self.assertIn('"cached": true',seen_prompts[2])
        self.assertIn('命中同版本验证缓存',seen_prompts[2])
        # After answer rejected by failing validation, seen_prompts[5] receives strict failure barrier
        self.assertIn('验证命令失败',seen_prompts[5])

        # Same-version 3rd repeat hits anti-loop Pause while still distinguishing cache hit from new execution
        self.t.t=None
        self._make_pkg_fixture(buggy=True)
        self.a.tools.run=real_run
        self.t.structured=Mock(return_value={'steps':['验证']})
        self.a.step=Mock(side_effect=[
            ('terminal',{'command':cmd}),
            ('terminal',{'command':cmd}),
            ('terminal',{'command':cmd}),
        ])
        self.t.run('同版本第三次缓存防循环','human',{'rounds':8,'tools':8},validation=cmd)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('命中同版本缓存',self.t.t['reason'])
        self.assertEqual((self.t.t.get('lastBlocked') or {}).get('rule'),'validation_cache_repeat')
        self.assertEqual(self.t.t['errors'],0)

        # Timeout on intermediate validation must pause safely and clear validatedAt
        self.t.t=None
        self.t.structured=Mock(return_value={'steps':['验证']})
        self.a.step=Mock(side_effect=[('terminal',{'command':cmd})])
        def timeout_run(name,args,mode,*rest,**kw):
            if name=='terminal':
                raise TimeoutError('cmd timed out')
            return real_run(name,args,mode,*rest,**kw)
        self.a.tools.run=timeout_run
        self.t.run('超时保护','human',{'rounds':6,'tools':6},validation=cmd)
        self.assertEqual(self.t.t['status'],'已暂停')
        self.assertIn('cmd timed out',self.t.t['reason'])
        self.assertIsNone(self.t.t['validatedAt'])

    @unittest.skipUnless(os.environ.get('ORBIT_TEST_CONTAINER'),'Requires normal Windows parent token')
    def test_container(self):
        result=self.a.tools.run('terminal',dict(command='Get-Location'),'human')
        self.assertIn('退出码 0',result)
        print(result)

    @unittest.skipUnless(os.environ.get('ORBIT_TEST_CONTAINER'),'Requires normal Windows parent token')
    def test_container_hides_existing_external_file(self):
        approved=[]
        self.a.tools.confirm=lambda event:approved.append(event['args']['command']) or True
        with tempfile.TemporaryDirectory() as outside:
            path=Path(outside)/'read me.txt'
            path.write_text('demo evidence',encoding='utf8')
            target=str(path).replace("'", "''")
            command=f"Select-String -LiteralPath '{target}' -Pattern 'demo'"
            result=self.a.tools.run('terminal',{'command':command},'human')
            self.assertIn('退出码 1',result)
            self.assertIn('只读附件',result)
            absent_path=str(path.with_name('missing external.txt')).replace("'", "''")
            absolute=f"Select-String -LiteralPath '{absent_path}' -Pattern 'demo'"
            result=self.a.tools.run('terminal',{'command':absolute},'human')
            self.assertIn('退出码 1',result)
            self.assertIn('可能在沙箱中不可见，也可能确实不存在',result)
            relative="Select-String -LiteralPath 'missing-relative.txt' -Pattern 'demo'"
            result=self.a.tools.run('terminal',{'command':relative},'human')
            self.assertIn('退出码 1',result)
            self.assertNotIn('只读附件',result)
        self.assertEqual(approved,[command,absolute,relative])

if __name__=='__main__':
    unittest.main()

