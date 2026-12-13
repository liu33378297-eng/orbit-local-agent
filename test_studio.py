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
        self.t.structured=Mock(return_value={'steps':['test']})
        self.a.step=Mock(return_value=('write_file',dict(path='file',content='new')))
        def refuse(event):
            self.assertIn('+new',event['diff'])
            return False
        self.a.tools.confirm=refuse
        self.t.run('goal','human',{})
        self.assertEqual(self.t.t['status'],'已取消')
        self.assertFalse((self.root/'file').exists())
        self.assertEqual(self.s['events'][-1]['status'],'人工拒绝')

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

