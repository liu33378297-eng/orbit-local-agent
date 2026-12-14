import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError,HTTPError

import manager as m
import providers
from orbit_stream import collect
from orbit_backends import Registry
from orbit_network import validate
from orbit_files import Files
from orbit_tasks import Pause,Tasks

class Finish(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.f=Files(self.root,dict(files='confirm',git=True),[],lambda:None)

    def edit(self,op,**args):
        return self.f.run(op,args,lambda diff:True,'sample')

    def test_file_history(self):
        for name,content in [('a.py','a=1'),('a.py','a=2'),('b','separate'),('a.py','a=3')]:
            self.edit('write_file',path=name,content=content)
        version=self.f.history('a.py')[1]['id']
        self.edit('restore',path='a.py',id=version)
        self.assertEqual(self.f.raw('a.py'),b'a=1')
        self.assertEqual(self.f.raw('b'),b'separate')
        self.assertEqual(len(self.f.verify('sample')),2)
        self.edit('write_file',path='fail.py',content='def f(:')
        with self.assertRaises(ValueError):
            self.f.verify('sample')

    def test_verify_allows_deleted_or_externally_updated_files(self):
        self.edit('write_file',path='temp_pack.py',content='x=1\n')
        self.edit('write_file',path='ext_edit.py',content='y=1\n')
        (self.root/'temp_pack.py').unlink()
        (self.root/'ext_edit.py').write_text('y=2\n',encoding='utf8')
        proof=self.f.verify('sample')
        self.assertIn('temp_pack.py (已删除)',proof)
        self.assertIn('ext_edit.py (写入后外部已变更)',proof)
        (self.root/'ext_edit.py').write_text('def broken(:',encoding='utf8')
        with self.assertRaises(ValueError):
            self.f.verify('sample')

    def test_git_workflow(self):
        for args in [['init','-q'],['config','user.name','Orbit test'],['config','user.email','orbit@example.invalid'],['config','commit.gpgsign','false']]:
            subprocess.run(['git',*args],cwd=self.root,check=True)
        self.edit('write_file',path='a',content='one')
        self.edit('stage',path='a')
        self.edit('unstage',path='a')
        self.assertIn('?? a',self.edit('git_status'))
        self.edit('stage',path='a')
        self.assertIsNone(self.f.git('commit',dict(message='refuse'),lambda _:False))
        self.edit('commit',message='local test')
        self.assertIn('* experiment',self.edit('new_branch',branch='experiment'))
        self.edit('write_file',path='a',content='two')
        with self.assertRaises(ValueError):
            self.edit('new_branch',branch='no')

    def test_network(self):
        allow=['example.org']
        self.assertEqual(validate('https://example.org/demo',allow).path,'/demo')
        for url in ['https://a.example.org','http://example.org','https://x@example.org','https://example.org:999','https://127.0.0.1']:
            with self.assertRaises((PermissionError,ValueError)):
                validate(url,allow)

    def test_stream(self):
        def generate(finish):
            chunks=[]
            for name,value in [('read_file','{"path":'),('','"a"}')]:
                delta=dict(tool_calls=[dict(index=0,function=dict(name=name,arguments=value))])
                chunks.append(dict(delta=delta))
            chunks.append(dict(delta={},finish_reason=finish))
            r=io.BytesIO(b''.join(b'data: '+json.dumps(dict(choices=[item])).encode()+b'\n' for item in chunks))
            r.headers={}
            return r
        updates=[]
        result=collect(generate('tool_calls'),lambda:None,updates.append)
        self.assertTrue(updates)
        self.assertEqual(result['choices'][0]['message']['tool_calls'][0]['function']['arguments'],'{"path":"a"}')
        with self.assertRaises(ValueError):
            collect(generate('length'),lambda:None,updates.append)

    def test_budget(self):
        from types import SimpleNamespace
        a=SimpleNamespace(s={'sessionId':'demo'},size=lambda x:100)
        t=Tasks(a,lambda *x:None,None)
        t.live=True
        t.start=time.monotonic()
        t.t=dict(tokens=0,limits=dict(tokens=200,seconds=1))
        b=dict(messages=[],max_tokens=1000)
        self.assertLessEqual(t.prepare(b),1)
        self.assertEqual(b['max_tokens'],52)
        t.t['tokens']=60
        with self.assertRaises(Pause):
            t.prepare(b)

    def test_registry_and_restart(self):
        (self.root/'data').mkdir()
        server=self.root/'fixture.py'
        server.write_text("""from http.server import BaseHTTPRequestHandler,HTTPServer
import sys
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"local"}]}')
HTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()
""",encoding='utf8')
        registry=Registry(self.root)
        self.addCleanup(registry.stop)
        with patch.object(providers,'REGISTERED',{}):
            for name in ['vLLM fixture','SGLang fixture']:
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1',0))
                    port=sock.getsockname()[1]
                item=dict(name=name,url='http://127.0.0.1:%d/v1'%port,model='local',ctx=2048,
                    launch=[sys.executable,str(server),str(port)])
                (self.root/'backends.json').write_text(json.dumps([item]))
                cfg=providers.normalize(registry.scan()[name])
                client=providers.Compatible(cfg)
                registry.ensure(cfg,client,lambda:None)
                first=registry.child
                first.terminate()
                first.wait(timeout=5)
                registry.ensure(cfg,client,lambda:None)
                self.assertNotEqual(first.pid,registry.child.pid)
                registry.stop()

    def test_fallback(self):
        from unittest.mock import Mock
        active=dict(external=True,engine='vLLM',model='a',ctx=4096,url='http://127.0.0.1:8000/v1')
        backup=dict(active,engine='SGLang',url='http://127.0.0.1:30000/v1',model='b')
        s=dict(active=active,routes=dict(fallback='backup'),presets=dict(backup=dict(config=backup)))
        bad=Mock()
        bad.request.side_effect=URLError('offline')
        with patch.object(m,'state',s),patch.object(m,'adapter',bad),patch.object(m,'stop'),patch.object(m.route_guard,'enabled',True,create=True),patch.object(m.route_guard,'switched',False,create=True),patch.object(providers.Compatible,'request',return_value='ok'):
            self.assertEqual(m.request('/v1/chat/completions',{}),'ok')
            self.assertEqual(s['active']['model'],'b')
            self.assertEqual(bad.request.call_count,2)
            self.assertFalse(m.fallback(active))

    def test_reasoning_isolation_streaming_non_streaming_and_cleanup(self):
        import threading
        from copy import deepcopy
        from types import SimpleNamespace
        from orbit_agent import Agent
        from orbit_runtime import Runtime
        import orbit_context, orbit_tools

        # 1) SSE stream collects reasoning_content/reasoning separately from content and tool_calls
        chunks=[
            dict(delta=dict(reasoning_content='STEP1_THOUGHT_A ')),
            dict(delta=dict(reasoning='STEP1_THOUGHT_B')),
            dict(delta=dict(tool_calls=[dict(index=0,function=dict(name='read_file',arguments='{"path":"demo.txt"}'))])),
            dict(delta={},finish_reason='tool_calls'),
        ]
        r=io.BytesIO(b''.join(b'data: '+json.dumps(dict(choices=[c])).encode()+b'\n' for c in chunks))
        r.headers={'Content-Type':'text/event-stream'}
        r_updates=[]
        collected=collect(r,lambda:None,lambda _ :None,r_updates.append)
        self.assertEqual(collected['choices'][0]['message']['reasoning_content'],'STEP1_THOUGHT_A STEP1_THOUGHT_B')
        self.assertEqual(r_updates[-1],'STEP1_THOUGHT_A STEP1_THOUGHT_B')

        # Without reasoning field, nothing is guessed or extracted from <think> tags in content
        no_r_chunks=[dict(delta=dict(content='<think>not_reasoning</think>OK')),dict(delta={},finish_reason='stop')]
        r2=io.BytesIO(b''.join(b'data: '+json.dumps(dict(choices=[c])).encode()+b'\n' for c in no_r_chunks))
        r2.headers={'Content-Type':'text/event-stream'}
        r2_updates=[]
        res2=collect(r2,lambda:None,lambda _ :None,r2_updates.append)
        self.assertNotIn('reasoning_content',res2['choices'][0]['message'])
        self.assertEqual(r2_updates,[])

        # 2) Multi-step Agent task: intermediate reasoning stays in task panel, final answer gets only final reasoning,
        #    plan/verify/summary/review reasoning never leaks, and history resend strips reasoning field.
        (self.root/'demo.txt').write_text('orbit-ok',encoding='utf8')
        db={}
        s=dict(
            history=[],memory='',workspace=str(self.root),
            active=dict(ctx=8192,external=True,model='local'),capability='native',
            sessionId='r6-sess',sampling=providers.sampling({'maxOutput':2048}),
            policy=dict(files='confirm',shell='host',git=False,prompt='',replacePrompt=False,domains='',snapshot=''),
        )
        lib=SimpleNamespace(p={'id':'r6-proj','policy':dict(s['policy'])},flush=lambda:None)
        with patch.object(orbit_tools,'WORK',self.root):
            ag=Agent(s,threading.RLock(),lambda:None,None,lambda k,d:deepcopy(db.get(k,d)),lambda k,v:db.update({k:deepcopy(v)}))
            ag.size=orbit_context.estimate
            rt=Runtime(ag,lib,lambda k,d:deepcopy(db.get(k,d)),lambda k,v:db.update({k:deepcopy(v)}))
            self.addCleanup(rt.close)
            seen_payloads=[]

            def fake_req(path,body,timeout):
                seen_payloads.append(deepcopy(body))
                rf=body.get('response_format',{}).get('json_schema',{}).get('schema',{}).get('properties',{})
                if 'steps' in rf:
                    resp={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'steps':['read demo','answer']}),'reasoning_content':'PLAN_THOUGHT_MUST_NOT_LEAK'}}]}
                    b=io.BytesIO(json.dumps(resp).encode()); b.headers={'Content-Type':'application/json'}; return b
                if 'pass' in rf:
                    resp={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'pass':True,'feedback':'ok'}),'reasoning_content':'VERIFY_THOUGHT_MUST_NOT_LEAK'}}]}
                    b=io.BytesIO(json.dumps(resp).encode()); b.headers={'Content-Type':'application/json'}; return b
                # Step 1 (streaming): tool call with intermediate reasoning
                if not rt.tasks.t['log']:
                    ev=[
                        {'choices':[{'delta':{'reasoning_content':'INTERMEDIATE_STEP_REASONING'}}]},
                        {'choices':[{'delta':{'tool_calls':[{'index':0,'function':{'name':'read_file','arguments':'{"path":"demo.txt"}'}}]}}]},
                        {'choices':[{'delta':{},'finish_reason':'tool_calls'}]},
                    ]
                    sr=io.BytesIO(b''.join(b'data: '+json.dumps(x).encode()+b'\n' for x in ev))
                    sr.headers={'Content-Type':'text/event-stream'}
                    return sr
                # Step 2 (non-streaming JSON): final answer with final reasoning
                resp={'choices':[{'finish_reason':'stop','message':{'content':'文件内容是 orbit-ok','reasoning_content':'FINAL_ANSWER_REASONING'}}]}
                b=io.BytesIO(json.dumps(resp).encode()); b.headers={'Content-Type':'application/json'}; return b

            ag.request=fake_req
            rt.tasks.run('读取 demo.txt','human',{'rounds':8})
            self.assertEqual(rt.tasks.t['status'],'已完成')
            self.assertEqual(s['partialReasoning'],'')
            self.assertEqual(rt.tasks.t['stepReasoning'],'')
            self.assertEqual(rt.tasks.t['reasoningSteps'],[{'round':1,'action':'read_file','reasoning':'INTERMEDIATE_STEP_REASONING'}])
            self.assertEqual(s['history'][-1]['content'],'文件内容是 orbit-ok')
            self.assertEqual(s['history'][-1]['reasoning'],'FINAL_ANSWER_REASONING')

            # Intermediate reasoning, plan reasoning, verify reasoning did NOT leak into subsequent model prompts
            step2_req=seen_payloads[2]
            self.assertNotIn('INTERMEDIATE_STEP_REASONING',json.dumps(step2_req,ensure_ascii=False))
            self.assertNotIn('PLAN_THOUGHT_MUST_NOT_LEAK',json.dumps(step2_req,ensure_ascii=False))

            # Resending history in next turn strips 'reasoning' from all messages
            msgs=ag.context('next turn')
            for msg in msgs:
                self.assertNotIn('reasoning',msg)
                self.assertNotIn('FINAL_ANSWER_REASONING',msg['content'])

            # Cancellation / pause clears temporary reasoning state
            s['partialReasoning']='STALE_PARTIAL'
            def cancel_req(path,body,timeout):
                raise InterruptedError('cancel')
            ag.request=cancel_req
            rt.tasks.run('will cancel','human',{'rounds':4})
            self.assertEqual(rt.tasks.t['status'],'已取消')
            self.assertEqual(s['partialReasoning'],'')
            self.assertEqual(rt.tasks.t['stepReasoning'],'')

    @unittest.skipUnless(os.getenv('ORBIT_TEST_CONTAINER'),'requires normal Windows parent token')
    def test_sandbox_copy(self):
        from win_shell import Process
        p=Process(self.root,True,{'demo/a.txt':b'source'})
        try:
            p.input.write((json.dumps(dict(marker='checked',command='Get-Content demo/a.txt; Set-Content demo/a.txt changed'))+'\n').encode())
            result=b''
            while b'checked:' not in result:
                data=p.output.read(4096)
                if not data:break
                result+=data
            self.assertIn(b'source',result)
            self.assertIn(b'checked:0|work:',result)
            self.assertFalse((self.root/'demo').exists())
        finally:
            p.close()

