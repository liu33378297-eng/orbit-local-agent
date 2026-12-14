import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import orbit_context
import orbit_tools
import projects
import providers
from orbit_agent import Agent
from orbit_runtime import Runtime


def json_response(obj):
    r = io.BytesIO(json.dumps(obj, ensure_ascii=False).encode('utf8'))
    r.headers = {'Content-Type': 'application/json'}
    return r


class InlineTimelineBackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(setattr, orbit_tools, 'WORK', orbit_tools.WORK)
        orbit_tools.WORK = self.root
        (self.root / 'hello.txt').write_text('hello timeline\n', encoding='utf8')
        self.db = {}
        self.read = lambda k, d: deepcopy(self.db.get(k, d))
        self.save = lambda k, v: self.db.update({k: deepcopy(v)})
        self.s = dict(
            history=[],
            memory='',
            workspace=str(self.root),
            active=dict(ctx=16384, external=True, model='local'),
            capability='native',
            sessionId='tl-sess',
            projectId='tl-proj',
            sampling=providers.sampling({'maxOutput': 1024, 'reasoningEffort': 'off'}),
            policy=dict(files='confirm', shell='host', git=False, prompt='', replacePrompt=False, domains='', snapshot=''),
            summary='',
            compressed=0,
            exclude=[],
            rules='',
            system='',
            usage={},
        )
        self.lib = SimpleNamespace(p={'id': 'tl-proj', 'policy': dict(self.s['policy'])}, flush=lambda: None)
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

    def test_completed_task_persists_task_trace_and_context_excludes_it(self):
        def fake_req(path, body, timeout):
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'steps' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'steps': ['Read hello.txt', 'Answer']})}}]})
            if 'pass' in props:
                return json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'pass': True, 'feedback': 'ok'})}}]})
            has_tool_result = any(m.get('role') == 'tool' for m in body.get('messages', []))
            if not has_tool_result:
                return json_response({'choices': [{'finish_reason': 'tool_calls', 'message': {
                    'content': '',
                    'reasoning_content': 'Inspect hello.txt first.',
                    'tool_calls': [{'id': 'tc1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': 'hello.txt', 'start': 1, 'lines': 20})}}],
                }}]})
            return json_response({'choices': [{'finish_reason': 'stop', 'message': {
                'content': 'File contains: hello timeline',
                'reasoning_content': 'Done inspecting.',
            }}]})

        self.agent.request = fake_req
        self.rt.tasks.run('Inspect hello.txt and report its contents', 'human', {'rounds': 6, 'tools': 6, 'tokens': 16000})

        self.assertEqual(self.s['task']['status'], '已完成')
        self.assertEqual(len(self.s['history']), 2)
        asst = self.s['history'][1]
        self.assertEqual(asst['role'], 'assistant')
        self.assertIn('taskTrace', asst)
        trace = asst['taskTrace']
        self.assertEqual(trace['taskId'], self.s['task']['id'])
        self.assertEqual(trace['status'], '已完成')
        self.assertEqual(trace['tools'], 1)
        self.assertGreaterEqual(len(trace['turns']), 1)
        self.assertEqual(trace['turns'][0]['results'][0]['name'], 'read_file')
        self.assertEqual(self.db['history.json'][1]['taskTrace']['taskId'], trace['taskId'])

        # Normal chat commit must NOT attach stale taskTrace from self.tasks.t
        self.agent.commit('plain follow-up', 'plain answer')
        self.assertEqual(len(self.s['history']), 4)
        self.assertNotIn('taskTrace', self.s['history'][3])

        # Context.context() must strictly strip taskTrace and reasoning before sending to LLM
        ctx_msgs = self.agent.context('next turn')
        self.assertGreaterEqual(len(ctx_msgs), 5)
        for m in ctx_msgs:
            self.assertNotIn('taskTrace', m)
            self.assertNotIn('reasoning', m)
            self.assertTrue(set(m.keys()).issubset({'role', 'content'}))

    def test_projects_preserve_task_trace_and_expose_session_task_meta(self):
        db = {}
        state = dict(
            history=[],
            memory='',
            prefs={},
            active={},
            exclude=[],
            compressed=0,
            summary='',
        )
        read = lambda k, d: deepcopy(db.get(k, d))
        save = lambda k, v: db.update({k: deepcopy(v)})
        lib = projects.Library(state, read, save)
        sid = state['sessionId']
        # Save a paused task snapshot with 0 history turns
        save('task-' + sid + '.json', dict(
            id='t-paused-1',
            sessionId=sid,
            root=lib.p['folder'],
            status='已暂停',
            rounds=14,
        ))
        # Also save a mismatched sessionId task to confirm isolation
        sess2 = projects.thread('Second')
        lib.p['sessions'][sess2['id']] = sess2
        save('task-' + sess2['id'] + '.json', dict(
            id='t-wrong',
            sessionId='someone-else',
            root=lib.p['folder'],
            status='已暂停',
            rounds=99,
        ))
        lib.index()
        by_id = {x['id']: x for x in state['sessions']}
        self.assertEqual(by_id[sid]['turns'], 0)
        self.assertEqual(by_id[sid]['taskStatus'], '已暂停')
        self.assertEqual(by_id[sid]['taskRounds'], 14)
        self.assertNotIn('taskStatus', by_id[sess2['id']])

        # validate_messages preserves taskTrace
        rows = [
            dict(role='user', content='do work'),
            dict(role='assistant', content='done', taskTrace=dict(taskId='t1', status='已完成', turns=[])),
        ]
        validated = projects.validate_messages(rows)
        self.assertEqual(validated[1]['taskTrace']['taskId'], 't1')


if __name__ == '__main__':
    unittest.main()
