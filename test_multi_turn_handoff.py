import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import orbit_context
import orbit_tools
import providers
from orbit_agent import Agent
from orbit_runtime import Runtime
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


class MultiTurnHandoffTests(unittest.TestCase):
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
            active=dict(ctx=100000, external=True, model='local'),
            capability='native',
            sessionId='mt-sess',
            projectId='mt-proj',
            sampling=providers.sampling({'maxOutput': 2048, 'reasoningEffort': 'off'}),
            policy=dict(files='confirm', shell='host', git=False, prompt='', replacePrompt=False, domains='', snapshot=''),
        )
        self.lib = SimpleNamespace(p={'id': 'mt-proj', 'policy': dict(self.s['policy'])}, flush=lambda: None)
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

    def test_long_chain_native_multi_turn_strips_reasoning_and_no_mid_clip(self):
        # Create 4 files totaling > 10,000 chars so old 6,000-char clip would have mid-truncated
        pkg = self.root / 'inv'
        pkg.mkdir()
        (pkg / 'inventory.py').write_text('# core\n' + ('x = 12345678901234567890\n' * 120) + 'def val():\n    return 1\n', encoding='utf8')
        (pkg / 'test_inventory.py').write_text('# core test\n' + ('y = 22345678901234567890\n' * 120) + 'assert True\n', encoding='utf8')
        (pkg / 'inventory_cli.py').write_text('# cli\n' + ('c = 32345678901234567890\n' * 120) + 'def cli():\n    return 0\n', encoding='utf8')
        (pkg / 'test_inventory_cli.py').write_text('# cli test\n' + ('t = 42345678901234567890\n' * 120) + 'CLI_MARKER = "cli"\n', encoding='utf8')
        cmd = 'python -B -m unittest discover -s inv -v'

        real_run = self.agent.tools.run
        val_calls = {'n': 0}

        def spy_run(name, args, mode, *rest, **kw):
            if name == 'terminal':
                val_calls['n'] += 1
                if val_calls['n'] == 1:
                    return (
                        '退出码 1\n'
                        'test_core_a (test_inventory.InventoryTests) ... ok\n'
                        'test_core_b (test_inventory.InventoryTests) ... ok\n'
                        + ('detail line\n' * 120)
                        + 'FAILED (failures=1)\n'
                    )
                return '退出码 0\nRan 8 tests\nOK\n'
            return real_run(name, args, mode, *rest, **kw)

        self.agent.tools.run = spy_run

        scripted = [
            ('read_file', {'path': 'inv/inventory.py'}),
            ('read_file', {'path': 'inv/test_inventory.py'}),
            ('replace_text', {'path': 'inv/inventory.py', 'old': 'return 1', 'new': 'return 2'}),
            ('terminal', {'command': cmd}),
            ('read_file', {'path': 'inv/inventory_cli.py'}),
            ('read_file', {'path': 'inv/test_inventory_cli.py'}),
            ('replace_text', {'path': 'inv/inventory_cli.py', 'old': 'return 0', 'new': 'return 2'}),
            ('terminal', {'command': cmd}),
        ]
        seen_decisions = []

        def fake_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["core","cli","verify"]}'}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            seen_decisions.append(deepcopy(body))
            step_idx = len(seen_decisions) - 1
            if step_idx < len(scripted):
                name, args = scripted[step_idx]
                return sse_response([
                    {'choices': [{'delta': {'reasoning_content': f'SECRET_THOUGHT_ROUND_{step_idx + 1}'}}]},
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': f'call_s{step_idx}', 'function': {'name': name, 'arguments': json.dumps(args)}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 100}},
                ])
            return sse_response([
                {'choices': [{'delta': {'reasoning_content': 'FINAL_REASONING_ONLY'}}]},
                {'choices': [{'delta': {'content': '核心与 CLI 均已完成并验证通过。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 80}},
            ])

        self.agent.request = fake_req
        # Planning and verification have their own prompts. Retrieval changes
        # on every lookup so any mid-loop reassembly would change the prefix.
        with patch('orbit_context.orbit_memory.select_memories',side_effect=[(f'mem-{n}',[]) for n in range(12)]), \
             patch('orbit_context.orbit_skills.select_skills',side_effect=[(f'skill-{n}',[]) for n in range(12)]):
            self.t.run('完成三阶段库存任务', 'human', {'rounds': 20, 'tools': 20, 'tokens': 100000}, validation=cmd)
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertEqual(len(seen_decisions), 9)

        first=seen_decisions[0]['messages'][0]
        self.assertIn('mem-1',first['content'])
        self.assertIn('skill-1',first['content'])
        self.assertTrue(all(body['messages'][0]==first for body in seen_decisions))

        # Check final decision payload: standard assistant(tool_calls) + tool(tool_call_id) sequence
        final_msgs = seen_decisions[-1]['messages']
        roles = [m['role'] for m in final_msgs]
        self.assertEqual(roles[0], 'system')
        self.assertEqual(roles[1], 'user')
        self.assertIn('assistant', roles)
        self.assertIn('tool', roles)
        self.assertEqual(roles.count('assistant'), 8)
        self.assertEqual(roles.count('tool'), 8)

        # Every assistant tool_call id has a matching tool message; no historical reasoning leaked
        serialized = json.dumps(final_msgs, ensure_ascii=False)
        for i in range(1, 9):
            self.assertNotIn(f'SECRET_THOUGHT_ROUND_{i}', serialized)
        self.assertNotIn('…[中段截断]', serialized)

        tool_msgs = [m for m in final_msgs if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in tool_msgs], [f'call_s{i}' for i in range(8)])
        # Validation in round 4 kept InventoryTests ok separately from CLI read in round 6
        self.assertIn('test_core_a (test_inventory.InventoryTests) ... ok', tool_msgs[3]['content'])
        self.assertNotIn('CLI_MARKER', tool_msgs[3]['content'])
        self.assertIn('CLI_MARKER', tool_msgs[5]['content'])
        self.assertIn('Ran 8 tests', tool_msgs[7]['content'])

    def test_schema_degradation_and_fallback_renders_clean_multi_turn(self):
        (self.root / 'a.txt').write_text('alpha-content', encoding='utf8')
        (self.root / 'b.txt').write_text('beta-content', encoding='utf8')

        seen_schema_msgs = []
        step_n = {'n': 0}

        def fallback_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["read","answer"]}'}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            if 'tools' in body:
                # Trigger native -> schema degradation on 2nd turn
                if step_n['n'] == 1:
                    raise HTTPError('http://127.0.0.1/v1/chat/completions', 400, 'tools unsupported', {}, io.BytesIO(b''))
                step_n['n'] += 1
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'call_n1', 'function': {'name': 'read_file', 'arguments': '{"path":"a.txt"}'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'total_tokens': 30}},
                ])
            seen_schema_msgs.append(deepcopy(body['messages']))
            if len(seen_schema_msgs) == 1:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'read_file', 'input': 'b.txt', 'body': ''})}}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'action': 'answer', 'input': 'alpha-content & beta-content', 'body': ''})}}]})

        self.agent.request = fallback_req
        self.t.run('读取两个文件', 'human', {'rounds': 8, 'tools': 8})
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertEqual(self.s['capability'], 'schema')
        # In schema mode after fallback, round 1 & round 2 are rendered as distinct assistant/user turns
        last_msgs = seen_schema_msgs[-1]
        self.assertEqual([m['role'] for m in last_msgs], ['system', 'user', 'assistant', 'user', 'assistant', 'user'])
        self.assertIn('[Round 1 Action]', last_msgs[2]['content'])
        self.assertIn('alpha-content', last_msgs[3]['content'])
        self.assertIn('[Round 2 Action]', last_msgs[4]['content'])
        self.assertIn('beta-content', last_msgs[5]['content'])
        self.assertNotIn('…[中段截断]', json.dumps(last_msgs, ensure_ascii=False))

    def test_cache_hits_emit_short_references_without_duplicating_output(self):
        big = '\n'.join(f'line-{i:03d}-' + ('Z' * 20) for i in range(1, 20))
        (self.root / 'big.py').write_text(big + '\n', encoding='utf8')
        (self.root / 'other.py').write_text('x = 1\n', encoding='utf8')
        cmd = 'python -B -c "print(\'OK\')"'
        self.agent.tools.run = lambda name, args, mode, *r, **kw: '退出码 0\n' + ('LONG_TEST_OUTPUT\n' * 40) + 'OK\n' if name == 'terminal' else Agent.tools.f_orig(name, args, mode) if False else None
        # Wrap real tools.run only for terminal
        real_run = self.agent.tools.run
        # Reset since we overwrote above; restore via Runtime
        self.agent.tools = orbit_tools.Tools(self.s, self.agent.check, self.agent.complete, lambda e: True)
        self.agent.tools.runtime = self.rt
        real_run = self.agent.tools.run
        self.agent.tools.run = lambda name, args, mode, *r, **kw: ('退出码 0\n' + ('LONG_TEST_OUTPUT\n' * 40) + 'OK\n') if name == 'terminal' else real_run(name, args, mode, *r, **kw)

        seen_decisions = []
        actions = [
            ('read_file', {'path': 'big.py', 'start': 1, 'lines': 5}),
            ('terminal', {'command': cmd}),
            ('write_file', {'path': 'other.py', 'content': 'x = 2\n'}),  # unrelated edit
            ('read_file', {'path': 'big.py', 'start': 1, 'lines': 5}),   # same-version read_file cache hit
            ('terminal', {'command': cmd}),                              # wait: other.py changed workspace version, so let's run twice on same version:
        ]
        # Adjust sequence: run terminal -> read big -> read other -> read big (cached) -> terminal (cached) -> answer
        actions = [
            ('read_file', {'path': 'big.py', 'start': 1, 'lines': 5}),
            ('terminal', {'command': cmd}),
            ('read_file', {'path': 'other.py'}),
            ('read_file', {'path': 'big.py', 'start': 1, 'lines': 5}),   # cached read_file hit!
            ('terminal', {'command': cmd}),                              # cached validation hit!
        ]

        def fake_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["read","verify","answer"]}'}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            seen_decisions.append(deepcopy(body))
            idx = len(seen_decisions) - 1
            if idx < len(actions):
                n, a = actions[idx]
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': f'call_c{idx}', 'function': {'name': n, 'arguments': json.dumps(a)}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '缓存验证完成。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            ])

        self.agent.request = fake_req
        self.t.run('验证缓存瘦身', 'human', {'rounds': 12, 'tools': 12}, validation=cmd)
        self.assertEqual(self.t.t['status'], '已完成')

        cached_read_log = [x for x in self.t.t['log'] if x.get('name') == 'read_file' and x.get('cached')][0]
        cached_val_log = [x for x in self.t.t['log'] if x.get('validation') and x.get('cached')][0]
        self.assertNotIn('line-001-', cached_read_log['output'])
        self.assertIn('[还有内容，请从第 6 行继续]', cached_read_log['output'])
        self.assertEqual(cached_read_log['cacheOfRound'], 1)
        self.assertNotIn('LONG_TEST_OUTPUT', cached_val_log['output'])
        self.assertIn('exitCode=0', cached_val_log['output'])
        self.assertEqual(cached_val_log['cacheOfRound'], 2)

        final_tools = [m for m in seen_decisions[-1]['messages'] if m['role'] == 'tool']
        self.assertNotIn('line-001-', final_tools[3]['content'])
        self.assertIn('第 1 轮已读', final_tools[3]['content'])
        self.assertNotIn('LONG_TEST_OUTPUT', final_tools[4]['content'])
        self.assertIn('第 2 轮已有结果', final_tools[4]['content'])

    def test_superseded_reads_unchanged_until_high_watermark(self):
        self.s['active']['ctx'] = 6000
        self.s['sampling'] = providers.sampling({'maxOutput': 512, 'reasoningEffort': 'off'})
        (self.root / 'core.py').write_text('def f():\n' + ('    # CORE_OLD_LINE\n' * 120) + '    return 1\n', encoding='utf8')
        (self.root / 'cli.py').write_text('def g():\n' + ('    # CLI_CURRENT_LINE\n' * 80) + '    return 2\n', encoding='utf8')
        cmd = 'python -B -c "print(\'OK\')"'
        real_run = self.agent.tools.run
        self.agent.tools.run = lambda name, args, mode, *r, **kw: '退出码 0\nLATEST_VALIDATION_OK\n' if name == 'terminal' else real_run(name, args, mode, *r, **kw)

        actions = [
            ('read_file', {'path': 'core.py'}),
            ('replace_text', {'path': 'core.py', 'old': 'return 1', 'new': 'return 99'}),
            ('read_file', {'path': 'cli.py'}),
            ('terminal', {'command': cmd}),
        ]
        seen_decisions = []

        def fake_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["fix","verify"]}'}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            seen_decisions.append(deepcopy(body))
            idx = len(seen_decisions) - 1
            if idx < len(actions):
                n, a = actions[idx]
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': f'call_p{idx}', 'function': {'name': n, 'arguments': json.dumps(a)}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '已完成。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            ])

        self.agent.request = fake_req
        self.t.run('裁剪已覆盖读取', 'human', {'rounds': 10, 'tools': 10}, validation=cmd)
        self.assertEqual(self.t.t['status'], '已完成')
        final_tools = [m for m in seen_decisions[-1]['messages'] if m['role'] == 'tool']
        self.assertIn('CORE_OLD_LINE', final_tools[0]['content'])
        self.assertEqual(len({body['messages'][0]['content'] for body in seen_decisions}), 1)
        with patch.object(self.t, '_estimate_task_messages_tokens', return_value=779):
            self.assertFalse(self.t._prune_observations('native', 1000))
        with patch.object(self.t, '_estimate_task_messages_tokens', return_value=780):
            self.assertTrue(self.t._prune_observations('native', 1000))
        self.assertIn('[Pruned · 第 1 轮已被后续编辑覆盖]', self.t.t['turns'][0]['results'][0]['content'])
        hits=json.loads(self.agent.tools.run('search_transcript',{'query':'CORE_OLD_LINE'},'human'))
        self.assertEqual(hits[0]['tool'],'read_file')
        original=self.agent.tools.run('read_transcript',dict(entry_id=hits[0]['entry_id'],start=2,lines=1),'human')
        self.assertIn('CORE_OLD_LINE',original)
        # Latest cli.py read & latest validation remain intact
        self.assertIn('CLI_CURRENT_LINE', final_tools[2]['content'])
        self.assertIn('LATEST_VALIDATION_OK', final_tools[3]['content'])

    def test_handoff_compaction_at_threshold_and_pause_resume_legacy_compat(self):
        # Use ctx=5000 so ~6 turns of ~1200 chars hit 78% of usable_input (~2400 tokens)
        self.s['active']['ctx'] = 5000
        self.s['sampling'] = providers.sampling({'maxOutput': 512, 'reasoningEffort': 'off'})
        for i in range(6):
            (self.root / f'mod_{i}.py').write_text(f'# mod {i}\n' + (f'VAL_{i} = {i}\n' * 130), encoding='utf8')
        cmd = 'python -B -m unittest'
        real_run = self.agent.tools.run
        self.agent.tools.run = lambda name, args, mode, *r, **kw: '退出码 1\nCoreTests ... ok\nCliTests ... FAIL\n' if name == 'terminal' else real_run(name, args, mode, *r, **kw)

        handoff_calls = []
        decision_bodies = []
        actions = [
            ('read_file', {'path': 'mod_0.py'}),
            ('write_file', {'path': 'mod_0.py', 'content': 'VAL_0 = 100\n'}),
            ('terminal', {'command': cmd}),
            ('read_file', {'path': 'mod_1.py'}),
            ('read_file', {'path': 'mod_2.py'}),
            ('read_file', {'path': 'mod_3.py'}),
            ('read_file', {'path': 'mod_4.py'}),
            ('read_file', {'path': 'mod_5.py'}),
        ]

        def fake_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["core","cli","verify"]}'}}]})
            if 'modifiedFiles' in props and 'summary' in props:
                self.assertFalse(body['cache_prompt'])
                handoff_calls.append(deepcopy(body))
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
                    'modifiedFiles': ['mod_0.py (updated VAL_0 = 100)'],
                    'latestValidation': f'{cmd} -> exit 1 (CoreTests ok; CliTests FAIL)',
                    'currentProgress': 'Core stage done; starting CLI files',
                    'nextSteps': ['Update CLI files and re-run validation'],
                    'avoidRepeat': ['Do not re-edit mod_0.py'],
                    'summary': 'mod_0.py updated; CoreTests ok, CliTests failing.',
                }, ensure_ascii=False)}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            decision_bodies.append(deepcopy(body))
            idx = len(decision_bodies) - 1
            if idx == 7:
                # Pause right after handoff has fired to test pause/restart/resume persistence
                self.t.control({'id': self.t.t['id'], 'op': 'pause'})
            if idx < len(actions):
                n, a = actions[idx]
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': f'call_h{idx}', 'function': {'name': n, 'arguments': json.dumps(a)}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '交接后继续完成。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            ])

        self.agent.request = fake_req
        self.t.run('长多轮触发交接摘要', 'human', {'rounds': 16, 'tools': 16}, validation=cmd)
        self.assertEqual(self.t.t['status'], '已暂停')
        self.assertTrue(handoff_calls, 'Expected structured handoff compaction to trigger')
        hs = self.t.t['handoffSummary']
        self.assertIsNotNone(hs)
        self.assertGreater(hs['throughTurn'], 0)
        self.assertIn('mod_0.py', json.dumps(hs, ensure_ascii=False))
        self.assertIn('exit 1', json.dumps(hs, ensure_ascii=False))

        # Simulate server restart via bind(), then resume
        self.t.bind()
        self.assertEqual(self.t.t['status'], '已暂停')
        self.assertEqual(self.t.t['handoffSummary'], hs)
        self.assertTrue(self.t.t['turns'])
        original=json.loads(real_run('search_transcript',dict(query='VAL_0 = 0'),'human'))[0]
        self.assertEqual(original['round'],1)
        self.assertEqual(original['tool'],'read_file')

        # Make validation pass on resume
        self.agent.tools.run = lambda name, args, mode, *r, **kw: '退出码 0\nOK\n' if name == 'terminal' else real_run(name, args, mode, *r, **kw)
        self.t.run('长多轮触发交接摘要', 'human', {'rounds': 16, 'tools': 16}, resume=True)
        self.assertEqual(self.t.t['status'], '已完成')
        # First resumed decision message must include handoff summary and Runtime status
        resumed_msgs = decision_bodies[-1]['messages']
        self.assertIn('Structured handoff summary', resumed_msgs[1]['content'])
        self.assertIn('mod_0.py', resumed_msgs[1]['content'])
        self.assertIn('Runtime status:', resumed_msgs[-1]['content'])
        restored=real_run('read_transcript',dict(entry_id=original['entry_id'],start=2,lines=1),'human')
        self.assertIn('VAL_0 = 0',restored)

        # Legacy task-*.json without 'turns' and 'handoffSummary' loads & backfills cleanly
        legacy_key = 'task-legacy-sess.json'
        self.s['sessionId'] = 'legacy-sess'
        self.db[legacy_key] = {
            'id': 'leg1',
            'sessionId': 'legacy-sess',
            'root': str(self.root),
            'prompt': 'legacy goal',
            'mode': 'human',
            'plan': ['step 1'],
            'done': 0,
            'notes': [],
            'log': [{'name': 'read_file', 'args': "{'path': 'mod_0.py'}", 'path': 'mod_0.py', 'output': 'VAL_0 = 100\n', 'round': 1}],
            'rounds': 1,
            'tools': 1,
            'tokens': 50,
            'seconds': 1.0,
            'pending': None,
            'errors': 0,
            'status': '已暂停',
            'limits': {'rounds': 8, 'tools': 8, 'seconds': 60, 'tokens': 10000},
        }
        self.t.bind()
        self.assertIsNone(self.t.t['handoffSummary'])
        self.assertEqual(len(self.t.t['turns']), 1)
        self.assertIn('VAL_0 = 100', self.t.build_task_messages('native')[2]['content'])

    def test_list_dir_permissions_sandbox_and_readonly_batch_vs_side_effect_rejection(self):
        sub = self.root / 'src'
        sub.mkdir()
        (sub / 'a.py').write_text('A = 1\n', encoding='utf8')
        (sub / 'b.py').write_text('B = 2\n', encoding='utf8')
        git_dir = self.root / '.git'
        git_dir.mkdir()
        (git_dir / 'config').write_text('secret', encoding='utf8')

        # 1) list_dir works in read & confirm modes, blocks off mode and sandbox escapes
        self.s['policy']['files'] = 'read'
        self.rt.files.policy['files'] = 'read'
        listing = self.agent.tools.run('list_dir', {'path': '', 'depth': 2}, 'human')
        self.assertIn('src/', listing)
        self.assertIn('src/a.py', listing)
        self.assertNotIn('.git', listing)

        for bad_path in ('../out', '.git', 'C:/Windows', 'src/a.py'):
            with self.assertRaises(ValueError):
                self.agent.tools.run('list_dir', {'path': bad_path}, 'human')

        self.s['policy']['files'] = 'off'
        self.rt.files.policy['files'] = 'off'
        with self.assertRaises(PermissionError):
            self.agent.tools.run('list_dir', {'path': ''}, 'human')

        self.s['policy']['files'] = 'confirm'
        self.rt.files.policy['files'] = 'confirm'

        # 2) Multi-tool read-only batch in native SSE executes all 3 and returns 3 matching tool messages
        seen_decisions = []
        batch_calls = [
            {'index': 0, 'id': 'call_ld', 'function': {'name': 'list_dir', 'arguments': '{"path":"src","depth":1}'}},
            {'index': 1, 'id': 'call_rf', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}},
            {'index': 2, 'id': 'call_sf', 'function': {'name': 'search_files', 'arguments': '{"name":"b.py","query":"B = 2"}'}},
        ]

        def batch_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["inspect","answer"]}'}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            seen_decisions.append(deepcopy(body))
            if len(seen_decisions) == 1:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': batch_calls}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '批量只读完成。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            ])

        self.agent.request = batch_req
        self.t.run('批量只读检查', 'human', {'rounds': 8, 'tools': 8})
        self.assertEqual(self.t.t['status'], '已完成')
        self.assertEqual(self.t.t['tools'], 3)
        tool_msgs = [m for m in seen_decisions[-1]['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in tool_msgs], ['call_ld', 'call_rf', 'call_sf'])
        self.assertIn('src/a.py', tool_msgs[0]['content'])
        self.assertIn('A = 1', tool_msgs[1]['content'])
        self.assertIn('src/b.py:1: B = 2', tool_msgs[2]['content'])

        # 2b) Missing file inside a read-only batch records error tool result for its tool_call_id without crashing
        self.t.t = None
        seen_err_batch = []

        def err_batch_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"steps":["inspect","answer"]}'}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"pass":true,"feedback":"ok"}'}}]})
            seen_err_batch.append(deepcopy(body))
            if len(seen_err_batch) == 1:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [
                        {'index': 0, 'id': 'call_ok', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}},
                        {'index': 1, 'id': 'call_missing', 'function': {'name': 'read_file', 'arguments': '{"path":"src/missing.py"}'}},
                    ]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '仅 src/a.py 存在。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            ])

        self.agent.request = err_batch_req
        self.t.run('批量读取含缺失文件', 'human', {'rounds': 8, 'tools': 8})
        self.assertEqual(self.t.t['status'], '已完成')
        err_tool_msgs = [m for m in seen_err_batch[-1]['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in err_tool_msgs], ['call_ok', 'call_missing'])
        self.assertIn('A = 1', err_tool_msgs[0]['content'])
        self.assertIn('read_file error', err_tool_msgs[1]['content'])

        # 3) Mixed or side-effect multi-tool calls (write_file / terminal / >6 read-only) rejected BEFORE execution
        for bad_batch in (
            [
                {'id': 'c1', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}},
                {'id': 'c2', 'function': {'name': 'write_file', 'arguments': '{"path":"src/c.py","content":"C=3"}'}},
            ],
            [
                {'id': 'c1', 'function': {'name': 'list_dir', 'arguments': '{}'}},
                {'id': 'c2', 'function': {'name': 'terminal', 'arguments': '{"command":"Get-Location"}'}},
            ],
            [
                {'id': f'c{i}', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}}
                for i in range(7)
            ],
        ):
            chunks = [
                {'choices': [{'delta': {'tool_calls': [{'index': i, **tc} for i, tc in enumerate(bad_batch)]}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
            ]
            with patch.object(self.agent.tools, 'run') as run_mock, patch.object(self.agent.tools, 'confirm') as conf_mock:
                self.agent.request = lambda p, b, t, c=chunks: sse_response(c)
                with self.assertRaises(ValueError):
                    self.agent.step('bad batch')
                run_mock.assert_not_called()
                conf_mock.assert_not_called()

    def test_pruned_or_compacted_read_invalidates_cache_hit_and_allows_reread(self):
        (self.root / 'src').mkdir(exist_ok=True)
        (self.root / 'src' / 'a.py').write_text('A = 1\n' * 80, encoding='utf8')
        self.s['active']['ctx'] = 100000
        seen = []

        def req_fn(path, body, timeout):
            seen.append(body)
            idx = len(seen)
            if idx == 1:
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'r1', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            if idx == 2:
                # Simulate Round 1 read_file observation getting pruned before Round 2 re-reads src/a.py
                self.t.t['turns'][0]['results'][0]['pruned'] = True
                self.t.t['turns'][0]['results'][0]['content'] = '[Pruned · 第 1 轮] read_file(src/a.py)'
                self.t.t['turns'][0]['results'][0]['summary'] = '[Pruned · 第 1 轮] read_file(src/a.py)'
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'r2', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            if idx == 3:
                # Round 3 still sees unpruned Round 2 -> cache hit allowed!
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'r3', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            if idx == 4:
                # Simulate Round 2 compacted into handoffSummary -> throughTurn past Round 2 -> must re-read real content!
                self.t.t['handoffSummary'] = {'throughTurn': len(self.t.t['turns']), 'summary': 'earlier reads compacted'}
                return sse_response([
                    {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'r4', 'function': {'name': 'read_file', 'arguments': '{"path":"src/a.py"}'}}]}}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
                ])
            return sse_response([
                {'choices': [{'delta': {'content': '已完成读取确认。'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            ])

        steps_iter = iter([{'steps': ['read']}, {'pass': True, 'feedback': 'ok'}])
        self.t.structured = lambda *a, **kw: next(steps_iter)
        self.agent.request = req_fn
        self.t.run('确认 src/a.py 后回答', 'human', {'rounds': 10, 'tools': 10})
        self.assertEqual(self.t.t['status'], '已完成')
        log = self.t.t['log']
        # Round 1: real read; Round 2: real re-read (Round 1 pruned); Round 3: cache hit; Round 4: real re-read (compacted)
        self.assertFalse(log[0].get('cached'))
        self.assertFalse(log[1].get('cached'))
        self.assertIn('A = 1', log[1]['output'])
        self.assertTrue(log[2].get('cached'))
        self.assertFalse(log[3].get('cached'))
        self.assertIn('A = 1', log[3]['output'])

    def test_git_tools_gated_by_policy_and_live_stream_token_rate(self):
        import orbit_stream
        self.s['policy']['git'] = False
        names_off = [f['function']['name'] for f in self.agent.functions()]
        self.assertNotIn('git_status', names_off)
        self.assertNotIn('git_diff', names_off)
        self.s['policy']['git'] = True
        names_on = [f['function']['name'] for f in self.agent.functions()]
        self.assertIn('git_status', names_on)
        self.assertIn('git_diff', names_on)

        # Batched multi-token SSE deltas (like draft-mtp): live stream estimates tokens from UTF-8 size, not chunk count
        rates = []
        big_batched = 'function example_batched_output_for_mtp_rate_test() { return 12345; } ' * 4
        ticks = iter([10.0, 10.0, 10.5, 10.5, 11.0, 11.0, 11.2, 11.2, 11.5])
        last_tick = [10.0]
        def fake_mono():
            v = next(ticks, last_tick[0] + 0.1)
            last_tick[0] = v
            return v
        with patch('orbit_stream.time.monotonic', side_effect=fake_mono):
            resp = sse_response([
                {'choices': [{'delta': {'reasoning_content': big_batched}}]},
                {'choices': [{'delta': {'reasoning_content': big_batched}}]},
                {'choices': [{'delta': {'content': 'ok'}}]},
                {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'timings': {'predicted_per_second': 91.2}},
            ])
            orbit_stream.collect(
                resp, lambda *a: None, lambda *a: None,
                on_metrics=lambda f, spd: rates.append(spd) if spd is not None else None,
            )
        # Mid-stream rate (~1s elapsed, >500 bytes -> ~170 est tokens / 1.0s >> 1 chunk/s)
        self.assertGreater(rates[0], 50.0)
        self.assertEqual(rates[-1], 91.2)


if __name__ == '__main__':
    unittest.main()
