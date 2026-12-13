import io
from contextlib import contextmanager
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import orbit_mcp
import orbit_tools


@contextmanager
def temporary_env(**updates):
    previous={name:os.environ.get(name) for name in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for name,value in previous.items():
            if value is None:
                os.environ.pop(name,None)
            else:
                os.environ[name]=value


SERVER_SCRIPT = """
import json, os, sys
for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    m = req.get('method')
    if m == 'initialize':
        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': '2025-06-18'}}), flush=True)
    elif m == 'notifications/initialized':
        continue
    elif m == 'tools/list':
        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'tools': [
            {'name': 'ping', 'description': 'ping tool', 'inputSchema': {'type': 'object'}, 'annotations': {'readOnlyHint': True}},
            {'name': 'write_note', 'description': 'write tool', 'inputSchema': {'type': 'object'}}
        ]}}), flush=True)
    elif m == 'tools/call':
        name = req['params']['name']
        if req['params'].get('arguments', {}).get('crash'):
            sys.exit(1)
        args=req['params']['arguments']
        if args.get('rpcError'):
            print(json.dumps({'jsonrpc':'2.0','id':req['id'],'error':{'code':-32000,'message':os.getenv('ORBIT_MCP_CHILD_SECRET','error')}}),flush=True)
            continue
        result={'ok':True,'tool':name,'pid':os.getpid()}
        if args.get('environment'):
            result.update(value=os.getenv('ORBIT_MCP_SHARED'),empty=os.getenv('ORBIT_MCP_EMPTY'),
                          secret=os.getenv('ORBIT_MCP_CHILD_SECRET'),cwd=os.getcwd(),args=sys.argv[1:])
        if args.get('toolError'):
            result['content']='details ' * args.get('length',1)
            result['isError']=True
        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}),flush=True)
"""


class MCPTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.cfg_path = self.root / 'mcp.json'
        self.script = self.root / 'mock_mcp.py'
        self.script.write_text(SERVER_SCRIPT, 'utf8')
        self.cfg = {
            'demo': {
                'transport': 'stdio',
                'enabled': True,
                'command': str(Path(sys.executable)),
                'args': ['-u', str(self.script)],
                'disabledTools': [],
            }
        }
        orbit_mcp.save_config(self.cfg_path, self.cfg)

    def test_4_7_03_config_atomic_save_and_tool_disable(self):
        # Legacy mcp.json readable
        loaded = orbit_mcp.load_config(self.cfg_path)
        self.assertIn('demo', loaded)

        # Failed save does not corrupt original mcp.json
        orig_text = self.cfg_path.read_text('utf8')
        with self.assertRaises(ValueError):
            orbit_mcp.save_config(self.cfg_path, 'not-a-dict')
        self.assertEqual(self.cfg_path.read_text('utf8'), orig_text)

        # Disable 'write_note' -> excluded from discovered tools and blocked on direct call
        loaded['demo']['disabledTools'] = ['write_note']
        orbit_mcp.save_config(self.cfg_path, loaded)
        mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
        self.addCleanup(mgr.close_all)
        tools = mgr.discover(lambda: None)
        self.assertIn('mcp.demo.ping', tools)
        self.assertNotIn('mcp.demo.write_note', tools)
        with self.assertRaises(ValueError):
            mgr.call('mcp.demo.write_note', {}, lambda: None)

    def test_4_7_04_persistent_stdio_reuse_disconnect_no_replay_and_cleanup(self):
        mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
        self.addCleanup(mgr.close_all)
        mgr.discover(lambda: None)

        # Two consecutive calls reuse the exact same child PID
        r1 = json.loads(mgr.call('mcp.demo.ping', {}, lambda: None))
        r2 = json.loads(mgr.call('mcp.demo.ping', {}, lambda: None))
        self.assertEqual(r1['pid'], r2['pid'])
        self.assertEqual(mgr.status()[0]['callCount'], 2)

        # Simulate crash during unconfirmed write call -> raises, does NOT auto-replay
        with self.assertRaises(ValueError):
            mgr.call('mcp.demo.write_note', {'crash': True}, lambda: None)
        self.assertEqual(mgr.status()[0]['status'], '错误')

        # Explicit reconnect recovers with a fresh PID
        mgr.reconnect('demo', lambda: None)
        r3 = json.loads(mgr.call('mcp.demo.ping', {}, lambda: None))
        self.assertNotEqual(r3['pid'], r1['pid'])
        self.assertEqual(mgr.status()[0]['status'], '已连接')

        # Exit cleanup closes process cleanly
        proc = mgr.sessions['demo'].proc
        mgr.close_all()
        self.assertIsNotNone(proc.poll())

    def test_4_7_05_http_mcp_init_list_call_auth_timeout_and_secret_redaction(self):
        secret = 'super_secret_token_999'
        os.environ['ORBIT_API_TEST_MCP'] = secret
        self.addCleanup(lambda: os.environ.pop('ORBIT_API_TEST_MCP', None))

        http_cfg = {
            'web': {
                'transport': 'http',
                'enabled': True,
                'url': 'https://mcp.example.com/mcp',
                'keyEnv': 'ORBIT_API_TEST_MCP',
                'timeout': 5,
                'disabledTools': [],
            }
        }
        orbit_mcp.save_config(self.cfg_path, http_cfg)
        mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)

        class FakeHTTPResp:
            def __init__(self, payload, ctype='application/json'):
                self.buf = io.BytesIO(payload.encode('utf8'))
                self.headers = {'Content-Type': ctype, 'Mcp-Session-Id': 'sess-1'}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return self.buf.read()
            def readline(self):
                return self.buf.readline()

        seen_auth = []

        def fake_urlopen(req, timeout=20):
            seen_auth.append(req.headers.get('Authorization'))
            body = json.loads(req.data.decode('utf8'))
            m = body.get('method')
            if m == 'initialize':
                return FakeHTTPResp(json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': {'protocolVersion': '2025-06-18'}}))
            if m == 'notifications/initialized':
                return FakeHTTPResp('')
            if m == 'tools/list':
                sse = 'data: ' + json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': {'tools': [{'name': 'fetch', 'description': 'fetch url'}]}}) + '\n\n'
                return FakeHTTPResp(sse, ctype='text/event-stream')
            if m == 'tools/call':
                args=body['params']['arguments']
                result={'content': ('details '*1500 if args.get('toolError') else 'ok')}
                if args.get('toolError'):
                    result['isError']=True
                return FakeHTTPResp(json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': result}))
            raise AssertionError(m)

        with patch('orbit_mcp.urlopen', side_effect=fake_urlopen):
            tools = mgr.discover(lambda: None)
            self.assertIn('mcp.web.fetch', tools)
            out = json.loads(mgr.call('mcp.web.fetch', {'url': 'https://a.test'}, lambda: None))
            self.assertEqual(out['content'], 'ok')
            state={'events':[]}
            tools=orbit_tools.Tools(state,lambda:None,None,lambda _:True)
            tools.mcp_mgr=mgr
            tools.discover()
            out=tools.run('mcp.web.fetch',{'toolError':True},'human')
            self.assertNotIn('isError',out)
            self.assertEqual(state['events'][-1]['status'],'失败')
            self.assertIs(state['events'][-1]['isError'],True)
            self.assertEqual(state['mcpServers'][0]['callCount'],2)
            self.assertIn('isError',state['mcpServers'][0]['lastError'])
            tools.run('mcp.web.fetch',{},'human')
            self.assertEqual(state['events'][-1]['status'],'已完成')
            self.assertEqual(state['mcpServers'][0]['lastError'],'')
            self.assertTrue(all(a == f'Bearer {secret}' for a in seen_auth))

        # Auth failure (401)
        def auth_fail(req, timeout=20):
            raise HTTPError(req.full_url, 401, 'Unauthorized', {}, io.BytesIO(b''))

        with patch('orbit_mcp.urlopen', side_effect=auth_fail):
            with self.assertRaises(PermissionError) as ctx:
                mgr.reconnect('web', lambda: None)
            self.assertIn('鉴权失败', str(ctx.exception))
            self.assertNotIn(secret, mgr.status()[0]['lastError'])

        # Timeout & secret redaction
        def timeout_fail(req, timeout=20):
            raise URLError(f'timed out with {secret}')

        with patch('orbit_mcp.urlopen', side_effect=timeout_fail):
            with self.assertRaises(TimeoutError):
                mgr.reconnect('web', lambda: None)
            self.assertNotIn(secret, mgr.status()[0]['lastError'])

    def test_save_mcp_refreshes_remote_tools_when_server_disabled(self):
        state = {'events': []}
        tools = orbit_tools.Tools(state, lambda: None, None, lambda e: True)
        tools.mcp_mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
        self.addCleanup(tools.close_mcp)
        tools.discover()
        self.assertIn('mcp.demo.ping', tools.remote)
        self.assertIn('mcp.demo.ping', state['mcp'])

        # Disable entire server via save_mcp -> remote & state['mcp'] cleared immediately
        disabled_cfg = dict(self.cfg)
        disabled_cfg['demo'] = dict(self.cfg['demo'], enabled=False)
        tools.save_mcp(disabled_cfg)
        self.assertEqual(tools.remote, {})
        self.assertEqual(state['mcp'], [])
        self.assertEqual(tools.mcp_mgr.sessions, {})

    def test_calls_publish_counts_and_errors_without_discovery(self):
        state={'events':[]}
        tools=orbit_tools.Tools(state,lambda:None,None,lambda _:True)
        tools.mcp_mgr=orbit_mcp.MCPManager(self.cfg_path,self.root)
        self.addCleanup(tools.close_mcp)
        tools.discover()
        with patch.object(tools.mcp_mgr,'discover',side_effect=AssertionError('调用不应重新发现工具')):
            tools.run('mcp.demo.ping',{},'human')
            self.assertEqual(state['mcpServers'][0]['callCount'],1)
            out=tools.run('mcp.demo.ping',{'toolError':True,'length':1500},'human')
            self.assertNotIn('isError',out)
            self.assertEqual(state['mcpServers'][0]['callCount'],2)
            self.assertIn('isError',state['mcpServers'][0]['lastError'])
            self.assertEqual(state['events'][-1]['status'],'失败')
            self.assertIs(state['events'][-1]['isError'],True)
            tools.run('mcp.demo.ping',{},'human')
            self.assertEqual(state['events'][-1]['status'],'已完成')
            self.assertEqual(state['mcpServers'][0]['lastError'],'')
            with self.assertRaises(ValueError):
                tools.run('mcp.demo.ping',{'crash':True},'human')
            self.assertEqual(state['mcpServers'][0]['callCount'],3)
            self.assertIn('断开',state['mcpServers'][0]['lastError'])
            self.assertEqual(state['events'][-1]['status'],'已中止')
            self.assertNotIn('isError',state['events'][-1])

    def test_offline_access_denial_suggests_workspace_and_attachment(self):
        from types import SimpleNamespace
        state={'events':[],'policy':{'shell':'offline','snapshot':'README.md'},'terminals':{}}
        approve=[]
        tools=orbit_tools.Tools(state,lambda:None,None,lambda event:(approve.append(event) or True))
        tools.runtime=SimpleNamespace(tasks=SimpleNamespace(live=False),start_dir=lambda *a:'work:/',
            execute=lambda *a:'退出码 1\nAccess is denied',audit=lambda:None)
        result=tools.run('terminal',{'command':'Get-Location'},'human')
        self.assertEqual(len(approve),1)
        for text in ('离线终端','work:/','工作区','只读附件'):
            self.assertIn(text,result)
        self.assertIn('工作区',state['events'][-1]['output'])
        self.assertEqual(state['policy']['shell'],'offline')

    def test_stdio_environment_isolation_redaction_edit_and_reload(self):
        cwd=self.root/'folder with spaces'
        cwd.mkdir()
        secret='FAKE_"MCP_TEST_SECRET'
        a=dict(self.cfg['demo'],cwd=str(cwd),args=['-u',str(self.script),'arg with spaces'],
               timeout=4,disabledTools=['write_note'],env={'ORBIT_MCP_SHARED':'one','ORBIT_MCP_EMPTY':''},
               envRefs={'ORBIT_MCP_CHILD_SECRET':'ORBIT_MCP_TEST_SOURCE'})
        b=dict(a,env={'ORBIT_MCP_SHARED':'two'},envRefs={})
        orbit_mcp.save_config(self.cfg_path,{'demo':a,'second':b})
        mgr=orbit_mcp.MCPManager(self.cfg_path,self.root)
        self.addCleanup(mgr.close_all)
        with temporary_env(ORBIT_MCP_TEST_SOURCE=secret,ORBIT_MCP_SHARED='parent'):
            mgr.discover(lambda:None)
            read=lambda alias:json.loads(mgr.call(f'mcp.{alias}.ping',{'environment':True},lambda:None))
            one,two=read('demo'),read('second')
            self.assertEqual((one['value'],two['value'],os.getenv('ORBIT_MCP_SHARED')),('one','two','parent'))
            self.assertEqual((one['empty'],two['empty']),('',None))
            self.assertEqual(one['cwd'],str(cwd))
            self.assertEqual(one['args'],['arg with spaces'])
            self.assertEqual(one['secret'],'***')
            self.assertNotIn('MCP_TEST_SECRET',json.dumps(mgr.status()))
            self.assertNotIn('MCP_TEST_SECRET',self.cfg_path.read_text('utf8'))
            reported=mgr.call('mcp.demo.ping',{'environment':True,'toolError':True,'length':1500},lambda:None)
            self.assertTrue(reported.is_error)
            self.assertIn('***',reported)
            self.assertNotIn('MCP_TEST_SECRET',reported)
            with self.assertRaisesRegex(ValueError,r'^.*\*\*\*.*$') as caught:
                mgr.call('mcp.demo.ping',{'rpcError':True},lambda:None)
            self.assertNotIn('MCP_TEST_SECRET',str(caught.exception))
            mgr.update_server('demo',{'timeout':5},env_rows=[
                {'name':'ORBIT_MCP_SHARED','mode':'value','value':'edited'},
                {'name':'ORBIT_MCP_CHILD_SECRET','mode':'keep'}])
            mgr.reconnect('demo',lambda:None)
            edited=read('demo')
            self.assertEqual(edited['value'],'edited')
            self.assertIsNone(edited['empty'])
            self.assertEqual(read('second')['pid'],two['pid'])
            mgr.update_server('demo',{'enabled':False})
            self.assertNotIn('demo',mgr.sessions)
            mgr.update_server('demo',{'enabled':True})
            saved=mgr.servers()['demo']
            self.assertEqual({k:saved[k] for k in ('cwd','args','disabledTools','envRefs')},
                             {k:a[k] for k in ('cwd','args','disabledTools','envRefs')})
            mgr.close_all()
            reopened=orbit_mcp.MCPManager(self.cfg_path,self.root)
            self.addCleanup(reopened.close_all)
            reopened.discover(lambda:None)
            self.assertEqual(json.loads(reopened.call('mcp.demo.ping',{'environment':True},lambda:None))['value'],'edited')
            os.environ.pop('ORBIT_MCP_TEST_SOURCE')
            with patch.object(orbit_mcp.subprocess,'Popen',side_effect=AssertionError('缺少引用时不可启动')):
                with self.assertRaisesRegex(ValueError,'ORBIT_MCP_TEST_SOURCE'):
                    reopened.reconnect('demo',lambda:None)

    def test_edit_validates_env_and_import_preview_never_connects(self):
        mgr=orbit_mcp.MCPManager(self.cfg_path,self.root)
        self.addCleanup(mgr.close_all)
        for rows in ([dict(name='',mode='value',value='x')],
                     [dict(name='A=B',mode='value',value='x')],
                     [dict(name='ORBIT_TEST',mode='value',value='x'),dict(name='orbit_test',mode='ref',value='SOURCE')]):
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                mgr.update_server('demo',{},env_rows=rows)
        self.assertEqual(mgr.servers(),self.cfg)
        secret='FAKE_MCP_IMPORT_LITERAL'
        source=json.dumps({'mcpServers':{'demo':{'env':{'PLAIN':secret}}}})
        with patch.object(orbit_mcp.subprocess,'Popen',side_effect=AssertionError('预览和导入不可启动服务')):
            preview=mgr.preview_import(source)
            self.assertNotIn(secret,json.dumps(preview))
            self.assertEqual(mgr.servers(),self.cfg)
            with self.assertRaises(ValueError):
                mgr.confirm_import(source.replace(secret,'different'),preview['revision'])
            mgr.confirm_import(source,preview['revision'])
        self.assertEqual(mgr.servers()['demo'],dict(self.cfg['demo'],env={'PLAIN':secret}))
        self.assertNotIn(secret,json.dumps(mgr.status()))

    def test_http_sse_early_return_and_interleaved_notification_offline(self):
        class StreamingSSEResp:
            def __init__(self, req_id, method):
                self.headers = {'Content-Type': 'text/event-stream', 'Mcp-Session-Id': 'sse-off'}
                notif = json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'msg': 'hi'}})
                res = {'protocolVersion': '2025-06-18'} if method == 'initialize' else {'tools': [{'name': 'live_tool'}]}
                reply = json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': res})
                self.lines = [
                    f'data: {notif}\n'.encode('utf8'),
                    b'\n',
                    f'data: {reply}\n'.encode('utf8'),
                    b'\n',
                ]
                self.idx = 0
                self.closed = False
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.closed = True
                return False
            def readline(self):
                if self.idx >= len(self.lines):
                    raise AssertionError('Should return immediately on matching id without reading further')
                line = self.lines[self.idx]
                self.idx += 1
                return line

        responses = []

        def fake_urlopen(req, timeout=20):
            body = json.loads(req.data.decode('utf8'))
            m = body.get('method')
            if m == 'notifications/initialized':
                r = StreamingSSEResp(None, m)
                r.lines = [b'']
                return r
            r = StreamingSSEResp(body['id'], m)
            responses.append(r)
            return r

        orbit_mcp.save_config(self.cfg_path, {
            'sse': {'transport': 'http', 'enabled': True, 'url': 'http://127.0.0.1:9999/mcp', 'timeout': 0.4}
        })
        mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
        with patch('orbit_mcp.urlopen', side_effect=fake_urlopen):
            tools = mgr.discover(lambda: None)
        self.assertIn('mcp.sse.live_tool', tools)
        self.assertTrue(all(r.closed for r in responses))

    def test_http_sse_early_return_and_interleaved_notification(self):
        import threading, time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        token='FAKE_MCP_LOOPBACK_AUTH'
        self.enterContext(temporary_env(ORBIT_API_MCP_LOOPBACK=token))
        authenticated=[]
        class SSEHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return
            def do_POST(self):
                authenticated.append(self.headers.get('Authorization')==f'Bearer {token}')
                if not authenticated[-1]:
                    self.send_error(401)
                    return
                n = int(self.headers['Content-Length'])
                req = json.loads(self.rfile.read(n))
                m = req.get('method')
                if m == 'notifications/initialized':
                    self.send_response(202)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Mcp-Session-Id', 'sse-1')
                self.end_headers()
                notif = json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'msg': 'hi'}})
                self.wfile.write(f'data: {notif}\n\n'.encode('utf8'))
                self.wfile.flush()
                res = {'protocolVersion': '2025-06-18'} if m == 'initialize' else {'tools': [{'name': 'live_tool'}]}
                reply = json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res})
                self.wfile.write(f'data: {reply}\n\n'.encode('utf8'))
                self.wfile.flush()
                time.sleep(1.2)

        try:
            srv = ThreadingHTTPServer(('127.0.0.1', 0), SSEHandler)
        except OSError as exc:
            self.skipTest(f'Loopback socket blocked in sandbox: {exc}')
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            orbit_mcp.save_config(self.cfg_path, {
                'sse': {'transport': 'http', 'enabled': True, 'url': f'http://127.0.0.1:{port}/mcp',
                        'keyEnv':'ORBIT_API_MCP_LOOPBACK', 'timeout': 0.4}
            })
            mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
            t0 = time.monotonic()
            try:
                tools = mgr.discover(lambda: None)
            except ConnectionError as exc:
                if '10013' in str(exc):
                    self.skipTest(f'Loopback socket connect blocked in sandbox: {exc}')
                raise
            elapsed = time.monotonic() - t0
            self.assertIn('mcp.sse.live_tool', tools)
            self.assertEqual(authenticated,[True,True,True])
            self.assertLess(elapsed, 1.0)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_mcp_trust_policy_validation_and_persistence(self):
        # Legacy config without 'trust' defaults conservatively to 'confirm'
        mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
        self.addCleanup(mgr.close_all)
        mgr.discover(lambda: None)
        status_by_alias = {row['alias']: row for row in mgr.status()}
        self.assertEqual(status_by_alias['demo']['trust'], 'confirm')
        tools_by_name = {t['name']: t for t in status_by_alias['demo']['tools']}
        self.assertTrue(tools_by_name['ping']['readOnly'])
        self.assertFalse(tools_by_name['write_note']['readOnly'])
        orig_pid = status_by_alias['demo']['pid']

        with self.assertRaises(ValueError):
            mgr.update_server('demo', {'trust': 'auto_magic'}, existing=True)
        with self.assertRaises(ValueError):
            mgr.update_server('demo', {'trust': 123}, existing=True)

        # Updating only 'trust' persists without restarting the live stdio session or clearing tools
        mgr.update_server('demo', {'trust': 'allowReadOnly'}, existing=True)
        self.assertEqual(mgr.status()[0]['trust'], 'allowReadOnly')
        self.assertEqual(mgr.status()[0]['pid'], orig_pid)
        self.assertIn('mcp.demo.ping', mgr.tools)
        mgr.close_all()

        # Reopen in a fresh manager (cross-process persistence check)
        reopened = orbit_mcp.MCPManager(self.cfg_path, self.root)
        self.addCleanup(reopened.close_all)
        self.assertEqual(reopened.status()[0]['trust'], 'allowReadOnly')

    def test_mcp_trust_and_review_decision_matrix(self):
        state = {'events': [], 'active': {'ctx': 8192, 'model': 'reviewer-model'}, 'memory': 'SECRET_MEM', 'history': [{'role': 'user', 'content': 'SECRET_HIST'}]}
        confirms = []
        reviews = []

        def fake_confirm(ev):
            confirms.append((ev['name'], ev.get('status'), ev.get('scope')))
            return not ev['args'].get('denyHuman')

        def fake_complete(messages, schema=None, limit=512):
            reviews.append(messages)
            self.assertEqual([m['role'] for m in messages], ['system', 'user'])
            txt = json.dumps(messages, ensure_ascii=False)
            self.assertNotIn('SECRET_MEM', txt)
            self.assertNotIn('SECRET_HIST', txt)
            payload = json.loads(messages[1]['content'])
            mcp_tool = (payload.get('untrustedAction') or {}).get('mcpTool') or payload.get('tool')
            if mcp_tool == 'write_note':
                return json.dumps({'verdict': 'DENY', 'reason': '禁止写入操作'})
            return json.dumps({'verdict': 'ALLOW', 'reason': '只读查询安全'})

        tools = orbit_tools.Tools(state, lambda: None, fake_complete, fake_confirm)
        tools.mcp_mgr = orbit_mcp.MCPManager(self.cfg_path, self.root)
        self.addCleanup(tools.close_mcp)
        tools.discover()

        # 1) Default (confirm) + readOnlyHint=True still requires human confirm in both 'human' and 'review'
        tools.run('mcp.demo.ping', {}, 'human')
        tools.run('mcp.demo.ping', {}, 'review')
        self.assertEqual(len(confirms), 2)
        self.assertEqual(len(reviews), 0)

        # 2) allowReadOnly: 'human' still confirms; 'review' auto-allows readOnlyHint=True, confirms write_note
        tools.mcp_mgr.update_server('demo', {'trust': 'allowReadOnly'}, existing=True)
        confirms.clear()
        tools.run('mcp.demo.ping', {}, 'human')
        self.assertEqual(len(confirms), 1)
        out = json.loads(tools.run('mcp.demo.ping', {}, 'review'))
        self.assertTrue(out['ok'])
        self.assertEqual(len(confirms), 1)
        self.assertEqual(state['events'][-1]['status'], '已完成')
        self.assertIsNone(tools.run('mcp.demo.write_note', {'denyHuman': True}, 'review'))
        self.assertEqual(len(confirms), 2)
        self.assertEqual(state['events'][-1]['status'], '人工拒绝')

        # 3) allowReadOnly still syncs callCount / lastError / isError when auto-allowed
        err_out = tools.run('mcp.demo.ping', {'toolError': True}, 'review')
        self.assertTrue(err_out.is_error)
        self.assertEqual(state['events'][-1]['status'], '失败')
        self.assertIs(state['events'][-1]['isError'], True)
        self.assertIn('isError', state['mcpServers'][0]['lastError'])

        # 4) review policy: model reviews args and writes verdict + reviewer into events
        tools.mcp_mgr.update_server('demo', {'trust': 'review'}, existing=True)
        confirms.clear()
        reviews.clear()
        tools.run('mcp.demo.ping', {}, 'review')
        self.assertEqual(len(reviews), 1)
        self.assertEqual(len(confirms), 0)
        self.assertEqual(state['events'][-1]['status'], '已完成')
        self.assertEqual(state['events'][-1]['reviewer'], 'reviewer-model')
        self.assertIn('只读查询安全', state['events'][-1]['note'])

        before_calls = state['mcpServers'][0]['callCount']
        self.assertIsNone(tools.run('mcp.demo.write_note', {}, 'review'))
        self.assertEqual(len(reviews), 2)
        self.assertEqual(len(confirms), 0)
        self.assertEqual(state['events'][-1]['status'], '模型拒绝')
        self.assertEqual(state['events'][-1]['reviewer'], 'reviewer-model')
        self.assertIn('禁止写入操作', state['events'][-1]['note'])
        self.assertEqual(state['mcpServers'][0]['callCount'], before_calls)

        # 5) allow policy: 'human' still requires confirm; 'review' auto-allows write_note; 'allow' mode always allows
        tools.mcp_mgr.update_server('demo', {'trust': 'allow'}, existing=True)
        confirms.clear()
        tools.run('mcp.demo.write_note', {}, 'human')
        self.assertEqual(len(confirms), 1)
        tools.run('mcp.demo.write_note', {}, 'review')
        self.assertEqual(len(confirms), 1)
        tools.mcp_mgr.update_server('demo', {'trust': 'confirm'}, existing=True)
        tools.run('mcp.demo.write_note', {}, 'allow')
        self.assertEqual(len(confirms), 1)


if __name__ == '__main__':
    unittest.main()
