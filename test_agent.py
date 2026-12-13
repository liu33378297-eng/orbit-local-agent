import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import manager as m
from orbit_agent import Agent
from orbit_tools import review,local_file,mcp
import json
import sys


class Tests(unittest.TestCase):
    def setUp(self):
        self.s=dict(history=[],active={'ctx':4096})
        self.a=Agent(self.s,threading.RLock(),lambda:None,None,lambda n,d:d,lambda *_:None)
        self.s['history'].append({'role':'user','content':'PRIVATE_PREVIOUS_TURN'})

    def test_isolated(self):
        def mock(messages,**kw):
            self.assertEqual([x['role'] for x in messages],['system','user'])
            self.assertNotIn('PRIVATE_PREVIOUS_TURN',str(messages))
            return '{"verdict":"DENY","reason":"unsafe"}'
        self.a.tools.complete=mock
        with patch('orbit_tools.shell') as execute:
            self.assertIsNone(self.a.tools.run('terminal',dict(command='Get-Date'),'review'))
            execute.assert_not_called()
        with self.assertRaises(ValueError):
            review('Get-Date','review',lambda *a,**k:'yes')

    def test_human(self):
        def wait():
            return self.a.tools.run('terminal',dict(command='Get-Date'),'human')
        with patch('orbit_tools.shell') as execute:
            t=threading.Thread(target=wait,daemon=True)
            t.start()
            for _ in range(100):
                if self.s['pending']:break
                time.sleep(.01)
            self.assertFalse(self.a.decide(dict(id='stale',approved=True)))
            d=dict(id=self.s['pending']['id'],approved=False)
            self.assertTrue(self.a.decide(d))
            t.join(2)
            self.assertFalse(self.a.decide(d))
            execute.assert_not_called()

    def test_files(self):
        with TemporaryDirectory() as d,patch('orbit_tools.WORK',Path(d)):
            local_file('dir/test.txt','中文')
            self.assertEqual(local_file('dir/test.txt'),'中文')
            for name in ('../escape','C:/x','NUL','a:file'):
                with self.assertRaises(ValueError):
                    local_file(name)

    def test_restart(self):
        with TemporaryDirectory() as d,patch.object(m,'DATA',Path(d)):
            def start():
                return Agent(dict(history=[]),threading.RLock(),lambda:None,None,m.read,m.save)
            m.save('memory.json','偏好中文')
            start().commit('问','答')
            restored=start().s
            self.assertEqual(restored['memory'],'偏好中文')
            self.assertEqual(restored['history'][-1]['content'],'答')

    def test_compression(self):
        self.s['history']=[dict(role=r,content='a'*500) for _ in range(8) for r in ('user','assistant')]
        self.a.size=len
        self.a.complete=lambda *a,**k:'可用摘要'
        messages=self.a.context('new')
        self.assertGreater(self.s['compressed'],0)
        self.assertIn('可用摘要',messages[0]['content'])
        self.assertEqual(len(self.s['history']),16)
        self.assertEqual(messages[-1]['content'],'new')

    def test_review_errors(self):
        with patch('orbit_tools.shell') as execute:
            for response in ('{}','{"verdict":"ALLOW","reason":""}','not json'):
                self.a.tools.complete=lambda *a,**k:response
                with self.assertRaises(ValueError):
                    self.a.tools.run('terminal',dict(command='Get-Location'),'review')
            self.s['active']=None
            with self.assertRaises(ValueError):
                self.a.tools.run('terminal',dict(command='Get-Location'),'explain')
            execute.assert_not_called()

    def test_approval_timeout(self):
        import itertools
        with patch('orbit_tools.shell') as execute,patch('orbit_agent.time.monotonic',side_effect=itertools.chain([0,0,0],itertools.repeat(301))):
            with self.assertRaises(TimeoutError):
                self.a.tools.run('terminal',dict(command='Get-Location'),'human')
            execute.assert_not_called()
            self.assertIsNone(self.s['pending'])

    def test_stdio(self):
        code="""import json,sys
for line in sys.stdin:
 o=json.loads(line)
 if 'id' in o:
  r={'initialize':{'protocolVersion':'2025-06-18'},'tools/list':{'tools':[{'name':'test'}]},'tools/call':{'content':[{'type':'text','text':'pong'}]}}
  print(json.dumps(dict(jsonrpc='2.0',result=r[o['method']],id=o['id'])),flush=True)
"""
        entry=dict(command=sys.executable,args=['-c',code])
        self.assertEqual(mcp(entry,lambda:None)[0]['name'],'test')
        self.assertIn('pong',mcp(entry,lambda:None,'test',{}))

    def test_explain_stability_retry_isolation_and_route_restore(self):
        from copy import deepcopy
        from orbit_stream import EmptyOutputError, TruncatedOutputError
        self.s['memory']='SECRET_MEMORY'
        self.s['skills']=[{'name':'SECRET_SKILL','description':'secret','enabled':True}]
        seen_calls=[]

        def check_stateless(messages,schema=None,limit=768):
            self.assertEqual([x['role'] for x in messages],['system','user'])
            txt=str(messages)
            self.assertNotIn('PRIVATE_PREVIOUS_TURN',txt)
            self.assertNotIn('SECRET_MEMORY',txt)
            self.assertNotIn('SECRET_SKILL',txt)
            self.assertEqual(set((schema or {}).get('properties',{})),{'effect','risk'})
            seen_calls.append(limit)

        # 1) Empty, invalid JSON, missing fields, timeout -> 0 confirm, 0 shell
        with patch('orbit_tools.shell') as execute,patch.object(self.a.tools,'confirm') as confirm_mock:
            self.a.tools.complete=lambda *a,**k: (_ for _ in ()).throw(EmptyOutputError('empty',kind='empty'))
            with self.assertRaises(ValueError):
                self.a.tools.run('terminal',dict(command='Get-Location'),'explain')
            for bad in ('not json','{}','{"effect":"x"}','{"effect":"x","risk":"  "}'):
                self.a.tools.complete=lambda *a,r=bad,**k: r
                with self.assertRaises(ValueError):
                    self.a.tools.run('terminal',dict(command='Get-Location'),'explain')
            self.a.tools.complete=lambda *a,**k: (_ for _ in ()).throw(TimeoutError('timed out'))
            with self.assertRaises(TimeoutError):
                self.a.tools.run('terminal',dict(command='Get-Location'),'explain')
            confirm_mock.assert_not_called()
            execute.assert_not_called()

        # 2) Truncated once -> retries once with expanded limit -> confirm called once -> approved => 1 execution
        self.s['active']={'ctx':8192,'model':'reviewer-m'}
        seen_calls.clear()
        attempt={'n':0}
        def trunc_then_ok(messages,schema=None,limit=768):
            check_stateless(messages,schema,limit)
            attempt['n']+=1
            if attempt['n']==1:
                raise TruncatedOutputError('length',kind='length')
            return '{"effect":"显示当前目录","risk":"只读无副作用"}'

        self.a.tools.complete=trunc_then_ok
        exec_count={'n':0}
        def confirm_check(ev):
            self.assertEqual(exec_count['n'],0)
            self.assertIn('作用：显示当前目录',ev['note'])
            self.assertIn('风险：只读无副作用',ev['note'])
            return True
        self.a.tools.confirm=confirm_check
        with patch('orbit_tools.shell',side_effect=lambda *a: (exec_count.__setitem__('n',exec_count['n']+1) or '退出码 0\nG:\\agent')) as execute:
            out=self.a.tools.run('terminal',dict(command='Get-Location'),'explain')
            self.assertIn('退出码 0',out)
            self.assertEqual(exec_count['n'],1)
            self.assertEqual(len(seen_calls),2)
            self.assertGreater(seen_calls[1],seen_calls[0])

        # 3) Explain denied by user -> 0 execution
        attempt['n']=0
        self.a.tools.confirm=lambda ev: False
        with patch('orbit_tools.shell') as execute:
            self.assertIsNone(self.a.tools.run('terminal',dict(command='Get-Location'),'explain'))
            execute.assert_not_called()

        # 4) Route restore on summary_engine('review') failure
        main_cfg=dict(external=True,engine='OpenAI Compatible',url='http://127.0.0.1:9000/v1',model='main-m',ctx=4096)
        rev_cfg=dict(external=True,engine='OpenAI Compatible',url='http://127.0.0.1:9001/v1',model='rev-m',ctx=8192)
        fake_state=dict(
            active=dict(main_cfg),requested=dict(main_cfg),
            routes=dict(review='rev'),
            presets=dict(rev=dict(config=rev_cfg,sampling={'maxOutput':2048})),
            sampling={'temperature':0.2,'maxOutput':1536},
            lastRoute='main-route',
        )
        loaded=[]
        with patch.object(m,'state',fake_state),patch.object(m,'load',side_effect=lambda c: (loaded.append(c['model']),fake_state.update(active=dict(c)))):
            with self.assertRaises(RuntimeError):
                with m.summary_engine('review'):
                    self.assertEqual(fake_state['active']['model'],'rev-m')
                    self.assertEqual(fake_state['sampling']['maxOutput'],2048)
                    raise RuntimeError('explain failed')
            self.assertEqual(loaded,['rev-m','main-m'])
            self.assertEqual(fake_state['active']['model'],'main-m')
            self.assertEqual(fake_state['sampling']['maxOutput'],1536)
            self.assertEqual(fake_state['lastRoute'],'main-route')

    def test_agent_metrics_streaming_non_streaming_and_boundaries(self):
        import io
        from copy import deepcopy
        from types import SimpleNamespace
        import orbit_context
        import orbit_tools
        from orbit_runtime import Runtime

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'demo.txt').write_text('orbit-metrics-ok', encoding='utf8')
            db = {}
            s = dict(
                history=[], memory='', workspace=str(root),
                active=dict(ctx=8192, external=True, model='main-m'), capability='native',
                sessionId='m-sess', projectId='m-proj', sampling=m.providers.sampling({'maxOutput': 1024}),
                policy=dict(files='confirm', shell='host', git=False, prompt='', replacePrompt=False, domains='', snapshot=''),
                first=None, speed=None, error='stale-error',
            )
            lib = SimpleNamespace(p={'id': 'm-proj', 'policy': dict(s['policy'])}, flush=lambda: None)
            with patch.object(orbit_tools, 'WORK', root):
                ag = Agent(s, threading.RLock(), lambda: None, None,
                           lambda k, d: deepcopy(db.get(k, d)), lambda k, v: db.update({k: deepcopy(v)}))
                ag.size = orbit_context.estimate
                rt = Runtime(ag, lib, lambda k, d: deepcopy(db.get(k, d)), lambda k, v: db.update({k: deepcopy(v)}))
                self.addCleanup(rt.close)
                self.assertIsNone(s['first'])
                self.assertIsNone(s['speed'])
                self.assertEqual(s['error'], '')

                # 1) Multi-round SSE Agent task with plan + review + verify; aux calls must not overwrite first/speed
                def make_sse(items):
                    raw = b''.join(b'data: ' + json.dumps(x, ensure_ascii=False).encode('utf8') + b'\n' for x in items)
                    resp = io.BytesIO(raw)
                    resp.headers = {'Content-Type': 'text/event-stream'}
                    return resp

                def fake_req(path, body, timeout):
                    rf = body.get('response_format', {}).get('json_schema', {}).get('schema', {}).get('properties', {})
                    if 'steps' in rf:
                        b = io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'steps': ['run cmd', 'answer']})}}]}).encode())
                        b.headers = {'Content-Type': 'application/json'}
                        return b
                    if 'verdict' in rf:
                        b = io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'verdict': 'ALLOW', 'reason': '安全只读'})}}]}).encode())
                        b.headers = {'Content-Type': 'application/json'}
                        return b
                    if 'pass' in rf:
                        b = io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'pass': True, 'feedback': 'ok'})}}]}).encode())
                        b.headers = {'Content-Type': 'application/json'}
                        return b
                    if not rt.tasks.t['log']:
                        return make_sse([
                            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': '{"command":"Get-Location"}'}}]}}]},
                            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'prompt_tokens': 20, 'completion_tokens': 11}, 'timings': {'predicted_per_second': 33.34}},
                        ])
                    return make_sse([
                        {'choices': [{'delta': {'content': '当前目录'}}]},
                        {'choices': [{'delta': {'content': '已确认。'}}]},
                        {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 30, 'completion_tokens': 21}, 'timings': {'predicted_per_second': 48.26}},
                    ])

                ag.request = fake_req
                ticks = iter([1.0 + i * 0.1 for i in range(100)])
                with patch('orbit_tools.shell', return_value='退出码 0\n' + str(root)), \
                     patch.object(rt, 'execute', return_value='退出码 0\n' + str(root)), \
                     patch('orbit_stream.time.monotonic', side_effect=lambda: next(ticks)), \
                     patch('orbit_agent.time.monotonic', side_effect=lambda: next(ticks)):
                    rt.tasks.run('检查目录', 'review', {'rounds': 8})
                self.assertEqual(rt.tasks.t['status'], '已完成')
                self.assertIs(type(s['first']), int)
                self.assertGreaterEqual(s['first'], 0)
                self.assertEqual(s['speed'], 48.3)

                # 2) Non-streaming fallback (HTTP 400 on stream=True -> stream=False without timings)
                from urllib.error import HTTPError
                clock = [100.0]
                def fallback_req(path, body, timeout):
                    rf = body.get('response_format', {}).get('json_schema', {}).get('schema', {}).get('properties', {})
                    if 'steps' in rf:
                        clock[0] += 5.0
                        b = io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["answer"]}'}}]}).encode())
                        b.headers = {'Content-Type': 'application/json'}
                        return b
                    if 'pass' in rf:
                        clock[0] += 2.0
                        b = io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]}).encode())
                        b.headers = {'Content-Type': 'application/json'}
                        return b
                    if body.get('stream'):
                        raise HTTPError('http://127.0.0.1/v1/chat/completions', 400, 'Bad Request', {}, io.BytesIO(b''))
                    clock[0] += 0.25
                    b = io.BytesIO(json.dumps({
                        'choices': [{'finish_reason': 'stop', 'message': {'content': '非流式回退结果'}}],
                        'usage': {'prompt_tokens': 10, 'completion_tokens': 15},
                    }).encode())
                    b.headers = {'Content-Type': 'application/json'}
                    return b

                ag.request = fallback_req
                with patch('time.monotonic', side_effect=lambda: clock[0]):
                    rt.tasks.run('非流式测试', 'human', {'rounds': 4})
                self.assertEqual(rt.tasks.t['status'], '已完成')
                self.assertEqual(s['first'], 250)
                self.assertEqual(s['speed'], 60.0)

                # 3) Abnormal abort / cancel resets metrics without leaving stale values
                def boom_req(path, body, timeout):
                    raise RuntimeError('backend down')
                ag.request = boom_req
                with self.assertRaises(RuntimeError):
                    rt.tasks.run('异常中止', 'human', {'rounds': 4})
                self.assertIsNone(s['first'])
                self.assertIsNone(s['speed'])

                # 4) Session switch / clear in manager.work resets first, speed, error
                s.update(first=123, speed=45.6, error='old error')
                from orbit_runtime import Runtime as _Rt
                with patch.object(m, 'state', s), patch.object(m, 'runtime', rt), \
                     patch.object(m, 'library', SimpleNamespace(change=lambda d: s.update(sessionId='new-sess'), db={'memories': [], 'projects': {}}, p=lib.p)), \
                     patch.object(m, 'stale_presets', return_value=[]), \
                     patch.object(m, 'save'), patch.object(m, 'read', return_value=[]), patch.object(m, 'stop'):
                    m.work('library', {'op': 'new'})
                self.assertIsNone(s['first'])
                self.assertIsNone(s['speed'])
                self.assertEqual(s['error'], '')


def integration():
    guard=m.gpu.child_guard()
    m.scan()
    with TemporaryDirectory() as d:
        m.DATA=Path(d)
        m.history.clear()
        m.state['memory']=''
        cfg=dict(model=str(m.DEFAULT),engine='ROCm 2.86.1',ctx=4096,layers=99,fa='auto')
        try:
            m.load(cfg)
            t=m.agent.tools
            for mode in ('allow','human','review','explain'):
                def approve():
                    for _ in range(1200):
                        if m.state['pending']:
                            m.agent.decide(dict(id=m.state['pending']['id'],approved=True))
                            return
                        time.sleep(.1)
                if mode in ('human','explain'):
                    threading.Thread(target=approve,daemon=True).start()
                print(mode,t.run('terminal',dict(command='Get-Location'),mode),m.state['events'][-1]['note'],flush=True)
            t.confirm=lambda e:e['name']=='terminal' and e['args']=={'command':'Get-Location'}
            m.agent.run('请使用 terminal 执行 Get-Location，告诉我实际工作目录。','human')
            print(m.history,m.state['events'][-1],flush=True)
            assert len(m.state['events'])>=5 and 'workspace' in m.history[-1]['content']
            m.generate(m.agent.context('Reply only OK.'))
            print(m.history[-1],flush=True)
        finally:
            m.stop()


if __name__=='__main__':
    if '--live' in sys.argv:
        integration()
    else:
        unittest.main()

