import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import manager
import orbit_agent
import orbit_context
import orbit_mcp
import orbit_tools
import projects
import providers
from orbit_agent import Agent, ToolArgError
from orbit_runtime import Runtime


def json_response(obj):
    r = io.BytesIO(json.dumps(obj, ensure_ascii=False).encode('utf8'))
    r.headers = {'Content-Type': 'application/json'}
    return r


class ChatReadOnlyToolsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(setattr, orbit_tools, 'WORK', orbit_tools.WORK)
        orbit_tools.WORK = self.root
        (self.root / 'alpha.py').write_text('def alpha():\n    return 1\n', encoding='utf8')
        (self.root / 'beta.py').write_text('def beta():\n    return 2\n', encoding='utf8')
        (self.root / 'notes.md').write_text('# Notes\nhello chat tools\n', encoding='utf8')

        self.db = {}
        self.read = lambda k, d: deepcopy(self.db.get(k, d))
        self.save = lambda k, v: self.db.update({k: deepcopy(v)})
        self.s = dict(
            history=[],
            memory='',
            workspace=str(self.root),
            active=dict(ctx=16384, external=True, model='local'),
            capability='native',
            sessionId='chat-ro-sess',
            projectId='chat-ro-proj',
            sampling=providers.sampling({'maxOutput': 1024, 'reasoningEffort': 'off'}),
            policy=dict(
                files='confirm', shell='host', git=False, prompt='', replacePrompt=False,
                domains='', snapshot='', reviewProfile='readonly', writeScopes='',
                protectedPaths='', commandAllow='', commandDeny='',
            ),
            summary='',
            compressed=0,
            exclude=[],
            rules='',
            system='',
            usage={},
            plugins=[
                dict(
                    name='word_count',
                    description='count words',
                    entry=str(Path(__file__).resolve().parent / 'plugins' / 'word_count' / 'plugin.py'),
                    dir=str(Path(__file__).resolve().parent / 'plugins' / 'word_count'),
                    timeout=5.0,
                    enabled=True,
                    parameters={'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text']},
                )
            ],
        )
        self.lib = SimpleNamespace(p={'id': 'chat-ro-proj', 'policy': dict(self.s['policy'])}, flush=lambda: None)
        self.agent = Agent(
            self.s,
            threading.RLock(),
            lambda: None,
            None,
            self.read,
            self.save,
        )
        self.agent.size = orbit_context.estimate
        self.agent.tools.confirm = lambda e: True
        self.rt = Runtime(self.agent, self.lib, self.read, self.save)
        self.addCleanup(self.rt.close)

    def test_c1_manager_routing_and_probe_gates(self):
        cfg = dict(external=True, engine='OpenAI Compatible', url='http://127.0.0.1:9999/v1', keyEnv='', model='demo', ctx=8192)
        sent_bodies = []

        def fake_request(path, payload, timeout=120):
            sent_bodies.append(payload)
            lines = [
                b'data: ' + json.dumps({'choices': [{'delta': {'content': 'plain reply'}}]}).encode('utf8') + b'\n',
                b'data: ' + json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 2}}).encode('utf8') + b'\n',
                b'data: [DONE]\n',
            ]
            r = io.BytesIO(b''.join(lines))
            r.headers = {'Content-Type': 'text/event-stream'}
            return r

        fake_state = deepcopy(self.s)
        fake_state.update(
            capability='unknown',
            error='',
            busy=False,
            prompt='',
            partial='',
            partialReasoning='',
            chatProgress=None,
            chatToolTokens=0,
            routes={},
            presets={},
            winners={},
            prefs={},
            task=None,
        )
        fake_agent = Agent(fake_state, threading.RLock(), lambda: None, fake_request, self.read, self.save)
        fake_agent.size = orbit_context.estimate
        fake_rt = SimpleNamespace(tasks=SimpleNamespace(run=Mock(), check=lambda: None, refresh_progress=lambda: None, t=None))

        with patch.object(manager, 'state', fake_state), \
             patch.object(manager, 'agent', fake_agent), \
             patch.object(manager, 'runtime', fake_rt), \
             patch.object(manager, 'request', fake_request), \
             patch.object(manager, 'load_for_task', Mock()), \
             patch.object(manager, 'persist', Mock()), \
             patch.object(manager, 'select_route', return_value=(None, {'config': cfg, 'sampling': {}})):

            # 1) chatTools=False -> original generate(), no tools in request body
            manager.work('send', dict(config=cfg, agent=False, chatTools=False, text='hello plain', mode='human'))
            self.assertEqual(fake_state['error'], '')
            self.assertEqual(len(sent_bodies), 1)
            self.assertNotIn('tools', sent_bodies[0])
            self.assertEqual(fake_state['history'][-1]['content'], 'plain reply')
            fake_rt.tasks.run.assert_not_called()

            # 2) chatTools=True + image -> allowed (forwards image to chat_with_tools)
            fake_state['capability'] = 'native'
            manager.work('send', dict(config=cfg, agent=False, chatTools=True, text='img', image='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', mode='human'))
            self.assertEqual(fake_state['error'], '')
            fake_state['capability'] = 'unknown'

            # 3) chatTools=True + capability='unknown' -> probes first; if unsupported -> clear error
            def probe_unsupported():
                fake_state['capability'] = 'unsupported'
                return 'unsupported'

            with patch.object(manager, 'probe', side_effect=probe_unsupported) as probe_mock:
                manager.work('send', dict(config=cfg, agent=False, chatTools=True, text='explore', mode='human'))
                probe_mock.assert_called_once()
                self.assertIn('未通过工具调用探测', fake_state['error'])
                fake_state['error'] = ''

            # 4) chatTools=True + capability='native' -> calls agent.chat_with_tools, no tasks.run
            fake_state['capability'] = 'native'
            with patch.object(fake_agent, 'chat_with_tools', return_value='explored') as cwt_mock:
                manager.work('send', dict(config=cfg, agent=False, chatTools=True, text='inspect alpha.py', mode='human'))
                self.assertEqual(fake_state['error'], '')
                cwt_mock.assert_called_once_with('inspect alpha.py', image=None)
                fake_rt.tasks.run.assert_not_called()
                self.assertIsNone(fake_state['task'])

    def test_c2_readonly_whitelist_and_write_tool_blocking(self):
        # Register mixed MCP tools: 1 annotations.readOnlyHint=True, 1 top-level readOnlyHint=True, 1 write MCP tool
        self.agent.tools.remote = {
            'mcp.docs.search': ('docs', {'name': 'search', 'description': 'search docs', 'annotations': {'readOnlyHint': True}, 'inputSchema': {'type': 'object', 'properties': {'q': {'type': 'string'}}, 'required': ['q']}}),
            'mcp.docs.get': ('docs', {'name': 'get', 'description': 'get doc', 'readOnlyHint': True, 'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string'}}}}),
            'mcp.docs.write': ('docs', {'name': 'write', 'description': 'write doc', 'annotations': {'readOnlyHint': False}, 'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string'}}}}),
        }
        self.s['policy']['git'] = True
        self.s['policy']['domains'] = 'example.org'

        ro_funcs = self.agent.functions(readonly_only=True)
        ro_names = {f['function']['name'] for f in ro_funcs}
        ro_real = {self.agent.names.get(n, n) for n in ro_names}

        self.assertEqual(
            ro_real,
            {'search_transcript', 'read_transcript', 'read_file', 'search_files', 'list_dir',
             'write_file', 'replace_text', 'git_status', 'git_diff', 'terminal', 'https_get',
             'mcp.docs.search', 'mcp.docs.get'},
        )
        for forbidden in ('apply_patch', 'undo', 'rollback', 'restore', 'stage', 'unstage', 'commit', 'new_branch', 'switch_branch', 'progress', 'mcp.docs.write', 'plugin.word_count'):
            self.assertNotIn(forbidden, ro_real)
            with self.assertRaises(ToolArgError):
                self.agent.validate_tool(forbidden, {}, from_native=True)

        # Writing code/config (.py/.json) in Chat (Tools) mode must be rejected by validate_tool & Tools.run
        for tool_name, bad_args in [
            ('write_file', {'path': 'evil.py', 'content': 'print(1)'}),
            ('replace_text', {'path': 'alpha.py', 'old': '1', 'new': '2'}),
        ]:
            with self.assertRaises(ToolArgError):
                self.agent.validate_tool(tool_name, bad_args, from_native=True)
        # Writing .md/.txt doc or task card passes validate_tool
        self.agent.validate_tool('write_file', {'path': 'TASK-demo.md', 'content': '# Task'}, from_native=True)

        # Forcefully calling code write tools or non-readonly MCP or plugin via Tools.run(readonly_enforced=True) must raise PermissionError
        for tool_name, args in [
            ('write_file', {'path': 'evil.py', 'content': 'pwn'}),
            ('replace_text', {'path': 'alpha.py', 'old': '1', 'new': '2'}),
            ('apply_patch', {'path': 'alpha.py', 'patch': '@@ -1 +1 @@\n-x\n+y\n'}),
            ('progress', {'evidence': 'fake'}),
            ('commit', {'message': 'fake'}),
            ('mcp.docs.write', {'id': '1'}),
            ('plugin.word_count', {'text': 'abc'}),
        ]:
            with self.assertRaises(PermissionError):
                self.agent.tools.run(tool_name, args, 'allow', readonly_enforced=True)
        self.assertFalse((self.root / 'evil.py').exists())

        # Writing .md task card via Tools.run(readonly_enforced=True) succeeds when approved
        self.agent.tools.confirm = lambda ev: True
        out_md = self.agent.tools.run('write_file', {'path': 'TASK-demo.md', 'content': '# Demo'}, 'human', readonly_enforced=True)
        self.assertTrue((self.root / 'TASK-demo.md').exists())
        self.assertIn('TASK-demo.md', out_md)

        # Policy gating: files=off, git=False, shell=off hides respective tools
        self.s['policy'].update(files='off', git=False, shell='off', domains='')
        ro_min = {self.agent.names.get(f['function']['name'], f['function']['name']) for f in self.agent.functions(readonly_only=True)}
        self.assertEqual(ro_min, {'search_transcript','read_transcript','mcp.docs.search', 'mcp.docs.get'})

        # Scheme B: trust='allow' exposes MCP tools even without readOnlyHint=True; allowReadOnly/review/confirm still require readOnlyHint=True
        self.agent.tools.remote['mcp.search.web'] = ('search', {'name': 'web', 'description': 'web search', 'inputSchema': {'type': 'object', 'properties': {'q': {'type': 'string'}}}})
        self.agent.tools.mcp_mgr.tools = dict(self.agent.tools.remote)
        with patch.object(self.agent.tools.mcp_mgr, 'servers', return_value={'docs': {'trust': 'allowReadOnly'}, 'search': {'trust': 'allow'}}):
            ro_with_allow = {self.agent.names.get(f['function']['name'], f['function']['name']) for f in self.agent.functions(readonly_only=True)}
            self.assertEqual(ro_with_allow, {'search_transcript','read_transcript','mcp.docs.search', 'mcp.docs.get', 'mcp.search.web'})
            self.assertNotIn('mcp.docs.write', ro_with_allow)
            with patch.object(self.agent.tools.mcp_mgr, 'call', return_value='search results') as mcp_call:
                out = self.agent.tools.run('mcp.search.web', {'q': 'test'}, 'human', readonly_enforced=True)
                self.assertEqual(out, 'search results')
                mcp_call.assert_called_once()
            with self.assertRaises(PermissionError):
                self.agent.tools.run('mcp.docs.write', {'id': '1'}, 'allow', readonly_enforced=True)
        self.agent.tools.remote.pop('mcp.search.web', None)
        self.agent.tools.mcp_mgr.tools = dict(self.agent.tools.remote)

        # Calling functions() with default readonly_only=False restores full Agent toolset
        full_real = {self.agent.names.get(f['function']['name'], f['function']['name']) for f in self.agent.functions()}
        self.assertIn('write_file', full_real)
        self.assertIn('progress', full_real)
        self.assertIn('mcp.docs.write', full_real)

    def test_c3_terminal_readonly_lock_and_mcp_trust_under_scoped_dev(self):
        # Even when project has scoped_dev + writeScopes='*' and caller passes mode='allow'
        self.s['policy'].update(reviewProfile='scoped_dev', writeScopes='*', shell='host', files='review')
        self.rt.files.policy.update(self.s['policy'])

        # Mutating terminal commands are blocked at Stage 1 readonly precheck even with mode='allow'
        with patch.object(self.rt, 'execute') as exec_mock:
            for bad_cmd in ('Copy-Item alpha.py evil.py', 'Out-File evil.txt', 'git push origin main'):
                res = self.agent.tools.run('terminal', {'command': bad_cmd}, 'allow', readonly_enforced=True)
                self.assertIsNone(res)
                self.assertEqual(self.s['events'][-1]['status'], '规则拦截')
            exec_mock.assert_not_called()

        # Safe read-only queries are fast-allowed by readonly precheck even when mode='allow'
        with patch.object(self.rt, 'execute', return_value='退出码 0\nalpha.py\nbeta.py') as exec_mock:
            out = self.agent.tools.run('terminal', {'command': 'Get-ChildItem'}, 'allow', readonly_enforced=True)
            self.assertIn('alpha.py', out)
            self.assertEqual(self.s['events'][-1]['reviewSource'], 'rule')
            self.assertEqual(self.s['events'][-1]['reviewCode'], 'ALLOW_READONLY')
            exec_mock.assert_called_once()

        # In chat_with_tools, a rejected mutating terminal command feeds back as a tool error and recovers cleanly
        turn_calls = []

        def fake_req(path, body, timeout):
            turn_calls.append(body)
            tool_msgs = [m for m in body.get('messages', []) if m.get('role') == 'tool']
            if not tool_msgs:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': 't1', 'type': 'function', 'function': {'name': 'terminal', 'arguments': json.dumps({'command': 'Copy-Item alpha.py copy.py'})}}],
                }}]})
            if len(tool_msgs) == 1:
                self.assertIn('被拒绝', tool_msgs[0]['content'])
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': 't2', 'type': 'function', 'function': {'name': 'terminal', 'arguments': json.dumps({'command': 'Get-Content alpha.py'})}}],
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                'content': '已通过只读查询确认 alpha.py 返回 1。',
            }}]})

        self.agent.request = fake_req
        with patch.object(self.rt, 'execute', return_value='退出码 0\ndef alpha():\n    return 1') as exec_mock:
            ans = self.agent.chat_with_tools('查看 alpha.py', max_rounds=8, mode='allow')
        self.assertIn('alpha.py', ans)
        self.assertEqual(exec_mock.call_count, 1)
        ct = self.s['history'][-1]['chatTrace']
        self.assertEqual(ct['rounds'], 2)
        self.assertTrue(ct['turns'][0]['results'][0]['rejected'])
        self.assertEqual(ct['turns'][0]['results'][0]['reviewSource'], 'rule')
        self.assertFalse(ct['turns'][1]['results'][0]['isError'])
        self.assertEqual(ct['turns'][1]['results'][0]['reviewCode'], 'ALLOW_READONLY')

        # MCP under chatTools follows server trust policy (allowReadOnly skips confirm even if topbar mode='human')
        self.agent.tools.remote = {
            'mcp.docs.search': ('docs', {'name': 'search', 'description': 'search', 'annotations': {'readOnlyHint': True}, 'inputSchema': {'type': 'object', 'properties': {'q': {'type': 'string'}}}}),
        }
        confirm_mock = Mock(return_value=True)
        self.agent.tools.confirm = confirm_mock
        with patch.object(self.agent.tools.mcp_mgr, 'servers', return_value={'docs': {'trust': 'allowReadOnly'}}), \
             patch.object(self.agent.tools.mcp_mgr, 'call', return_value='doc hit 1') as mcp_call:
            out = self.agent.tools.run('mcp.docs.search', {'q': 'orbit'}, 'human', readonly_enforced=True)
            self.assertEqual(out, 'doc hit 1')
            confirm_mock.assert_not_called()
            mcp_call.assert_called_once()

    def test_c4_multiturn_batch_mcp_schema_context_isolation_and_cancel(self):
        self.agent.tools.remote = {
            'mcp.docs.search': ('docs', {'name': 'search', 'description': 'search docs', 'annotations': {'readOnlyHint': True}, 'inputSchema': {'type': 'object', 'properties': {'q': {'type': 'string'}}}}),
        }
        seen_schemas = []
        step = [0]

        def fake_req(path, body, timeout):
            if body.get('response_format'):
                seen_schemas.append(body['response_format'])
            step[0] += 1
            if step[0] == 1:
                # Concurrent read-only file batch (read_file + list_dir + search_files)
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'reasoning_content': 'Read alpha, beta, and list root concurrently.',
                    'tool_calls': [
                        {'id': 'b1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path":"alpha.py"}'}},
                        {'id': 'b2', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path":"beta.py"}'}},
                        {'id': 'b3', 'type': 'function', 'function': {'name': 'list_dir', 'arguments': '{"path":""}'}},
                        {'id': 'b4', 'type': 'function', 'function': {'name': 'search_files', 'arguments': '{"query":"hello"}'}},
                    ],
                }}]})
            if step[0] == 2:
                # Mixed batch (read_file + mcp) must be rejected cleanly and fed back
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [
                        {'id': 'm1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path":"notes.md"}'}},
                        {'id': 'm2', 'type': 'function', 'function': {'name': 'mcp_0', 'arguments': '{"q":"test"}'}},
                    ],
                }}]})
            if step[0] == 3:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': 'c3', 'type': 'function', 'function': {'name': 'mcp_0', 'arguments': '{"q":"test"}'}}],
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                'content': '已整理好方案与任务卡。',
                'reasoning_content': 'Ready to reply.',
            }}]})

        self.agent.request = fake_req
        with patch.object(self.agent.tools.mcp_mgr, 'servers', return_value={'docs': {'trust': 'allowReadOnly'}}), \
             patch.object(self.agent.tools.mcp_mgr, 'call', return_value=orbit_mcp.MCPResult('mcp doc content', False)):
            ans = self.agent.chat_with_tools('帮我读下代码并写任务卡', max_rounds=8)

        self.assertEqual(ans, '已整理好方案与任务卡。')
        # No PLAN_SCHEMA or VERIFY_SCHEMA was ever requested
        self.assertEqual(seen_schemas, [])
        self.assertEqual(len(self.s['history']), 2)
        asst = self.s['history'][1]
        self.assertIn('chatTrace', asst)
        ct = asst['chatTrace']
        self.assertEqual(ct['tools'], 5)  # 4 in batch + 1 mcp
        self.assertIsNone(self.s.get('chatProgress'))

        # Next turn Context.context() must exclude chatTrace and verbose tool outputs
        ctx_msgs = self.agent.context('下一轮继续讨论')
        for m in ctx_msgs:
            self.assertNotIn('chatTrace', m)
            self.assertNotIn('reasoning', m)
            self.assertTrue(set(m.keys()).issubset({'role', 'content'}))
            self.assertNotIn('mcp doc content', m['content'])

        # projects.validate_messages preserves chatTrace
        validated = projects.validate_messages(self.s['history'])
        self.assertEqual(validated[1]['chatTrace']['tools'], 5)

        # Mid-run cancellation must not dirty-commit history
        before_len = len(self.s['history'])
        calls = [0]

        def cancel_req(path, body, timeout):
            calls[0] += 1
            if calls[0] == 1:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path":"alpha.py"}'}}],
                }}]})
            raise InterruptedError('操作已停止')

        self.agent.request = cancel_req
        with self.assertRaises(InterruptedError):
            self.agent.chat_with_tools('中途取消测试', max_rounds=8)
        self.assertEqual(len(self.s['history']), before_len)
        self.assertIsNone(self.s.get('chatProgress'))

        # Schema mode fallback works cleanly without PLAN_SCHEMA / VERIFY_SCHEMA
        self.s['capability'] = 'schema'
        sch_calls = [0]

        def schema_req(path, body, timeout):
            sch_calls[0] += 1
            if sch_calls[0] == 1:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                    'content': json.dumps({'action': 'read_file', 'input': 'alpha.py', 'body': ''}),
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                'content': json.dumps({'action': 'answer', 'input': 'schema模式已读取 alpha.py', 'body': ''}),
            }}]})

        self.agent.request = schema_req
        sch_ans = self.agent.chat_with_tools('schema探查', max_rounds=8)
        self.assertEqual(sch_ans, 'schema模式已读取 alpha.py')
        self.assertEqual(self.s['history'][-1]['chatTrace']['tools'], 1)

    def test_transcript_survives_clip_restart_compression_and_exclusion(self):
        self.s.update(capability='schema')
        source='before\ndef resolve_id(x):\n'+'# filler text\n'*233+'# middle_marker\n'+'# filler text\n'*250
        with patch.object(manager,'DATA',self.root):
            self.agent.transcript.save=manager.save
            self.agent.transcript.read=manager.read
            self.agent.save=manager.save
            self._archive_and_restart(source)

    def _archive_and_restart(self,source):
        (self.root/'module.py').write_text(source,encoding='utf8')
        responses=iter([dict(action='read_file',input='module.py',body='{"start":2,"lines":400}'),
                        dict(action='answer',input='done',body='')])
        def request(path,body,timeout):
            return json_response({'choices':[{'finish_reason':'stop','message':{'content':json.dumps(next(responses))}}]})
        self.agent.request=request
        self.agent.chat_with_tools('inspect module')
        trace=self.s['history'][-1]['chatTrace']
        self.assertEqual(len(trace['transcriptIds']),1)
        idx=trace['fileIndex'][0]
        self.assertEqual((idx['start'],idx['end'],idx['symbols']),(2,401,['resolve_id']))
        self.assertNotIn('filler',self.s['history'][-1]['content'])
        msg=self.agent.context('what did it do?')[-2]['content']
        self.assertIn('module.py:2-401',msg)
        self.assertIn('resolve_id',msg)
        self.assertIn(idx['entry_id'],msg)
        self.assertNotIn('filler',msg)
        (self.root/'module.py').unlink()
        restored=dict(self.s,history=[])
        agent=Agent(restored,threading.RLock(),lambda:None,None,manager.read,manager.save)
        agent.size=orbit_context.estimate
        agent.functions(readonly_only=True)
        agent.complete=lambda *a,**kw:'compressed'
        agent.compress()
        def recall(name,**kwargs):
            return agent.tools.run(name,kwargs,'human',readonly_enforced=True)
        hit=json.loads(recall('search_transcript',query='MODULE.PY'))[0]
        self.assertEqual(hit['entry_id'],idx['entry_id'])
        self.assertLess(len(hit['snippet']),200)
        self.assertEqual(recall('read_transcript',entry_id=idx['entry_id'],start=235,lines=2).split('\n',1)[1],
                         '# middle_marker\n# filler text\n')
        self.assertNotIn('middle_marker',trace['turns'][0]['results'][0]['content'])
        self.assertEqual(json.loads(recall('search_transcript',query='middle_marker'))[0]['start'],235)
        self.assertIn('resolve_id',recall('read_transcript',round_id=hit['round_id'],lines=1))
        user=json.loads(recall('search_transcript',query='inspect module'))[0]
        self.assertIn('inspect module',recall('read_transcript',entry_id=user['entry_id']))
        restored['sessionId']='other'
        with self.assertRaises(ValueError):
            recall('read_transcript',entry_id=hit['entry_id'])
        restored['sessionId']=self.s['sessionId']
        restored['exclude']=[0]
        self.assertEqual(recall('search_transcript',query='module.py'),'[]')
        with self.assertRaises(ValueError):
            recall('read_transcript',entry_id=hit['entry_id'])

    def test_transcript_protocol_and_line_limits(self):
        for readonly in (True,False):
            self.agent.functions(readonly_only=readonly)
            for name,args in [('search_transcript',dict(query='foo',scope='other')),
                              ('read_transcript',{}),('read_transcript',dict(entry_id='a',lines=251)),
                              ('read_transcript',dict(entry_id='a',start=False))]:
                with self.assertRaises(ToolArgError):
                    self.agent.validate_tool(name,args)
            action=json.dumps(dict(action='read_transcript',input='h1.user',body='{"start":2,"lines":1}'))
            self.assertEqual(self.agent.parse_schema_action(action),('read_transcript',dict(entry_id='h1.user',start=2,lines=1)))

    def test_adaptive_summary_and_structured_recovery(self):
        self.s['active']['ctx']=32768
        self.s['history']=[dict(role='user',content='see src/foo.py\ndef my_func(): pass'),
                           dict(role='assistant',content='verified '+('x'*5000)+'\nTODO keep compatibility')]
        payloads=[]
        def request(path,body,timeout):
            payloads.append(body)
            return json_response({'choices':[{'finish_reason':'stop','message':{'content':'{}'}}]})
        self.agent.request=request
        self.agent.compress()
        self.assertEqual(payloads[0]['max_tokens'],2048)
        self.assertFalse(payloads[0]['cache_prompt'])
        self.assertNotIn('90 words',payloads[0]['messages'][0]['content'])
        for part in ['src/foo.py','my_func','verified','TODO keep compatibility','未决约束']:
            self.assertIn(part,self.s['summary'])
        self.assertLessEqual(self.agent.size(self.s['summary']),2048)

    def test_schema_cache_and_prefix_for_twenty_four_reads(self):
        self.s.update(capability='schema',system='initial system')
        self.s['active']['ctx']=196608
        (self.root/'large.py').write_text(('x'*99+'\n')*160,encoding='utf8')
        seen=[]

        def request(path,body,timeout):
            self.assertTrue(body['cache_prompt'])
            seen.append(deepcopy(body['messages']))
            self.s['system']='updated system'
            action='read_file' if len(seen)<=24 else 'answer'
            text=json.dumps(dict(action=action,input='large.py' if action=='read_file' else 'done',body=''))
            return json_response({'choices':[{'finish_reason':'stop','message':{'content':text}}]})

        self.agent.request=request
        with patch('orbit_context.orbit_memory.select_memories',return_value=('initial memory',[])) as mem, \
             patch('orbit_context.orbit_skills.select_skills',return_value=('initial skill',[])) as skills:
            self.assertEqual(self.agent.chat_with_tools('inspect'), 'done')
            self.assertEqual((mem.call_count,skills.call_count),(1,1))
            self.assertEqual(len(seen),25)
            self.assertIn('initial memory',seen[0][0]['content'])
            self.assertIn('initial skill',seen[0][0]['content'])
            self.assertGreater(len(seen[1][-1]['content']),15000)
            for prev,current in zip(seen,seen[1:]):
                self.assertEqual(current[:len(prev)],prev)
            self.agent.chat_with_tools('next')
            self.assertIn('updated system',seen[-1][0]['content'])
            self.assertEqual((mem.call_count,skills.call_count),(2,2))

    def test_batch_compaction_watermark_and_target(self):
        rows=[dict(content='x'*110,summary='s'*10) for _ in range(4)]
        def compact(used):
            return orbit_context.compact_observations(((r,r['summary']) for r in rows),used,1000,len)
        self.assertFalse(compact(779))
        self.assertTrue(compact(780))
        self.assertEqual([len(r['content']) for r in rows],[10,10,110,110])

    def test_c5_max_rounds_triggers_no_tool_wrap_up(self):
        requests_seen = []

        def fake_req(path, body, timeout):
            requests_seen.append(body)
            n = len(requests_seen)
            if n <= 8:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': f'r{n}', 'type': 'function', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': 'alpha.py' if n % 2 else 'beta.py'})}}],
                }}]})
            # 9th call: wrap-up call must NOT include tools
            self.assertNotIn('tools', body)
            self.assertTrue(body['cache_prompt'])
            self.assertEqual(body['messages'][0],requests_seen[0]['messages'][0])
            self.assertIn('已达到只读探查轮次上限', json.dumps(body['messages'], ensure_ascii=False))
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                'content': '已达到 8 轮上限，基于观测结果的总结如下：alpha=1，beta=2。',
            }}]})

        self.agent.request = fake_req
        ans = self.agent.chat_with_tools('反复读文件直到上限', max_rounds=8)
        self.assertEqual(len(requests_seen), 9)
        self.assertIn('alpha=1', ans)
        self.assertEqual(len(self.s['history']), 2)
        self.assertEqual(self.s['history'][-1]['chatTrace']['rounds'], 8)
        self.assertEqual(self.s['history'][-1]['chatTrace']['tools'], 8)

    def test_c6_ctx_scaled_truncation_and_full_raw_terminal_event(self):
        # 1) Large ctx (60k) allows up to 15000 chars per tool observation in-loop & >1200 chars in wrap-up,
        #    while state['events'] retains full raw MCP output (up to 65536 chars).
        self.s['active']['ctx'] = 60000
        self.agent.tools.remote = {
            'mcp.smartsearch.get_search_status': ('smartsearch', {
                'name': 'get_search_status',
                'description': 'status',
                'inputSchema': {'type': 'object', 'properties': {}},
            }),
        }
        self.agent.tools.mcp_mgr.tools = dict(self.agent.tools.remote)
        mid_marker = 'RANKING_LOCAL_LLM_OK_MARKER'
        big_payload = {'content': [{'type': 'text', 'text': ('A' * 4500) + mid_marker + ('B' * 4500) + ('C' * 6000)}]}
        mcp_res = orbit_mcp.MCPResult.from_payload(big_payload, ())
        # Default str(MCPResult) keeps 8192 compat while raw_text preserves > 8192 chars (total ~15000+ chars)
        self.assertEqual(len(mcp_res), 8192)
        self.assertGreater(len(mcp_res.raw_text), 14000)
        self.assertIn(mid_marker, mcp_res.raw_text)

        seen_bodies = []

        def fake_req(path, body, timeout):
            seen_bodies.append(body)
            n = len(seen_bodies)
            if n <= 2:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': f's{n}', 'type': 'function', 'function': {'name': 'mcp_0', 'arguments': '{}'}}],
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                'content': '已看到完整诊断和 ranking 字段。',
            }}]})

        self.agent.request = fake_req
        with patch.object(self.agent.tools.mcp_mgr, 'servers', return_value={'smartsearch': {'trust': 'allow'}}), \
             patch.object(self.agent.tools.mcp_mgr, 'call', return_value=mcp_res):
            ans = self.agent.chat_with_tools('查看完整诊断', max_rounds=2)

        self.assertIn('完整诊断', ans)
        # Round 2 model input saw mid_marker (because 60k ctx obs_cap is 15000!)
        round2_tool_msg = [m for m in seen_bodies[1]['messages'] if m.get('role') == 'tool'][0]['content']
        self.assertIn(mid_marker, round2_tool_msg)
        # Wrap-up at max_rounds=2 on 60k ctx preserves mid_marker instead of hard-clipping to 1200 chars!
        wrap_user_msg = seen_bodies[2]['messages'][-1]['content']
        self.assertIn(mid_marker, wrap_user_msg)
        # Terminal #events keeps the full raw 15000+ char MCPResult output (unclipped at 12000!)
        self.assertGreater(len(self.s['events'][-1]['output']), 14000)
        self.assertIn('CCCCCC', self.s['events'][-1]['output'])

    def test_c7_host_escalation_forces_human_confirm_and_keeps_offline_policy(self):
        self.s['policy']['shell'] = 'offline'
        seen_events = []
        executed = []

        class FakeRt:
            class Tasks:
                live = False
            tasks = Tasks()
            files = type('F', (), {'root': self.root})()
            def start_dir(self, key, fresh):
                return str(self.files.root)
            def audit(self):
                pass
            def execute(self, cmd, event):
                executed.append((cmd, dict(event)))
                return '退出码 0\nhost ok'

        orig_rt = getattr(self.agent.tools, 'runtime', None)
        self.agent.tools.runtime = FakeRt()
        try:
            self.agent.tools.confirm = lambda ev: (seen_events.append(dict(ev)), False)[1]
            res_denied = self.agent.tools.run(
                'terminal',
                {'command': 'python -V', 'host': True, 'reason': '检查本机 Python'},
                mode='review',
            )
            self.assertIsNone(res_denied)
            self.assertEqual(len(seen_events), 1)
            self.assertTrue(seen_events[0].get('hostEscalation'))
            self.assertEqual(seen_events[0].get('mode'), '主机提权')
            self.assertEqual(self.s['events'][-1]['status'], '人工拒绝')
            self.assertEqual(executed, [])
            self.assertEqual(self.s['policy']['shell'], 'offline')

            seen_events.clear()
            self.agent.tools.confirm = lambda ev: (seen_events.append(dict(ev)), True)[1]
            res_ok = self.agent.tools.run(
                'terminal',
                {'command': 'python -V', 'host': True, 'reason': '检查本机 Python'},
                mode='allow',
            )
            self.assertIn('host ok', res_ok)
            self.assertEqual(len(seen_events), 1)
            self.assertEqual(len(executed), 1)
            self.assertTrue(executed[0][1].get('hostEscalation'))
            self.assertEqual(self.s['policy']['shell'], 'offline')
        finally:
            self.agent.tools.runtime = orig_rt

        self.agent.functions(readonly_only=True)
        with self.assertRaises(orbit_agent.ToolArgError):
            self.agent.validate_tool('terminal', {'command': 'python -V', 'host': True, 'reason': ''})

    def test_c8_generate_request_readonly_tools_meta_tool(self):
        import io
        import manager

        def sse_bytes(events):
            raw = ''.join(f'data: {json.dumps(ev, ensure_ascii=False)}\n\n' for ev in events) + 'data: [DONE]\n\n'
            return io.BytesIO(raw.encode('utf8'))

        orig_state = manager.state
        orig_agent = manager.agent
        orig_request = manager.request
        try:
            manager.state = dict(orig_state, active={'model': 'local', 'ctx': 8192}, capability='native',
                                 sampling={'temperature': 0.2, 'topP': 1, 'topK': 40, 'minP': 0.05,
                                           'repeatPenalty': 1.0, 'presencePenalty': 0.0, 'maxOutput': 512},
                                 workspace=str(self.root), usage={})
            manager.agent = self.agent
            called_chat_tools = []
            self.agent.chat_with_tools = lambda p, mode='human', **kw: called_chat_tools.append((p, mode)) or 'ok'

            bodies = []
            def fake_req(path, body, timeout=120):
                bodies.append(body)
                if len(bodies) == 1:
                    return sse_bytes([{'choices': [{'delta': {'tool_calls': [{
                        'index': 0, 'id': 'req_1',
                        'function': {'name': 'request_readonly_tools', 'arguments': '{"reason":"读取 README"}'}
                    }]}}]}])
                return sse_bytes([{'choices': [{'delta': {'content': '不查文件直接回答。'}}]}])

            manager.request = fake_req
            # 1) Approved -> hands off to chat_with_tools
            self.agent.confirm = lambda ev: ev.get('name') == 'request_readonly_tools'
            manager.generate([{'role': 'user', 'content': '帮我看下项目'}], prompt='帮我看下项目', mode='human')
            self.assertEqual(called_chat_tools, [('帮我看下项目', 'human')])
            self.assertEqual(bodies[0]['tools'][0]['function']['name'], 'request_readonly_tools')

            # 2) Denied -> falls back to plain generate without tools
            bodies.clear()
            called_chat_tools.clear()
            self.agent.confirm = lambda ev: False
            self.agent._last_decision = {'reason': '不需要查文件'}
            manager.generate([{'role': 'user', 'content': '帮我看下项目'}], prompt='帮我看下项目', mode='human')
            self.assertEqual(called_chat_tools, [])
            self.assertNotIn('tools', bodies[1])
            self.assertEqual(self.s['history'][-1]['content'], '不查文件直接回答。')
        finally:
            manager.state = orig_state
            manager.agent = orig_agent
            manager.request = orig_request

    def test_c9_probe_persists_detected_and_auto_discover_mcp(self):
        import manager
        import providers

        orig_state = manager.state
        orig_agent = manager.agent
        orig_detected = manager.detected
        orig_save = manager.save
        orig_cap = providers.capability
        saved = {}
        try:
            manager.detected = {}
            manager.state = dict(orig_state, active={'model': 'm1', 'engine': 'llama', 'ctx': 4096}, capability='unknown')
            manager.save = lambda name, val: saved.update({name: dict(val)})
            providers.capability = lambda req, chk: 'native'
            res = manager.probe()
            self.assertEqual(res, 'native')
            self.assertEqual(manager.state['capability'], 'native')
            self.assertIn('detected.json', saved)
            self.assertTrue(any(v == 'native' for v in saved['detected.json'].values()))

            discovered = []
            manager.agent = type('A', (), {'tools': type('T', (), {
                'mcp_mgr': type('M', (), {'servers': lambda self: {'s1': {'enabled': True}}})(),
                'discover': lambda self: discovered.append(True),
            })()})()
            manager.auto_discover_mcp_async()
            import time as _t
            for _ in range(40):
                if discovered:
                    break
                _t.sleep(0.02)
            self.assertEqual(discovered, [True])
        finally:
            manager.state = orig_state
            manager.agent = orig_agent
            manager.detected = orig_detected
            manager.save = orig_save
            providers.capability = orig_cap

    def test_c10_chat_with_tools_supports_image_attachment(self):
        seen_bodies = []
        big_b64 = 'data:image/png;base64,' + ('A' * 20000)

        def fake_req(path, body, timeout):
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'list_dir', 'arguments': '{"path":"."}'}}],
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '已结合图片和目录内容作答。'}}]})

        self.agent.request = fake_req
        ans = self.agent.chat_with_tools('请描述并对照目录', image=big_b64)
        self.assertIn('已结合图片', ans)
        user_msgs = [m for m in seen_bodies[0]['messages'] if m.get('role') == 'user']
        self.assertIsInstance(user_msgs[-1]['content'], list)
        self.assertEqual(user_msgs[-1]['content'][1]['image_url']['url'], big_b64)
        self.assertEqual(self.s['history'][-2]['content'], '[图片] 请描述并对照目录')
        self.assertIn('chatTrace', self.s['history'][-1])

    def test_c11_host_shell_adds_outside_workspace_hint(self):
        self.s['policy']['shell'] = 'host'
        seen = []

        def fake_req(path, body, timeout):
            seen.append(body)
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': 'ok'}}]})

        self.agent.request = fake_req
        self.agent.chat_with_tools('hi')
        sys_msg = seen[0]['messages'][0]['content']
        self.assertIn('shell=host', sys_msg)
        self.assertIn('outside the workspace', sys_msg)

    def test_c12_native_uses_user_sampling_and_context_keeps_tool_summary(self):
        self.s['sampling'] = providers.sampling({'temperature': 0.65, 'topP': 0.9, 'topK': 30, 'minP': 0.08, 'repeatPenalty': 1.1, 'presencePenalty': 0.3})
        seen = []

        def fake_req(path, body, timeout):
            seen.append(body)
            if len(seen) == 1:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'tool_calls': [{'id': 't1', 'type': 'function', 'function': {'name': 'list_dir', 'arguments': '{"path":"."}'}}],
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '目录已查看。'}}]})

        self.agent.request = fake_req
        self.agent.chat_with_tools('看下目录')
        self.assertEqual(seen[0]['temperature'], 0.65)
        self.assertEqual(seen[0]['top_p'], 0.9)
        self.assertEqual(seen[0]['top_k'], 30)
        self.assertEqual(seen[0]['min_p'], 0.08)
        self.assertEqual(seen[0]['repeat_penalty'], 1.1)
        self.assertEqual(seen[0]['presence_penalty'], 0.3)

        ctx_msgs = self.agent.context('继续')
        asst_hist = [m for m in ctx_msgs if m['role'] == 'assistant'][-1]
        self.assertIn('[本轮实际调用工具: list_dir(.)->ok]', asst_hist['content'])

    def test_c13_background_schema_uses_aux_temperature_default_0_6(self):
        self.assertEqual(providers.sampling({})['auxTemperature'], 0.6)
        self.s['sampling'] = providers.sampling({'temperature': 0.8, 'auxTemperature': 0.4})
        seen = []

        def fake_req(path, body, timeout):
            seen.append(body)
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"ok"}'}}]})

        self.agent.request = fake_req
        self.agent.complete(
            [{'role': 'user', 'content': 'sum'}],
            schema={'type': 'object', 'properties': {'summary': {'type': 'string'}}, 'required': ['summary'], 'additionalProperties': False},
            decision=False,
        )
        self.assertEqual(seen[0]['temperature'], 0.4)


if __name__ == '__main__':
    unittest.main()
