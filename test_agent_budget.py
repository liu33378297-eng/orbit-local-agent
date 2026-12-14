import io
import json
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import manager as m
import orbit_context
import orbit_tools
import providers
from orbit_agent import Agent, BudgetError, ToolArgError
from orbit_runtime import Runtime
from orbit_stream import EmptyOutputError, StreamInterruptedError, TruncatedOutputError
from orbit_tasks import Pause


def sse_response(events):
    data = b''.join(b'data: ' + json.dumps(e, ensure_ascii=False).encode('utf8') + b'\n' for e in events)
    r = io.BytesIO(data)
    r.headers = {'Content-Type': 'text/event-stream'}
    return r


def json_response(obj):
    r = io.BytesIO(json.dumps(obj, ensure_ascii=False).encode('utf8'))
    r.headers = {'Content-Type': 'application/json'}
    return r


class BudgetTests(unittest.TestCase):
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
            active=dict(ctx=8192, engine='ROCm 2.86.1', model='local'),
            capability='native',
            sessionId='budget-demo',
            sampling=providers.sampling({'maxOutput': 2048}),
            policy=dict(files='confirm', shell='host', git=False, prompt='', replacePrompt=False, domains='', snapshot=''),
        )
        self.lib = SimpleNamespace(p={'id': 'budget-proj', 'policy': dict(self.s['policy'])}, flush=lambda: None)
        self.agent = Agent(
            self.s,
            threading.RLock(),
            lambda: None,
            None,
            lambda k, d: deepcopy(self.db.get(k, d)),
            lambda k, v: self.db.update({k: deepcopy(v)}),
        )
        self.agent.size = orbit_context.estimate
        self.rt = Runtime(
            self.agent,
            self.lib,
            lambda k, d: deepcopy(self.db.get(k, d)),
            lambda k, v: self.db.update({k: deepcopy(v)}),
        )
        self.addCleanup(self.rt.close)
        self.t = self.rt.tasks
        self.t.t = dict(
            id='tb1', sessionId='budget-demo', root=str(self.root), prompt='goal', mode='human',
            plan=['step1'], done=0, notes=[], log=[], rounds=1, tools=0, tokens=0, seconds=0,
            pending=None, errors=0, parseErrors=0, verifyErrors=0, lastFormatError=None,
            estimated=False, validation='', status='执行中',
            limits=dict(rounds=16, tools=12, seconds=600, tokens=48000),
        )

    def test_shared_budget_exact_fit_and_single_compression(self):
        self.s['sampling']['maxOutput']=256
        self.s['history']=[dict(role=r,content=('中"\\\n'*80)+str(n))
                           for n in range(4) for r in ('user','assistant')]
        funcs=self.agent.functions()
        msgs=[dict(role='system',content='工具说明\ninst'),*deepcopy(self.s['history']),dict(role='user',content='next')]
        expected=orbit_context.estimate(json.dumps([msgs,funcs],ensure_ascii=False))+48
        self.s['active']['ctx']=expected+256
        self.agent.complete=Mock(return_value='history summary')
        with patch.object(self.agent,'compress',wraps=self.agent.compress) as compress:
            budget=self.agent.decision_budget('next','inst',funcs)
            self.assertEqual(budget['input_tokens'],expected)
            self.assertEqual(self.s['usage']['input'],expected)
            self.assertEqual(budget['messages'],msgs)
            self.assertTrue(all(m['tokens']>0 for m in self.s['history']))
            compress.assert_not_called()
            self.s['active']['ctx']-=1
            budget=self.agent.decision_budget('next','inst',funcs)
            compress.assert_called_once()
            self.assertEqual(budget['input_tokens'],orbit_context.token_meter(self.agent).request(budget['messages'],funcs))
            self.assertLessEqual(budget['input_tokens']+budget['max_tokens'],self.s['active']['ctx'])

    def test_incremental_turn_costs_and_model_invalidation(self):
        del self.agent.size
        calls=[]
        def request(path,body,timeout):
            self.assertEqual(path,'/tokenize')
            calls.append(body['content'])
            return json_response(dict(tokens=[1]*orbit_context.estimate(body['content'])))
        self.agent.request=request
        def turn(i):
            tc=dict(id=str(i),function=dict(name='read_file',arguments='{"path":"a.py"}'))
            res=dict(tool_call_id=str(i),name='read_file',content=f'line-{i} '+'x'*3000)
            return dict(round=i,assistant=dict(tool_calls=[tc]),results=[res])
        for cap in ('native','schema'):
            with self.subTest(cap=cap):
                self.s['active']['model']=cap
                turns=self.t.t['turns']=[turn(i) for i in range(24)]
                used=self.t._estimate_task_messages_tokens(cap)
                self.assertTrue(all(tr['tokens'] and tr['results'][0]['tokens'] for tr in turns))
                calls.clear()
                with patch('orbit_context.json.dumps',side_effect=AssertionError('unchanged messages serialized')):
                    self.assertEqual(self.t._estimate_task_messages_tokens(cap),used)
                self.assertEqual(calls,[])
                turns.append(turn(24))
                self.assertGreater(self.t._estimate_task_messages_tokens(cap),used)
                self.assertTrue(0<len(calls)<=3)
                self.assertFalse(any('line-0 ' in text for text in calls))
                calls.clear()
                turns[0]['results'][0]['content']='pruned'
                self.t._estimate_task_messages_tokens(cap)
                self.assertEqual(len(calls),1)
                self.assertIn('pruned',calls[0])
                calls.clear()
                turns[0]['assistant']['tool_calls'][0]['function']['arguments']='{"path":"changed.py"}'
                self.t._estimate_task_messages_tokens(cap)
                self.assertEqual(len(calls),1)
                self.assertIn('changed.py',calls[0])
                calls.clear()
                self.s['active']['model']=cap+'-new'
                self.t._estimate_task_messages_tokens(cap)
                self.assertTrue(any('line-1 ' in text for text in calls))

    def test_prepare_reuses_cached_messages_and_detects_changed_schema(self):
        self.t.live=True
        self.t.start=time.monotonic()
        tools=self.agent.functions()
        budget=self.agent.decision_budget('next','instr',tools)
        body=dict(messages=budget['messages'],tools=tools,max_tokens=budget['max_tokens'])
        self.t.t['limits']['tokens']=budget['input_tokens']+180
        with patch('orbit_context.json.dumps',side_effect=AssertionError('recounted request')):
            self.t.prepare(body)
        self.assertEqual(body['max_tokens'],180)
        tools[0]['function']['description']+='x'*90
        self.t.prepare(body)
        self.assertEqual(body['max_tokens'],150)
        self.assertFalse(any('tokens' in m for m in body['messages']))

    def test_matrix_ctx_and_max_output_for_native_schema_and_legacy_run(self):
        # 8192 ctx + maxOutput=2048 allows generating > 1024 tokens of complete arguments (native & schema & run)
        long_content = 'x' * 5000  # ~1250+ tokens
        captured = []

        def fake_request_native(path, body, timeout):
            captured.append(deepcopy(body))
            return json_response({
                'choices': [{
                    'finish_reason': 'tool_calls',
                    'message': {'tool_calls': [{'function': {'name': 'write_file', 'arguments': json.dumps({'path': 'big.txt', 'content': long_content})}}]},
                }],
                'usage': {'prompt_tokens': 500, 'completion_tokens': 1300},
            })

        self.agent.request = fake_request_native
        name, args = self.agent.step('write big file')
        self.assertEqual(name, 'write_file')
        self.assertEqual(len(args['content']), 5000)
        self.assertEqual(captured[-1]['max_tokens'], 2048)
        self.assertEqual(captured[-1]['temperature'], self.s['sampling']['temperature'])
        self.assertEqual(captured[-1]['top_p'], self.s['sampling']['topP'])

        # Schema fallback with 8192 ctx + maxOutput=2048 -> max_tokens == 2048 (> 1024)
        self.s['capability'] = 'schema'
        captured.clear()

        def fake_request_schema(path, body, timeout):
            captured.append(deepcopy(body))
            return json_response({
                'choices': [{
                    'finish_reason': 'stop',
                    'message': {'content': json.dumps({'action': 'write_file', 'input': 'big.txt', 'body': long_content})},
                }],
                'usage': {'prompt_tokens': 400, 'completion_tokens': 1300},
            })

        self.agent.request = fake_request_schema
        name, args = self.agent.step('write big file')
        self.assertEqual(captured[-1]['max_tokens'], 2048)
        self.assertEqual(len(args['content']), 5000)

        # 4096 ctx + maxOutput=512 -> never raised above 512
        self.s['active']['ctx'] = 4096
        self.s['sampling'] = providers.sampling({'maxOutput': 512})
        captured.clear()
        self.agent.step('short')
        self.assertEqual(captured[-1]['max_tokens'], 512)

        # 4096 ctx + maxOutput=0 -> bounded by ctx headroom (not hardcoded 1024)
        self.s['sampling'] = providers.sampling({'maxOutput': 0})
        captured.clear()
        self.agent.step('unlimited')
        self.assertGreater(captured[-1]['max_tokens'], 1024)

        # Legacy Agent.run also uses decision_budget (not hardcoded 1024)
        self.s['active']['ctx'] = 8192
        self.s['sampling'] = providers.sampling({'maxOutput': 2048})
        captured.clear()
        self.agent.request = lambda p, b, t: (captured.append(deepcopy(b)) or json_response({
            'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'answer', 'input': 'done', 'body': ''})}}]
        }))
        self.agent.run('legacy goal', 'human')
        self.assertEqual(captured[-1]['max_tokens'], 2048)

    def test_auto_output_keeps_summary_and_recent_turns_in_native_and_schema(self):
        self.s['active']['ctx']=60000
        self.s['sampling']=providers.sampling({'maxOutput':0,'reasoningEffort':'high','reasoningBudget':8192})
        self.s.update(compressed=1,summary='上轮任务执行情况。'*30,
                      history=[dict(role='user',content='summarized question'),
                               dict(role='assistant',content='summarized answer')])
        self.agent.compress=Mock(side_effect=AssertionError('不应压缩能放入上下文的历史'))
        funcs=self.agent.functions()
        self.assertIn(self.s['summary'],self.agent.decision_budget('next task','short inst',funcs)['messages'][0]['content'])
        self.s['history']+= [dict(role='user',content='recent question'),dict(role='assistant',content='recent answer')]
        self.t.live=True
        self.t.start=time.monotonic()
        self.t.t['limits']['tokens']=4500
        for cap in ('native','schema'):
            with self.subTest(capability=cap):
                self.s['capability']=cap
                self.t.t['tokens']=0
                captured=[]
                def request(path,body,timeout):
                    captured.append(deepcopy(body))
                    if cap=='native':
                        message={'tool_calls':[{'function':{'name':'read_file','arguments':'{"path":"demo.txt"}'}}]}
                        finish='tool_calls'
                    else:
                        message={'content':'{"action":"read_file","input":"demo.txt","body":""}'}
                        finish='stop'
                    return json_response({'choices':[{'finish_reason':finish,'message':message}],
                                          'usage':{'total_tokens':37}})
                self.agent.request=request
                self.assertEqual(self.agent.step('next task'),('read_file',{'path':'demo.txt'}))
                body,=captured
                self.assertIn(self.s['summary'],body['messages'][0]['content'])
                self.assertIn('recent answer',[msg['content'] for msg in body['messages']])
                actual_input=self.agent.size(json.dumps([body['messages'],body.get('tools',[])],ensure_ascii=False))+48
                self.assertEqual(body['max_tokens'],4500-actual_input)
                self.assertLessEqual(body['reasoning_budget'],body['max_tokens']-128)
                self.assertEqual(self.t.t['tokens'],37)
        self.agent.compress.assert_not_called()

    def test_tool_definitions_counted_once_and_insufficient_budget_compresses_or_pauses(self):
        # Verify tools are counted once in decision_budget (input_tokens includes both messages and tools)
        funcs = self.agent.functions()
        tools_toks = self.agent.size(json.dumps(funcs, ensure_ascii=False))
        b = self.agent.decision_budget('hello', 'inst', tools=funcs)
        self.assertGreater(b['input_tokens'], tools_toks)
        self.assertLess(b['input_tokens'], tools_toks * 2 + 200)

        # Remaining task token budget constrains max_tokens when tighter than maxOutput and ctx
        self.t.live = True
        self.t.start = time.monotonic()
        self.t.t['limits']['tokens'] = b['input_tokens'] + 300
        self.t.t['tokens'] = 0
        b2 = self.agent.decision_budget('hello', 'inst', tools=funcs)
        self.assertEqual(b2['reason'], 'taskBudget')
        self.assertEqual(b2['max_tokens'], 300)

        # Insufficient remaining task budget pauses WITHOUT sending request
        self.t.t['limits']['tokens'] = 50
        with patch.object(self.agent, 'request') as req_mock:
            with self.assertRaises(BudgetError):
                self.agent.step('hello')
            req_mock.assert_not_called()

        # Insufficient context headroom compresses old history first before pausing
        self.t.live = False
        self.s['active']['ctx'] = 4096
        self.s['sampling'] = providers.sampling({'maxOutput': 2048})
        self.s['history'] = [dict(role=r, content='history ' * 120) for _ in range(4) for r in ('user', 'assistant')]
        self.agent.complete = Mock(return_value='压缩摘要')
        b3 = self.agent.decision_budget('new prompt', 'short inst')
        self.assertGreater(self.s['compressed'], 0)
        self.assertGreaterEqual(b3['max_tokens'], 512)

    def test_thinking_params_respect_engine_capability_and_leave_action_room(self):
        # Local llama.cpp caps reasoning_budget inside max_tokens to leave room for final action
        self.s['active'] = dict(ctx=8192, engine='ROCm 2.86.1', model='local')
        self.s['sampling'] = providers.sampling({'maxOutput': 2048, 'reasoningEffort': 'high', 'reasoningBudget': 8192})
        captured = []
        self.agent.request = lambda p, b, t: (captured.append(deepcopy(b)) or json_response({
            'choices': [{'finish_reason': 'tool_calls', 'message': {'tool_calls': [{'function': {'name': 'read_file', 'arguments': '{"path":"a.txt"}'}}]}}]
        }))
        self.agent.step('read a.txt')
        sent = captured[-1]
        self.assertEqual(sent['max_tokens'], 2048)
        self.assertLess(sent['reasoning_budget'], 2048)
        self.assertGreaterEqual(sent['max_tokens'] - sent['reasoning_budget'], 128)
        self.assertEqual(sent['chat_template_kwargs']['enable_thinking'], True)

        # Unknown OpenAI-compatible backend does NOT blindly receive thinking params
        self.s['active'] = dict(external=True, engine='OpenAI Compatible', url='http://127.0.0.1:9000/v1', model='custom', ctx=8192)
        captured.clear()
        self.agent.step('read a.txt')
        sent_ext = captured[-1]
        for k in ('chat_template_kwargs', 'reasoning_budget', 'reasoning_budget_message', 'reasoning_effort'):
            self.assertNotIn(k, sent_ext)

    def test_failure_classification_accounting_no_half_exec_and_single_retry(self):
        self.t.live = True
        self.t.start = time.monotonic()
        self.s['capability'] = 'native'

        # 1) Streaming truncation (finish_reason=length): accounts tokens, never executes half tool, never concatenates
        # With maxOutput=512 and no compressible history & no thinking -> NO retry
        self.s['sampling'] = providers.sampling({'maxOutput': 512, 'reasoningEffort': 'off'})
        calls = {'n': 0}

        def stream_trunc(path, body, timeout):
            calls['n'] += 1
            return sse_response([
                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': '{"command":"Get-'}}]}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'length'}], 'usage': {'prompt_tokens': 120, 'completion_tokens': 512, 'total_tokens': 632}},
            ])

        self.agent.request = stream_trunc
        with patch.object(self.agent.tools, 'run') as run_mock:
            with self.assertRaises(TruncatedOutputError):
                self.agent.step('run')
            run_mock.assert_not_called()
        self.assertEqual(calls['n'], 1)
        self.assertEqual(self.t.t['tokens'], 632)
        self.assertFalse(self.t.t['estimated'])

        # 2) Stream interrupted without usage -> estimated accounting & StreamInterruptedError
        self.t.t['tokens'] = 0
        self.agent.request = lambda p, b, t: sse_response([
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': '{"path":"a'}}]}}]},
        ])
        with self.assertRaises(StreamInterruptedError):
            self.agent.step('read')
        self.assertGreater(self.t.t['tokens'], 0)
        self.assertTrue(self.t.t['estimated'])

        # 3) Empty output -> EmptyOutputError
        self.agent.request = lambda p, b, t: sse_response([
            {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
        ])
        with self.assertRaises(EmptyOutputError):
            self.agent.step('read')

        # 4) Arg error when finished -> ToolArgError
        self.agent.request = lambda p, b, t: sse_response([
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': "{'path':'a'}"}}]}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
        ])
        with self.assertRaises(ToolArgError):
            self.agent.step('read')

        # 5) Pure-reasoning retry happens ONCE when thinking used space & budget remains (never concatenates half args)
        self.s['sampling'] = providers.sampling({'maxOutput': 1024, 'reasoningEffort': 'high', 'reasoningBudget': 800})
        seen_bodies = []

        def retry_req(path, body, timeout):
            seen_bodies.append(deepcopy(body))
            if len(seen_bodies) == 1:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': '{"path":"partial'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'length'}], 'usage': {'total_tokens': 400}},
                ])
            return sse_response([
                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': '{"path":"demo.txt"}'}}]}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 300}},
            ])

        self.agent.request = retry_req
        name, args = self.agent.step('read demo.txt')
        self.assertEqual((name, args), ('read_file', {'path': 'demo.txt'}))
        self.assertEqual(len(seen_bodies), 2)
        self.assertEqual(seen_bodies[1]['chat_template_kwargs'], {'enable_thinking': False})
        self.assertEqual(seen_bodies[1]['reasoning_budget'], 0)

    def test_send_and_resume_share_route_sampling_and_fallback_recovery(self):
        agent_cfg = dict(external=True, engine='OpenAI Compatible', url='http://127.0.0.1:9000/v1', model='m1', ctx=8192)
        fallback_cfg = dict(external=True, engine='OpenAI Compatible', url='http://127.0.0.1:9001/v1', model='m2', ctx=4096)
        agent_preset = dict(config=agent_cfg, sampling={'temperature': 0.8, 'maxOutput': 2048})
        fb_preset = dict(config=fallback_cfg, sampling={'temperature': 0.2, 'maxOutput': 1024})
        fake_state = dict(
            self.s,
            presets={'agent_p': agent_preset, 'fb_p': fb_preset},
            routes={'agent': 'agent_p', 'fallback': 'fb_p'},
            winners={},
            prefs={},
            busy=False,
            error='',
            lastRoute='',
            failover='',
            available=[],
        )
        fake_state['sampling'] = providers.sampling({})
        self.t.t['status'] = '已暂停'
        self.t.t['reason'] = 'paused'

        captured_run = []
        with patch.object(m, 'state', fake_state), patch.object(m, 'runtime', self.rt), patch.object(m, 'load_for_task') as load_mock, patch.object(m, 'persist'):
            with patch.object(self.rt.tasks, 'run', side_effect=lambda *a, **kw: captured_run.append(dict(sampling=dict(m.state['sampling']), lastRoute=m.state['lastRoute']))):
                # Resume uses agent route sampling (maxOutput=2048) identically to send
                m.work('resume', dict(id=self.t.t['id'], session=fake_state['sessionId'], config=agent_cfg, budget={}))
                self.assertEqual(captured_run[-1]['sampling']['maxOutput'], 2048)
                self.assertEqual(captured_run[-1]['lastRoute'], 'agent_p')
                load_mock.assert_called_once()

                # Send also selects the same agent route sampling
                self.t.t['status'] = '已完成'
                fake_state['sampling'] = providers.sampling({})
                m.work('send', dict(config=agent_cfg, agent=True, text='do task', mode='human', budget={}))
                self.assertEqual(captured_run[-1]['sampling']['maxOutput'], 2048)
                self.assertEqual(captured_run[-1]['lastRoute'], 'agent_p')

        # Fallback route recovery dynamically adapts budget to smaller fallback ctx
        self.s['active'] = dict(fallback_cfg)
        self.s['sampling'] = providers.sampling({'maxOutput': 0})
        b_fb = self.agent.decision_budget('hello', 'inst')
        self.assertLess(b_fb['max_tokens'], 4096)

    def test_r31_compression_spending_recomputes_budget_and_syncs_thinking(self):
        # Exact repro from FIX-VERIFICATION: limit=3000, summary spends 1200 -> sent max_tokens=238, reasoning<=110
        self.t.live = True
        self.t.start = time.monotonic()
        self.t.t['limits']['tokens'] = 3000
        self.t.t['tokens'] = 0
        self.s['active'] = dict(ctx=4096, engine='ROCm 2.86.1', model='local')
        self.s['sampling'] = providers.sampling({
            'maxOutput': 2048,
            'reasoningEffort': 'high',
            'reasoningBudget': 8192,
            'reasoningBudgetMessage': 'Finish now',
        })
        self.s['history'] = [dict(role=r, content='history ' * 120) for _ in range(4) for r in ('user', 'assistant')]

        def exact_summary(*args, **kwargs):
            self.t.account({'usage': {'total_tokens': 1200}}, {})
            return 'summary'

        self.agent.complete = exact_summary
        funcs = self.agent.functions()
        exact_b = self.agent.decision_budget('new prompt', 'short inst', funcs)
        captured_exact = []
        self.agent.request = lambda p, b, t: (captured_exact.append(deepcopy(b)) or sse_response([
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': '{"path":"a.txt"}'}}]}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 20}},
        ]))
        self.agent.native(exact_b['messages'], exact_b, tools=funcs)
        self.assertGreater(self.s['compressed'], 0)
        self.assertEqual(self.t.t['tokens'], 1220)
        self.assertEqual(exact_b['max_tokens'], 1800 - exact_b['input_tokens'])
        self.assertGreater(exact_b['max_tokens'], 128)
        self.assertEqual(captured_exact[0]['max_tokens'], exact_b['max_tokens'])
        self.assertLessEqual(captured_exact[0]['reasoning_budget'], exact_b['max_tokens'] - 128)
        self.assertGreaterEqual(captured_exact[0]['max_tokens'] - captured_exact[0]['reasoning_budget'], 128)

        # Both native and schema step() paths recompute budget after compression and sync thinking
        for cap in ('native', 'schema'):
            with self.subTest(capability=cap):
                self.setUp()
                self.t.live = True
                self.t.start = time.monotonic()
                self.t.t['limits']['tokens'] = 3150
                self.t.t['tokens'] = 0
                self.s['active'] = dict(ctx=4096, engine='ROCm 2.86.1', model='local')
                self.s['capability'] = cap
                self.s['sampling'] = providers.sampling({
                    'maxOutput': 2048,
                    'reasoningEffort': 'high',
                    'reasoningBudget': 8192,
                    'reasoningBudgetMessage': 'Finish now',
                })
                self.s['history'] = [dict(role=r, content='history ' * 120) for _ in range(4) for r in ('user', 'assistant')]

                summary_bodies = []
                orig_complete = self.agent.complete

                def summary_spy(msgs, schema=None, limit=768, cache_prompt=True):
                    if schema and 'summary' in schema.get('properties', {}):
                        summary_bodies.append((msgs, schema, limit))
                        self.t.account({'usage': {'total_tokens': 1200}}, {})
                        return 'summary'
                    return orig_complete(msgs, schema=schema, limit=limit)

                self.agent.complete = summary_spy
                sent_bodies = []

                def req_spy(path, body, timeout):
                    sent_bodies.append(deepcopy(body))
                    if cap == 'native':
                        return sse_response([
                            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'read_file', 'arguments': '{"path":"a.txt"}'}}]}}]},
                            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 50}},
                        ])
                    return json_response({
                        'choices': [{
                            'finish_reason': 'stop',
                            'message': {'content': json.dumps({'action': 'read_file', 'input': 'a.txt', 'body': ''})},
                        }],
                        'usage': {'total_tokens': 50},
                    })

                self.agent.request = req_spy
                name, args = self.agent.step('new prompt')
                self.assertEqual((name, args), ('read_file', {'path': 'a.txt'}))
                self.assertGreater(self.s['compressed'], 0)
                self.assertTrue(summary_bodies)
                self.assertEqual(len(sent_bodies), 1)
                sent = sent_bodies[0]
                in_toks = self.agent.size(json.dumps([sent['messages'], sent.get('tools', [])], ensure_ascii=False)) + 48
                self.assertEqual(sent['max_tokens'], 1950 - in_toks)
                if sent['max_tokens'] <= 128:
                    self.assertEqual(sent['reasoning_budget'], 0)
                    self.assertEqual(sent['chat_template_kwargs'], {'enable_thinking': False})
                else:
                    self.assertGreaterEqual(sent['max_tokens'] - sent['reasoning_budget'], 128)
                    self.assertEqual(sent['chat_template_kwargs']['enable_thinking'], True)

    def test_r31_boundary_127_128_129_exhausted_shrink_and_non_decision_isolation(self):
        self.t.live = True
        self.t.start = time.monotonic()
        self.s['active'] = dict(ctx=8192, engine='ROCm 2.86.1', model='local')
        self.s['sampling'] = providers.sampling({
            'maxOutput': 2048,
            'reasoningEffort': 'high',
            'reasoningBudget': 8192,
            'reasoningBudgetMessage': 'Wrap up',
        })
        funcs = self.agent.functions()
        base_b = self.agent.decision_budget('hello', 'inst', tools=funcs)
        in_toks = base_b['input_tokens']

        # Boundaries 127, 128, 129 on BOTH native and schema
        for avail in (127, 128, 129):
            for cap in ('native', 'schema'):
                with self.subTest(avail=avail, cap=cap):
                    self.s['capability'] = cap
                    self.t.t['tokens'] = 0
                    self.t.t['limits']['tokens'] = 48000
                    probe_b = self.agent.decision_budget('hello', 'inst', tools=(funcs if cap == 'native' else None))
                    self.t.t['limits']['tokens'] = probe_b['input_tokens'] + avail
                    sent = []

                    def cap_req(path, body, timeout):
                        sent.append(deepcopy(body))
                        if cap == 'native':
                            return sse_response([
                                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': '{"command":"dir"}'}}]}}]},
                                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 10}},
                            ])
                        return json_response({
                            'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'terminal', 'input': 'dir', 'body': ''})}}],
                            'usage': {'total_tokens': 10},
                        })

                    self.agent.request = cap_req
                    if cap == 'native':
                        self.agent.native(probe_b['messages'], budget=dict(probe_b, max_tokens=avail), tools=funcs)
                    else:
                        self.agent.complete(probe_b['messages'], dict(type='object', properties={'action': {'type': 'string'}}), avail)
                    body = sent[-1]
                    self.assertEqual(body['max_tokens'], avail)
                    if avail <= 128:
                        self.assertEqual(body['reasoning_budget'], 0)
                        self.assertEqual(body['chat_template_kwargs'], {'enable_thinking': False})
                        self.assertNotIn('reasoning_effort', body)
                        self.assertNotIn('reasoning_budget_message', body)
                    else:
                        self.assertEqual(body['reasoning_budget'], 1)
                        self.assertEqual(body['max_tokens'] - body['reasoning_budget'], 128)
                        self.assertEqual(body['chat_template_kwargs']['enable_thinking'], True)

        # If tasks.prepare shrinks max_tokens below stale budget BEFORE send (e.g. 1438 -> 238, or 1438 -> 128, or below min_usable)
        self.s['capability'] = 'native'
        self.t.t['tokens'] = 0
        self.t.t['limits']['tokens'] = in_toks + 238
        stale_b = dict(base_b, max_tokens=1438)
        sent = []
        self.agent.request = lambda p, b, t: (sent.append(deepcopy(b)) or sse_response([
            {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': '{"command":"dir"}'}}]}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 5}},
        ]))
        self.agent.native(stale_b['messages'], budget=stale_b, tools=funcs)
        self.assertEqual(sent[-1]['max_tokens'], 238)
        self.assertLessEqual(sent[-1]['reasoning_budget'], 110)

        # Shrink 1438 -> 128 strips stale reasoning_effort / reasoning_budget_message & disables thinking
        self.t.t['tokens'] = 0
        self.t.t['limits']['tokens'] = in_toks + 128
        sent.clear()
        self.agent.native(stale_b['messages'], budget=stale_b, tools=funcs)
        self.assertEqual(sent[-1]['max_tokens'], 128)
        self.assertEqual(sent[-1]['reasoning_budget'], 0)
        self.assertEqual(sent[-1]['chat_template_kwargs'], {'enable_thinking': False})
        self.assertNotIn('reasoning_effort', sent[-1])
        self.assertNotIn('reasoning_budget_message', sent[-1])

        # Below min_usable (e.g. 20 tokens left after prompt) pauses WITHOUT sending request
        self.t.t['tokens'] = 0
        self.t.t['limits']['tokens'] = in_toks + 20
        with patch.object(self.agent, 'request') as req_mock:
            with self.assertRaises(Pause):
                self.agent.native(stale_b['messages'], budget=stale_b, tools=funcs)
            req_mock.assert_not_called()

        # Compression exhausting task budget pauses in decision_budget WITHOUT sending decision request
        self.setUp()
        self.t.live = True
        self.t.start = time.monotonic()
        self.t.t['limits']['tokens'] = 3000
        self.s['active'] = dict(ctx=4096, engine='ROCm 2.86.1', model='local')
        self.s['sampling'] = providers.sampling({'maxOutput': 0, 'reasoningEffort': 'high', 'reasoningBudget': 8192})
        self.s['history'] = [dict(role=r, content='history ' * 120) for _ in range(4) for r in ('user', 'assistant')]

        def expensive_summary(*a, **kw):
            self.t.account({'usage': {'total_tokens': 2980}}, {})
            return 'summary'

        self.agent.complete = expensive_summary
        with patch.object(self.agent, 'request') as req_mock:
            with self.assertRaises(BudgetError):
                self.agent.step('prompt')
            req_mock.assert_not_called()

        # Non-decision calls (summary, verify/plan structured) never receive decision thinking params;
        # unsupported OpenAI-Compatible external backend never receives thinking params
        self.setUp()
        self.t.live = True
        self.t.start = time.monotonic()
        self.t.t['limits']['tokens'] = 20000
        self.s['sampling'] = providers.sampling({'maxOutput': 1024, 'reasoningEffort': 'high', 'reasoningBudget': 4096, 'reasoningBudgetMessage': 'msg'})
        non_dec_bodies = []
        self.agent.request = lambda p, b, t: (non_dec_bodies.append(deepcopy(b)) or json_response({
            'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}],
            'usage': {'total_tokens': 20},
        }))
        self.t.structured('Verify answer', 'prompt', {'pass': {'type': 'boolean'}, 'feedback': {'type': 'string'}})
        verify_b = non_dec_bodies[-1]
        self.assertNotIn('reasoning_budget', verify_b)
        self.assertNotIn('reasoning_effort', verify_b)
        self.assertNotIn('reasoning_budget_message', verify_b)
        self.assertEqual(verify_b['chat_template_kwargs'], {'enable_thinking': False})

        self.s['active'] = dict(external=True, engine='OpenAI Compatible', url='http://127.0.0.1:9000/v1', model='m', ctx=8192)
        non_dec_bodies.clear()
        self.agent.step('hi')
        for k in ('chat_template_kwargs', 'reasoning_budget', 'reasoning_budget_message', 'reasoning_effort'):
            self.assertNotIn(k, non_dec_bodies[-1])

    def test_r31_send_resume_and_truncation_retry_after_compression(self):
        agent_cfg = dict(ctx=4096, engine='ROCm 2.86.1', model='local')
        agent_preset = dict(config=agent_cfg, sampling={'maxOutput': 2048, 'reasoningEffort': 'high', 'reasoningBudget': 8192})
        self.s.update(
            active=dict(agent_cfg),
            capability='native',
            presets={'agent_p': agent_preset},
            routes={'agent': 'agent_p'},
            winners={},
            prefs={},
            busy=False,
            error='',
            lastRoute='',
            failover='',
            available=[],
        )
        self.s['history'] = [dict(role=r, content='history ' * 120) for _ in range(4) for r in ('user', 'assistant')]

        # 1) First send hits truncation -> accounts once -> retry after compression adjusts max_tokens & disables thinking, no side effects replayed
        tool_execs = []
        seen_bodies = []

        def fake_tool_run(name, args, mode):
            tool_execs.append((name, args))
            return 'ok'

        def fake_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'summary' in props:
                seen_bodies.append(('summary', deepcopy(body)))
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"s"}'}}], 'usage': {'total_tokens': 400}})
            if 'steps' in props:
                seen_bodies.append(('plan', deepcopy(body)))
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["do"]}'}}], 'usage': {'total_tokens': 50}})
            if 'pass' in props:
                seen_bodies.append(('verify', deepcopy(body)))
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}], 'usage': {'total_tokens': 50}})
            seen_bodies.append(('decision', deepcopy(body)))
            dec_count = sum(1 for k, _ in seen_bodies if k == 'decision')
            if dec_count == 1:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'write_file', 'arguments': '{"path":"x.txt","content":"half'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'length'}], 'usage': {'total_tokens': 600}},
                ])
            if dec_count == 2:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'write_file', 'arguments': '{"path":"x.txt","content":"ok"}'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 200}},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': 'done'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 100}},
            ])

        with patch.object(m, 'state', self.s), patch.object(m, 'runtime', self.rt), patch.object(m, 'normalized', side_effect=lambda c: dict(c)), patch.object(m, 'load_for_task'), patch.object(m, 'persist'), patch.object(m, 'save'):
            self.agent.request = fake_req
            self.agent.tools.run = fake_tool_run
            m.work('send', dict(config=agent_cfg, agent=True, text='write x.txt', mode='human', budget=dict(tokens=3000, rounds=5, tools=5, seconds=60)))

        self.assertEqual(self.s.get('error', ''), '')
        dec_bodies = [b for k, b in seen_bodies if k == 'decision']
        verify_bodies = [b for k, b in seen_bodies if k == 'verify']
        summary_bodies = [b for k, b in seen_bodies if k == 'summary']
        self.assertEqual(len(dec_bodies), 3)
        self.assertTrue(verify_bodies)
        self.assertTrue(summary_bodies)
        self.assertTrue(all(b['cache_prompt'] is False for b in summary_bodies+verify_bodies))
        # Non-decision calls never receive decision thinking params
        for vb in verify_bodies + summary_bodies:
            self.assertNotIn('reasoning_budget', vb)
            self.assertNotIn('reasoning_effort', vb)
        # First truncated call never ran tool; retry disabled thinking & reflected spent tokens (single billing)
        self.assertEqual(len(tool_execs), 1)
        self.assertEqual(dec_bodies[1]['chat_template_kwargs'], {'enable_thinking': False})
        self.assertEqual(dec_bodies[1]['reasoning_budget'], 0)
        self.assertLess(dec_bodies[1]['max_tokens'], dec_bodies[0]['max_tokens'])

        # 2) Resume path also enforces updated remaining budget and thinking sync
        seen_bodies.clear()
        self.t.t['status'] = '已暂停'
        self.t.t['reason'] = 'paused'
        self.t.t['tokens'] = 3000
        self.t.t['limits']['tokens'] = 4500
        self.s['history'] = []
        self.s['compressed'] = 0

        def resume_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'pass' in props:
                seen_bodies.append(('verify', deepcopy(body)))
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}], 'usage': {'total_tokens': 50}})
            seen_bodies.append(('decision', deepcopy(body)))
            return sse_response([
                {'choices': [{'delta': {'content': 'resumed done'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 60}},
            ])

        with patch.object(m, 'state', self.s), patch.object(m, 'runtime', self.rt), patch.object(m, 'normalized', side_effect=lambda c: dict(c)), patch.object(m, 'load_for_task'), patch.object(m, 'persist'), patch.object(m, 'save'):
            self.agent.request = resume_req
            m.work('resume', dict(id=self.t.t['id'], session=self.s['sessionId'], config=agent_cfg, budget=dict(tokens=4500, rounds=8, tools=8, seconds=60)))
        self.assertEqual(self.s.get('error', ''), '')
        self.assertEqual(self.t.t['status'], '已完成')
        resumed_dec = [b for k, b in seen_bodies if k == 'decision'][-1]
        in_toks = self.agent.size(json.dumps([resumed_dec['messages'], resumed_dec.get('tools', [])], ensure_ascii=False)) + 48
        self.assertEqual(resumed_dec['max_tokens'], 1500 - in_toks)
        self.assertGreaterEqual(resumed_dec['max_tokens'] - resumed_dec['reasoning_budget'], 128)

    def test_validation_passed_triggers_slim_wrap_up_under_soft_token_budget(self):
        import sys
        pkg = self.root / 'pkg'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('', encoding='utf8')
        (pkg / 'calc.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf8')
        (pkg / 'test_calc.py').write_text(
            'import unittest\nfrom pkg.calc import add\n'
            'class T(unittest.TestCase):\n'
            '    def test_add(self):\n'
            '        self.assertEqual(add(2, 3), 5)\n',
            encoding='utf8',
        )
        cmd = f"& '{sys.executable}' -B -m unittest discover -s pkg -v"
        self.agent.tools.confirm = lambda e: True
        orig_run = self.agent.tools.run

        for cap in ('native', 'schema'):
            with self.subTest(capability=cap):
                (pkg / 'calc.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf8')
                self.t.t = None
                self.s['capability'] = cap
                self.s['history'] = [
                    {'role': 'user', 'content': 'OLD_HISTORY_NOISE ' * 40},
                    {'role': 'assistant', 'content': 'OLD_HISTORY_NOISE ' * 40},
                ]
                self.s['rules'] = 'RULES_BLOAT ' * 30
                self.s['sampling'] = providers.sampling({'maxOutput': 512, 'reasoningEffort': 'off'})
                seen_bodies = []
                terminal_execs = []

                def spy_run(name, args, mode, *rest, **kw):
                    if name == 'terminal':
                        terminal_execs.append(args.get('command'))
                    return orig_run(name, args, mode, *rest, **kw)

                self.agent.tools.run = spy_run

                def fake_req(path, body, timeout):
                    props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
                    if 'steps' in props:
                        seen_bodies.append(('plan', deepcopy(body)))
                        return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["fix","test","answer"]}'}}], 'usage': {'total_tokens': 200}})
                    if 'pass' in props:
                        seen_bodies.append(('verify', deepcopy(body)))
                        return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"verified"}'}}], 'usage': {'total_tokens': 120}})
                    seen_bodies.append(('decision', deepcopy(body)))
                    dec_n = sum(1 for k, _ in seen_bodies if k == 'decision')
                    if dec_n == 1:
                        # Edit calc.py
                        args_json = json.dumps({'path': 'pkg/calc.py', 'old': 'return a - b', 'new': 'return a + b'})
                        if cap == 'native':
                            return sse_response([
                                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'replace_text', 'arguments': args_json}}]}}]},
                                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 1500}},
                            ])
                        return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'replace_text', 'input': 'pkg/calc.py', 'body': json.dumps({'old': 'return a - b', 'new': 'return a + b'})})}}], 'usage': {'total_tokens': 1500}})
                    if dec_n == 2:
                        # Run registered validation command; exhaust remaining soft token budget deterministically (300 left < normal input)
                        if cap == 'native':
                            return sse_response([
                                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': json.dumps({'command': cmd})}}]}}]},
                                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 2000}},
                            ])
                        return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'terminal', 'input': cmd, 'body': ''})}}], 'usage': {'total_tokens': 2000}})
                    # Dec 3: slim wrap-up final answer (no tools, no history)
                    if cap == 'native':
                        return sse_response([
                            {'choices': [{'delta': {'content': '已修复 pkg/calc.py 并通过全部单测。'}}]},
                            {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 450}},
                        ])
                    return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'answer', 'input': '已修复 pkg/calc.py 并通过全部单测。', 'body': ''})}}], 'usage': {'total_tokens': 450}})

                self.agent.request = fake_req
                # Limit 4000: after plan(200)+dec1(1500)+dec2(2000)=3700, only 300 tokens remain (< normal prompt+history+tools)
                self.t.run('修复 add 函数', 'human', {'rounds': 8, 'tools': 8, 'tokens': 4000}, validation=cmd)

                self.assertEqual(self.t.t['status'], '已完成')
                self.assertTrue(self.t.t['wrapUpUsed'])
                self.assertIsNone(self.t.t['budgetPause'])
                self.assertEqual(terminal_execs, [cmd])
                wrap_dec = [b for k, b in seen_bodies if k == 'decision'][-1]
                wrap_verify = [b for k, b in seen_bodies if k == 'verify'][-1]
                self.assertNotIn('tools', wrap_dec)
                self.assertNotIn('OLD_HISTORY_NOISE', json.dumps(wrap_dec, ensure_ascii=False))
                self.assertNotIn('OLD_HISTORY_NOISE', json.dumps(wrap_verify, ensure_ascii=False))
                self.assertIn('Validation command passed', json.dumps(wrap_dec, ensure_ascii=False))
                self.assertIn('pkg/calc.py', json.dumps(wrap_dec, ensure_ascii=False))

    def test_budget_exhaustion_without_valid_validation_pauses_with_diagnostics(self):
        pkg = self.root / 'pkg'
        pkg.mkdir(exist_ok=True)
        (pkg / '__init__.py').write_text('', encoding='utf8')
        (pkg / 'calc.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf8')
        (pkg / 'test_calc.py').write_text('import unittest\n', encoding='utf8')
        cmd = 'python -B -m unittest discover -s pkg -v'
        self.s['capability'] = 'native'
        self.s['rules'] = 'RULES_TEXT ' * 20
        self.s['sampling'] = providers.sampling({'maxOutput': 512, 'reasoningEffort': 'off'})
        self.agent.tools.confirm = lambda e: True

        # 1) Pass validation on V1, then edit test_calc.py -> V2 and exhaust token budget: MUST pause, never bypass validation
        real_run = self.agent.tools.run
        self.agent.tools.run = lambda name, args, mode, *r, **kw: '退出码 0\nOK' if name == 'terminal' else real_run(name, args, mode, *r, **kw)

        def req_stale(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["validate","edit"]}'}}], 'usage': {'total_tokens': 100}})
            dec_n = len(self.t.t['log'])
            if dec_n == 0:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': json.dumps({'command': cmd})}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 1200}},
                ])
            return sse_response([
                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'write_file', 'arguments': json.dumps({'path': 'pkg/test_calc.py', 'content': 'import unittest\n# modified\n'})}}]}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 2500}},
            ])

        self.agent.request = req_stale
        self.t.run('校验后改测试再耗尽预算', 'human', {'rounds': 8, 'tools': 8, 'tokens': 4000}, validation=cmd)
        self.assertEqual(self.t.t['status'], '已暂停')
        self.assertIsNone(self.t.t['pending'])
        self.assertIsNotNone(self.t.t['budgetPause'])
        self.assertFalse(self.t.t['budgetPause']['validationPassed'])
        self.assertEqual(self.t.t['budgetPause']['validationState'], '工作区已变更，旧结果失效')
        self.assertIn('剩余额度', self.t.t['reason'])
        self.assertIn('工作区已变更，旧结果失效', self.t.t['reason'])

        # 2) Even when validation passed, exhausting limits.tokens + WRAP_UP_ALLOWANCE pauses with full diagnostics
        self.t.t = None
        (pkg / 'calc.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf8')
        def req_over_wrap(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["validate","answer"]}'}}], 'usage': {'total_tokens': 100}})
            if not self.t.t['log']:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'terminal', 'arguments': json.dumps({'command': cmd})}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 1200}},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': 'oversized'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 8000}},
            ])

        self.agent.request = req_over_wrap
        self.t.run('连收尾缓冲也耗尽', 'human', {'rounds': 8, 'tools': 8, 'tokens': 4000}, validation=cmd)
        self.assertEqual(self.t.t['status'], '已暂停')
        self.assertIsNotNone(self.t.t['budgetPause'])
        self.assertTrue(self.t.t['budgetPause']['validationPassed'])
        self.assertEqual(self.t.t['budgetPause']['validationState'], '当前版本已通过')
        self.assertIn('剩余额度', self.t.t['reason'])
        self.assertIn('当前版本已通过', self.t.t['reason'])


class UnlimitedBudgetTests(unittest.TestCase):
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
            active=dict(ctx=8192, engine='ROCm 2.86.1', model='local'),
            capability='native',
            sessionId='unlimited-demo',
            sampling=providers.sampling({'maxOutput': 1024, 'reasoningEffort': 'off'}),
            policy=dict(files='confirm', shell='host', git=False, prompt='', replacePrompt=False, domains='', snapshot=''),
        )
        self.lib = SimpleNamespace(p={'id': 'unlimited-proj', 'policy': dict(self.s['policy'])}, flush=lambda: None)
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

    def test_limits_validation_zero_and_defaults(self):
        from orbit_tasks import DEFAULTS, MAXIMUM, limits
        self.assertEqual(limits({}), DEFAULTS)
        self.assertEqual(limits({'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0}), {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0})
        self.assertEqual(limits({'tokens': 0}), {**DEFAULTS, 'tokens': 0})
        for bad in ({'rounds': -1}, {'tools': True}, {'seconds': 1.5}, {'tokens': MAXIMUM['tokens'] + 1}):
            with self.assertRaises(ValueError):
                limits(bad)

    def test_unlimited_long_task_exceeds_defaults_and_triggers_handoff(self):
        for i in range(18):
            (self.root / f'f{i}.txt').write_text(f'file-{i}: ' + ('abcdef0123456789\n' * 12), encoding='utf8')
        seen_timeouts = []
        idx = {'i': 0}

        def req(path, body, timeout):
            seen_timeouts.append(timeout)
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["read 18 files","answer"]}'}}], 'usage': {'total_tokens': 300}})
            if 'modifiedFiles' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
                    'modifiedFiles': [],
                    'latestValidation': '未运行已登记验证命令',
                    'currentProgress': '正在连续读取文件',
                    'nextSteps': ['继续读取并收尾'],
                    'avoidRepeat': ['勿重读已读文件'],
                    'summary': '已整理前序文件交接摘要',
                })}}], 'usage': {'total_tokens': 400}})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}], 'usage': {'total_tokens': 200}})
            cur = idx['i']
            idx['i'] += 1
            if cur < 18:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': f'tc_{cur}', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': f'f{cur}.txt', 'start': 1, 'lines': 20})}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 3500}},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '已完成全部 18 个文件读取，总计超默认预算仍顺利完工。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 500}},
            ])

        self.agent.request = req
        self.s['active']['ctx'] = 4096
        self.t.run('逐一读取 f0..f17', 'human', {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0})
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertGreater(self.t.t['rounds'], 16)
        self.assertGreater(self.t.t['tools'], 12)
        self.assertGreater(self.t.t['tokens'], 48000)
        self.assertIsNone(self.t._token_left())
        self.assertTrue(all(isinstance(tm, (int, float)) and tm > 0 for tm in seen_timeouts))
        self.assertIsInstance(self.t.t.get('handoffSummary'), dict)

    def test_unlimited_keeps_loop_guard_and_resume_lifts_finite_pause(self):
        (self.root / 'dup.txt').write_text('hello\n', encoding='utf8')

        # 1) Unlimited still pauses on repeat read_file loop
        def loop_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["read","done"]}'}}], 'usage': {'total_tokens': 100}})
            return sse_response([
                {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'dup', 'function': {'name': 'read_file', 'arguments': '{"path":"dup.txt","start":1,"lines":10}'}}]}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 200}},
            ])

        self.agent.request = loop_req
        self.t.run('测试防死循环', 'human', {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0})
        self.assertEqual(self.t.t['status'], '已暂停')
        self.assertIn('重复操作', self.t.t['reason'])

        # 2) Finite budget pause -> resume with {rounds:0,tools:0,seconds:0,tokens:0} succeeds
        self.t.t = None
        (self.root / 'a.txt').write_text('A\n', encoding='utf8')
        (self.root / 'b.txt').write_text('B\n', encoding='utf8')
        (self.root / 'c.txt').write_text('C\n', encoding='utf8')
        step = {'n': 0}

        def resume_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["read files","answer"]}'}}], 'usage': {'total_tokens': 100}})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}], 'usage': {'total_tokens': 100}})
            n = step['n']
            step['n'] += 1
            if n < 3:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': f'r_{n}', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': f"{'abc'[n]}.txt", 'start': 1, 'lines': 10})}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 300}},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '放行恢复完成。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 150}},
            ])

        self.agent.request = resume_req
        self.t.run('有限预算转放行恢复', 'human', {'rounds': 2, 'tools': 2, 'seconds': 60, 'tokens': 8000})
        self.assertEqual(self.t.t['status'], '已暂停')
        self.assertIn('轮次预算耗尽', self.t.t['reason'])

        self.t.run('有限预算转放行恢复', 'human', {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0}, resume=True)
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertGreater(self.t.t['rounds'], 2)
        self.assertEqual(self.t.t['limits'], {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0})


if __name__ == '__main__':
    unittest.main()
