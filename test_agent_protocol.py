import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import orbit_agent
import orbit_context
import orbit_plugins
import orbit_tools
from orbit_agent import Agent
from orbit_runtime import Runtime
from orbit_stream import collect


def make_sse(chunks):
    lines = []
    for c in chunks:
        lines.append(b'data: ' + json.dumps(c, ensure_ascii=False).encode('utf8') + b'\n')
    r = io.BytesIO(b''.join(lines))
    r.headers = {'Content-Type': 'text/event-stream'}
    return r


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(setattr, orbit_tools, 'WORK', orbit_tools.WORK)
        orbit_tools.WORK = self.root
        self.db = {}
        self.s = dict(
            history=[],
            memory='',
            workspace=str(self.root),
            active=dict(ctx=4096, external=True, model='local'),
            capability='schema',
            sessionId='proto-demo',
            policy=dict(files='confirm', shell='host', git=False, prompt='', replacePrompt=False, domains='', snapshot=''),
            plugins=[
                dict(
                    name='word_count',
                    description='count words',
                    entry=str(Path(__file__).resolve().parent / 'plugins' / 'word_count' / 'plugin.py'),
                    dir=str(Path(__file__).resolve().parent / 'plugins' / 'word_count'),
                    timeout=5.0,
                    enabled=False,
                    parameters={
                        'type': 'object',
                        'properties': {'text': {'type': 'string'}},
                        'required': ['text'],
                        'additionalProperties': False,
                    },
                )
            ],
        )
        self.lib = SimpleNamespace(p={'id': 'proto-proj', 'policy': dict(self.s['policy'])}, flush=lambda: None)
        self.agent = Agent(
            self.s,
            threading.RLock(),
            lambda: None,
            None,
            lambda k, d: deepcopy(self.db.get(k, d)),
            lambda k, v: self.db.update({k: deepcopy(v)}),
        )
        self.agent.size = orbit_context.estimate
        self.agent.tools.confirm = lambda e: True
        self.rt = Runtime(
            self.agent,
            self.lib,
            lambda k, d: deepcopy(self.db.get(k, d)),
            lambda k, v: self.db.update({k: deepcopy(v)}),
        )
        self.addCleanup(self.rt.close)
        self.t = self.rt.tasks

    def test_schema_prompt_uses_json_not_python_dict_str(self):
        captured = []

        def fake_complete(messages, schema=None, limit=768, cache_prompt=True):
            captured.append(messages[0]['content'])
            return json.dumps({'action': 'answer', 'input': 'ok', 'body': ''})

        self.agent.complete = fake_complete
        self.t.t = dict(id='t1', log=[], plan=['s1'], done=0, notes=[], rounds=1, tools=0, tokens=0, seconds=0, pending=None, errors=0)
        self.agent.step('read demo.txt')
        sys_prompt = captured[0]
        self.assertNotIn("{'terminal':", sys_prompt)
        self.assertIn('"read_file"', sys_prompt)
        self.assertIn('demo.txt', sys_prompt)

    def test_schema_read_file_table_cases(self):
        (self.root / 'demo.txt').write_text('L1\nL2\nL3\nL4\nL5\n', encoding='utf8')
        (self.root / "O'Brien.txt").write_text('irish-name-ok', encoding='utf8')
        self.t.t = dict(id='t1', log=[], plan=['s1'], done=0, notes=[], rounds=1, tools=0, tokens=0, seconds=0, pending=None, errors=0)

        # 1) Plain relative path -> normalized to {'path': 'demo.txt'}
        self.agent.complete = Mock(return_value=json.dumps({'action': 'read_file', 'input': 'demo.txt', 'body': ''}))
        name, args = self.agent.step('read')
        self.assertEqual((name, args), ('read_file', {'path': 'demo.txt'}))

        # 2) JSON window params in input -> preserved
        self.agent.complete = Mock(return_value=json.dumps({'action': 'read_file', 'input': '{"path":"demo.txt","start":2,"lines":3}', 'body': ''}))
        name, args = self.agent.step('read')
        self.assertEqual((name, args), ('read_file', {'path': 'demo.txt', 'start': 2, 'lines': 3}))

        # 3) Filename containing single quote -> preserved
        self.agent.complete = Mock(return_value=json.dumps({'action': 'read_file', 'input': "O'Brien.txt", 'body': ''}))
        name, args = self.agent.step('read')
        self.assertEqual((name, args), ('read_file', {'path': "O'Brien.txt"}))

        # 4) Invalid read_file payloads -> rejected before tool execution
        invalid_cases = [
            {'action': 'read_file', 'input': '', 'body': ''},
            {'action': 'read_file', 'input': '{}', 'body': ''},
            {'action': 'read_file', 'input': '{"start":1}', 'body': ''},
            {'action': 'read_file', 'input': '{"path":"demo.txt","extra":1}', 'body': ''},
            {'action': 'read_file', 'input': '{"path":"demo.txt","start":-1}', 'body': ''},
            {'action': 'read_file', 'input': '{"path":"demo.txt","lines":501}', 'body': ''},
            {'action': 'read_file', 'input': '{"path":"demo.txt","start":true}', 'body': ''},
            {'action': 'read_file', 'input': '{"path":"demo.txt","lines":false}', 'body': ''},
            {'action': 'read_file', 'input': "{'path': 'demo.txt'}", 'body': ''},
        ]
        for payload in invalid_cases:
            with patch.object(self.agent.tools, 'run') as run_mock:
                self.agent.complete = Mock(return_value=json.dumps(payload))
                with self.assertRaises(ValueError):
                    self.agent.step('read')
                run_mock.assert_not_called()

    def test_native_and_sse_validation_and_truncation(self):
        import time as _time
        self.s['capability'] = 'native'
        self.t.t = dict(
            id='t1', log=[], plan=['s1'], done=0, notes=[], rounds=1, tools=0,
            tokens=0, seconds=0, pending=None, errors=0,
            limits=dict(rounds=20, tools=10, seconds=60, tokens=100000),
        )
        self.t.live = True
        self.t.start = _time.monotonic()

        # Native valid object & SSE chunks
        chunks = [
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': '{"path":"demo.txt"'}}]}}]},
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': ',"start":2,"lines":3}'}}]}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
        ]
        self.agent.request = lambda path, body, timeout: make_sse(chunks)
        name, args = self.agent.step('read')
        self.assertEqual((name, args), ('read_file', {'path': 'demo.txt', 'start': 2, 'lines': 3}))

        # Native non-streaming dict/json arguments also validated via shared validator
        self.t.live = False
        non_stream = {'choices': [{'finish_reason': 'tool_calls', 'message': {'tool_calls': [{'function': {'name': 'read_file', 'arguments': {'path': "O'Brien.txt"}}}]}}]}
        resp = io.BytesIO(json.dumps(non_stream).encode('utf8'))
        resp.headers = {'Content-Type': 'application/json'}
        self.agent.request = lambda path, body, timeout: resp
        self.assertEqual(self.agent.step('read'), ('read_file', {'path': "O'Brien.txt"}))
        self.t.live = True

        # Native invalid cases -> rejected with 0 tool calls
        bad_native = [
            ('read_file', "{'path': 'demo.txt'}"),
            ('read_file', '{"start": 1}'),
            ('read_file', '{"path":"demo.txt","extra":1}'),
            ('read_file', '{"path":"demo.txt","start":-1}'),
            ('read_file', '{"path":"demo.txt","lines":501}'),
            ('read_file', '{"path":"demo.txt","start":true}'),
            ('not_registered_tool', '{}'),
            ('plugin_word_count', '{"text":"hi"}'),
            ('plugin.word_count', '{"text":"hi"}'),
        ]
        for fn_name, fn_args in bad_native:
            bad_chunks = [
                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': fn_name, 'arguments': fn_args}}]}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
            ]
            with patch.object(self.agent.tools, 'run') as run_mock, patch.object(self.agent.tools, 'confirm') as confirm_mock:
                self.agent.request = lambda path, body, timeout, c=bad_chunks: make_sse(c)
                with self.assertRaises(ValueError):
                    self.agent.step('read')
                run_mock.assert_not_called()
                confirm_mock.assert_not_called()

        # Truncated terminal stream (finish_reason=length) -> never executes or confirms
        trunc_chunks = [
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': '{"command":"Get-Loc'}}]}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'length'}]},
        ]
        with patch.object(self.agent.tools, 'run') as run_mock, patch.object(self.agent.tools, 'confirm') as confirm_mock:
            self.agent.request = lambda path, body, timeout: make_sse(trunc_chunks)
            with self.assertRaises(ValueError):
                self.agent.step('run')
            run_mock.assert_not_called()
            confirm_mock.assert_not_called()

        # Truncated schema terminal -> never executes or confirms
        self.s['capability'] = 'schema'
        self.agent.complete = Mock(return_value='{"action":"terminal","input":"Get-')
        with patch.object(self.agent.tools, 'run') as run_mock, patch.object(self.agent.tools, 'confirm') as confirm_mock:
            with self.assertRaises(ValueError):
                self.agent.step('run')
            run_mock.assert_not_called()
            confirm_mock.assert_not_called()

    def test_terminal_braces_not_json_parsed_and_dedup_key_normalized(self):
        self.t.t = dict(id='t1', log=[], plan=['s1'], done=0, notes=[], rounds=1, tools=0, tokens=0, seconds=0, pending=None, errors=0)
        self.agent.complete = Mock(return_value=json.dumps({'action': 'terminal', 'input': '& { Get-Date }', 'body': ''}))
        self.assertEqual(self.agent.step('run'), ('terminal', {'command': '& { Get-Date }'}))

        self.agent.complete = Mock(return_value=json.dumps({'action': 'terminal', 'input': '{ Get-Location }', 'body': ''}))
        self.assertEqual(self.agent.step('run'), ('terminal', {'command': '{ Get-Location }'}))

        # Normalized dedup keys match for demo.txt vs {"path":"demo.txt"}
        (self.root / 'demo.txt').write_text('orbit-9317', encoding='utf8')
        seen = []

        def fake_complete(messages, schema=None, limit=768, cache_prompt=True):
            props = (schema or {}).get('properties', {})
            if 'steps' in props:
                return json.dumps({'steps': ['read', 'answer']})
            if 'pass' in props:
                return json.dumps({'pass': True, 'feedback': 'ok'})
            seen.append(messages[-1]['content'])
            n = len(seen)
            if n == 1:
                return json.dumps({'action': 'read_file', 'input': 'demo.txt', 'body': ''})
            if n == 2:
                return json.dumps({'action': 'read_file', 'input': '{"path":"demo.txt"}', 'body': ''})
            return json.dumps({'action': 'answer', 'input': 'orbit-9317', 'body': ''})

        self.agent.complete = fake_complete
        self.t.run('read demo.txt', 'human', {'rounds': 8})
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertEqual(self.t.t['tools'], 1)
        self.assertIn('Already executed successfully', seen[2])

    def test_write_and_patch_preserve_verbatim_and_require_confirm(self):
        self.t.t = dict(id='t1', log=[], plan=['s1'], done=0, notes=[], rounds=1, tools=0, tokens=0, seconds=0, pending=None, errors=0)
        verbatim = '{"k": \'v\', "win": "C:\\\\temp\\n"}\nline2 {braces}\n'
        self.agent.complete = Mock(return_value=json.dumps({'action': 'write_file', 'input': 'code.txt', 'body': verbatim}))
        name, args = self.agent.step('write')
        self.assertEqual(name, 'write_file')
        self.assertEqual(args, {'path': 'code.txt', 'content': verbatim})

        # Confirmation is still required and denial prevents write
        self.agent.tools.confirm = Mock(return_value=False)
        res = self.agent.tools.run(name, args, 'human')
        self.assertIsNone(res)
        self.agent.tools.confirm.assert_called_once()
        self.assertFalse((self.root / 'code.txt').exists())

        # Approval writes exact content
        self.agent.tools.confirm = Mock(return_value=True)
        res = self.agent.tools.run(name, args, 'human')
        self.assertIn('已写入', res)
        self.assertEqual((self.root / 'code.txt').read_text(encoding='utf8'), verbatim)

        # apply_patch preserves braces/quotes/backslashes/newlines
        patch_text = '@@ -1,2 +1,2 @@\n {"k": \'v\', "win": "C:\\\\temp\\n"}\n-line2 {braces}\n+line2 {updated}\n'
        self.agent.complete = Mock(return_value=json.dumps({'action': 'apply_patch', 'input': 'code.txt', 'body': patch_text}))
        name, args = self.agent.step('patch')
        self.assertEqual((name, args), ('apply_patch', {'path': 'code.txt', 'patch': patch_text}))
        self.agent.tools.confirm = Mock(return_value=True)
        self.agent.tools.run(name, args, 'human')
        self.assertIn('line2 {updated}', (self.root / 'code.txt').read_text(encoding='utf8'))

    def test_single_quote_correction_then_read_then_verify(self):
        (self.root / 'demo.txt').write_text('orbit-9317', encoding='utf8')
        seen_prompts = []

        def fake_complete(messages, schema=None, limit=768, cache_prompt=True):
            props = (schema or {}).get('properties', {})
            if 'steps' in props:
                return json.dumps({'steps': ['读取 demo.txt', '答复']})
            if 'pass' in props:
                return json.dumps({'pass': True, 'feedback': 'ok'})
            seen_prompts.append(messages[-1]['content'])
            idx = len(seen_prompts)
            if idx == 1:
                return json.dumps({'action': 'read_file', 'input': "{'path': 'demo.txt'}", 'body': ''})
            if idx == 2:
                return json.dumps({'action': 'read_file', 'input': 'demo.txt', 'body': ''})
            return json.dumps({'action': 'answer', 'input': '文件内容是 orbit-9317', 'body': ''})

        self.agent.complete = fake_complete
        self.t.run('读取 demo.txt', 'human', {'rounds': 8})
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertEqual(self.t.t['tools'], 1)
        self.assertEqual(self.t.t['rounds'], 3)
        self.assertEqual(self.t.t['parseErrors'], 1)
        self.assertEqual(self.t.t['verifyErrors'], 0)
        # Correction prompt mentions read_file and valid format; 3rd prompt mentions complete_file
        self.assertIn('read_file', seen_prompts[1])
        self.assertIn('complete_file', seen_prompts[2])

    def test_repeated_format_error_pauses_resumable_without_side_effects(self):
        (self.root / 'demo.txt').write_text('orbit-9317', encoding='utf8')
        calls = {'n': 0}

        def fake_complete(messages, schema=None, limit=768, cache_prompt=True):
            props = (schema or {}).get('properties', {})
            if 'steps' in props:
                return json.dumps({'steps': ['读取 demo.txt']})
            if 'pass' in props:
                return json.dumps({'pass': True, 'feedback': 'ok'})
            calls['n'] += 1
            if calls['n'] <= 2:
                return json.dumps({'action': 'read_file', 'input': "{'path': 'demo.txt'}", 'body': ''})
            if calls['n'] == 3:
                return json.dumps({'action': 'read_file', 'input': 'demo.txt', 'body': ''})
            return json.dumps({'action': 'answer', 'input': 'orbit-9317', 'body': ''})

        self.agent.complete = fake_complete
        with patch.object(self.agent.tools, 'run', wraps=self.agent.tools.run) as run_spy:
            self.t.run('读取 demo.txt', 'human', {'rounds': 8})
            self.assertEqual(self.t.t['status'], '已暂停')
            self.assertEqual(self.t.t['tools'], 0)
            self.assertEqual(self.t.t['parseErrors'], 2)
            self.assertEqual(self.t.t['rounds'], 2)
            run_spy.assert_not_called()

        # Resume succeeds with valid format
        self.t.run('读取 demo.txt', 'human', {'rounds': 8}, resume=True)
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertEqual(self.t.t['tools'], 1)

    def test_plugin_alias_and_disabled_plugin_enforcement(self):
        # Disabled plugin must not be in functions() and must be rejected if called directly
        self.t.t = dict(id='t1', log=[], plan=['s1'], done=0, notes=[], rounds=1, tools=0, tokens=0, seconds=0, pending=None, errors=0)
        for bad_name in ('plugin_word_count', 'plugin.word_count', 'unknown_tool'):
            self.agent.complete = Mock(return_value=json.dumps({'action': bad_name, 'input': '{"text":"hi"}', 'body': ''}))
            with patch.object(self.agent.tools, 'run') as run_mock:
                with self.assertRaises(ValueError):
                    self.agent.step('count')
                run_mock.assert_not_called()

        # Enable plugin -> alias maps to plugin.word_count; raw plugin.word_count still rejected
        self.s['plugins'][0]['enabled'] = True
        self.agent.complete = Mock(return_value=json.dumps({'action': 'plugin.word_count', 'input': '{"text":"hi"}', 'body': ''}))
        with self.assertRaises(ValueError):
            self.agent.step('count')

        self.agent.complete = Mock(return_value=json.dumps({'action': 'plugin_word_count', 'input': '{"text":"hi there"}', 'body': ''}))
        name, args = self.agent.step('count')
        self.assertEqual((name, args), ('plugin.word_count', {'text': 'hi there'}))


if __name__ == '__main__':
    unittest.main()
