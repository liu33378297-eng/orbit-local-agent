"""Tests for externalTask banner state in manager.py and orbit_worker.py CLI bridge."""
from http.server import ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

import manager as m
import orbit_worker


class WorkerTests(unittest.TestCase):
    def test_delegation_lifecycle_and_worker_cli(self):
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1', 0), m.Handler) as server:
            root = Path(folder)
            shutil.copyfile(m.BASE / 'index.html', root / 'index.html')
            origin = f'http://127.0.0.1:{server.server_port}'
            cfg = {'external': True, 'engine': 'OpenAI Compatible', 'url': 'http://127.0.0.1:1/v1', 'model': 'mock', 'keyEnv': '', 'ctx': 8192}
            state = dict(
                m.state,
                active=cfg,
                models={},
                engines=[],
                results=[],
                events=[],
                history=[],
                profiles={},
                winners={},
                externalTask=None,
                busy=False,
                error='',
                capability='native',
            )

            class FakeTasks:
                t = None

                def run(self, prompt, mode, budget, resume=False, validation=''):
                    self.t = {
                        'id': 'task1234',
                        'sessionId': state['sessionId'],
                        'prompt': prompt or (self.t or {}).get('prompt', ''),
                        'status': '已完成',
                        'mode': mode,
                        'limits': dict(budget),
                        'reason': '验收通过',
                        'rounds': 1,
                        'tools': 1,
                        'errors': 0,
                        'verifyErrors': 0,
                        'tokens': 42,
                        'seconds': 0.5,
                        'proof': [],
                        'pending': None,
                        'liveProgress': {'stageCode': 'finished', 'stage': '已完成', 'stageSeconds': 0.5},
                        'plan': ['step 1'],
                        'log': [{'name': 'read_file', 'args': "{'path': 'README.md'}", 'output': 'ok'}],
                    }
                    state['task'] = self.t
                    state['taskProgress'] = self.t['liveProgress']
                    state['history'].extend([
                        {'role': 'user', 'content': prompt},
                        {'role': 'assistant', 'content': '完成检查'},
                    ])
                    state['events'].append({
                        'name': 'read_file',
                        'status': '已完成',
                        'mode': '工作区',
                        'durationMs': 5,
                        'args': {'path': 'README.md'},
                        'output': 'ok',
                    })

            fake_runtime = type('FakeRuntime', (), {'tasks': FakeTasks()})()
            with patch.multiple(m, BASE=root, DATA=root, ORIGIN=origin, state=state, runtime=fake_runtime,
                                load_for_task=lambda c: None, probe=lambda: None):
                library = m.projects.Library(state, m.read, m.save)
                with patch.object(m, 'library', library):
                    worker = Thread(target=server.serve_forever, daemon=True)
                    worker.start()
                    try:
                        out = StringIO()
                        with patch('sys.stdout', out):
                            orbit_worker.main([
                                '--url', origin,
                                'run',
                                '--title', '检查 README',
                                '--prompt', '读取 README.md 并汇总要点',
                                '--mode', 'review',
                                '--no-connect-mcp',
                            ])
                        report = json.loads(out.getvalue())
                        self.assertEqual(report['sessionTitle'], '检查 README')
                        self.assertEqual(report['task']['status'], '已完成')
                        self.assertEqual(report['assistantReply']['content'], '完成检查')
                        self.assertEqual(report['externalTask']['source'], 'Antigravity')
                        self.assertEqual(report['externalTask']['title'], '检查 README')
                        self.assertEqual(report['externalTask']['status'], '已完成')
                        self.assertEqual(report['taskProgress']['stageCode'], 'finished')
                        self.assertEqual(report['task']['liveProgress']['stage'], '已完成')
                        self.assertEqual(len(report['events']), 1)

                        # status command also exposes taskProgress
                        status_out = StringIO()
                        with patch('sys.stdout', status_out):
                            orbit_worker.main(['--url', origin, 'status'])
                        status_payload = json.loads(status_out.getvalue())
                        self.assertEqual(status_payload['taskProgress']['stageCode'], 'finished')

                        # Manual dismissExternal clears the banner state
                        client = orbit_worker.OrbitClient(origin)
                        client.post('dismissExternal', {'session': state['sessionId']})
                        self.assertIsNone(client.state().get('externalTask'))

                        # Re-trigger delegation then verify a plain manual send clears externalTask
                        client.post('send', {
                            'session': state['sessionId'],
                            'agent': True,
                            'mode': 'review',
                            'text': 'delegated',
                            'config': cfg,
                            'sampling': state['sampling'],
                            'delegation': {'source': 'Antigravity', 'title': '托管'},
                        })
                        for _ in range(40):
                            if not client.state().get('busy'):
                                break
                            time.sleep(0.05)
                        self.assertEqual(client.state()['externalTask']['title'], '托管')

                        client.post('send', {
                            'session': state['sessionId'],
                            'agent': True,
                            'mode': 'human',
                            'text': 'manual',
                            'config': cfg,
                            'sampling': state['sampling'],
                        })
                        for _ in range(40):
                            if not client.state().get('busy'):
                                break
                            time.sleep(0.05)
                        self.assertIsNone(client.state().get('externalTask'))

                        # Default run WITHOUT budget flags dispatches unlimited ({0,0,0,0})
                        unlim_out = StringIO()
                        with patch('sys.stdout', unlim_out):
                            orbit_worker.main([
                                '--url', origin,
                                'run',
                                '--prompt', '默认放行预算验证',
                                '--mode', 'review',
                                '--no-connect-mcp',
                            ])
                        unlim_report = json.loads(unlim_out.getvalue())
                        self.assertEqual(unlim_report['task']['status'], '已完成')
                        self.assertEqual(client.state()['task']['limits'], {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0})

                        # Default resume WITHOUT budget flags also dispatches unlimited ({0,0,0,0})
                        state['task']['status'] = '已暂停'
                        res_out = StringIO()
                        with patch('sys.stdout', res_out):
                            orbit_worker.main([
                                '--url', origin,
                                'resume',
                            ])
                        res_report = json.loads(res_out.getvalue())
                        self.assertEqual(res_report['task']['status'], '已完成')
                        self.assertEqual(client.state()['task']['limits'], {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0})

                        # Explicit partial caps: --rounds 30 --tokens 100000 -> others stay 0
                        part_out = StringIO()
                        with patch('sys.stdout', part_out):
                            orbit_worker.main([
                                '--url', origin,
                                'run',
                                '--rounds', '30',
                                '--tokens', '100000',
                                '--prompt', '部分显式预算',
                                '--mode', 'review',
                                '--no-connect-mcp',
                            ])
                        self.assertEqual(client.state()['task']['limits'], {'rounds': 30, 'tools': 0, 'seconds': 0, 'tokens': 100000})

                        # --finite enforces finite default limits (16/12/600/48000)
                        fin_out = StringIO()
                        with patch('sys.stdout', fin_out):
                            orbit_worker.main([
                                '--url', origin,
                                'run',
                                '--finite',
                                '--prompt', '有限预算模式',
                                '--mode', 'review',
                                '--no-connect-mcp',
                            ])
                        self.assertEqual(client.state()['task']['limits'], {'rounds': 16, 'tools': 12, 'seconds': 600, 'tokens': 48000})
                    finally:
                        server.shutdown()
                        worker.join()


if __name__ == '__main__':
    unittest.main()
