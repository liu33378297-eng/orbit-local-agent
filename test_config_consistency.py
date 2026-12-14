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
import orbit_tools
import providers


def sse_bytes(events):
    raw = ''.join(f'data: {json.dumps(ev, ensure_ascii=False)}\n\n' for ev in events) + 'data: [DONE]\n\n'
    return io.BytesIO(raw.encode('utf8'))


def json_resp(obj):
    r = io.BytesIO(json.dumps(obj, ensure_ascii=False).encode('utf8'))
    r.headers = {'Content-Type': 'application/json'}
    return r


class ConfigConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg_main = {
            'external': True, 'engine': 'LM Studio', 'url': 'http://127.0.0.1:1234/v1',
            'model': 'main-model', 'ctx': 8192, 'keyEnv': '',
        }
        self.cfg_aux = {
            'external': True, 'engine': 'LM Studio', 'url': 'http://127.0.0.1:1234/v1',
            'model': 'aux-model', 'ctx': 8192, 'keyEnv': '',
        }
        self.cfg_fb = {
            'external': True, 'engine': 'LM Studio', 'url': 'http://127.0.0.1:1234/v1',
            'model': 'fb-model', 'ctx': 8192, 'keyEnv': '',
        }
        self.state = dict(
            busy=False, active=dict(self.cfg_main), requested=dict(self.cfg_main),
            capability='native', error='', prompt='', partial='', partialReasoning='',
            history=[], memory='', memories={'global': [], 'project': [], 'session': []},
            rules='', system='', summary='', compressed=0, exclude=[],
            workspace=str(self.root), sessionId='s1', projectId='p1',
            sampling=providers.sampling({}), presets={}, routes={}, winners={},
            prefs={}, lastInference=None, events=[], terminals={},
            policy={'files': 'confirm', 'shell': 'offline', 'reviewProfile': 'readonly',
                    'git': False, 'prompt': '', 'replacePrompt': False, 'domains': '', 'snapshot': ''},
            mcp=[], mcpServers={}, plugins=[], skillDirs={'global': [], 'project': []},
            skills=[], disabledSkills=[], manualSkills=[], contextView=[], usage={},
        )
        self.agent = orbit_agent.Agent(
            self.state, threading.RLock(), lambda: None, lambda *a: None,
            lambda k, d: deepcopy(d), lambda k, v: None,
        )
        self.agent.tools = orbit_tools.Tools(self.state, lambda: None, self.agent.complete, lambda ev: True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_plain_chat_and_route_preset_consistency(self):
        sent = []
        def fake_req(path, body, timeout=120):
            sent.append(deepcopy(body))
            return sse_bytes([{'choices': [{'delta': {'content': 'ok'}}]}])

        manual_samp = {'temperature': 0.7, 'auxTemperature': 0.5, 'topP': 0.9, 'topK': 25, 'minP': 0.06, 'repeatPenalty': 1.15, 'presencePenalty': 0.2, 'maxOutput': 512, 'reasoningEffort': 'medium'}
        preset_samp = providers.sampling({'temperature': 0.45, 'topP': 0.85, 'topK': 15, 'maxOutput': 256})

        with patch.object(manager, 'state', self.state), \
             patch.object(manager, 'agent', self.agent), \
             patch.object(manager, 'runtime', None), \
             patch.object(manager, 'request', fake_req), \
             patch.object(manager, 'load_for_task', Mock()), \
             patch.object(manager, 'persist', Mock()):
            # 1) No route -> uses manual sampling
            manager.work('send', dict(config=self.cfg_main, sampling=manual_samp, agent=False, chatTools=False, text='hi', mode='human'))
            self.assertEqual(sent[-1]['temperature'], 0.7)
            self.assertEqual(sent[-1]['top_p'], 0.9)
            self.assertEqual(sent[-1]['max_tokens'], 512)
            self.assertEqual(self.state['lastInference']['role'], 'chat')
            self.assertEqual(self.state['lastInference']['source'], '默认手动配置')
            self.assertEqual(self.state['lastInference']['effectiveParams']['temperature'], 0.7)

            # 2) routes.chat preset -> overrides manual sampling
            self.state['presets']['chat_p'] = dict(config=dict(self.cfg_aux), sampling=preset_samp)
            self.state['routes']['chat'] = 'chat_p'
            manager.work('send', dict(config=self.cfg_main, sampling=manual_samp, agent=False, chatTools=False, text='hi2', mode='human'))
            self.assertEqual(sent[-1]['temperature'], 0.45)
            self.assertEqual(sent[-1]['top_p'], 0.85)
            self.assertEqual(sent[-1]['max_tokens'], 256)
            self.assertEqual(self.state['lastInference']['source'], 'chat_p')
            self.assertEqual(self.state['lastInference']['effectiveParams']['temperature'], 0.45)

    def test_chat_tools_native_and_schema_fallback_consistency(self):
        sent = []
        def fake_req(path, body, timeout=120):
            sent.append(deepcopy(body))
            if 'tools' in body:
                # Trigger schema fallback when capability='native' returns 400
                from urllib.error import HTTPError
                raise HTTPError(path, 400, 'no native', {}, None)
            return json_resp({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"action":"answer","input":"done","body":""}'}}]})

        self.state['sampling'] = providers.sampling({'temperature': 0.6, 'topP': 0.92, 'topK': 22, 'minP': 0.04, 'repeatPenalty': 1.05, 'presencePenalty': 0.1})
        self.agent.request = fake_req
        ans = self.agent.chat_with_tools('test tools')
        self.assertEqual(ans, 'done')
        # Native attempt used user sampling
        self.assertEqual(sent[0]['temperature'], 0.6)
        self.assertEqual(sent[0]['top_p'], 0.92)
        # Schema fallback decision step ALSO preserved user sampling
        self.assertEqual(sent[1]['temperature'], 0.6)
        self.assertEqual(sent[1]['top_p'], 0.92)
        self.assertEqual(self.state['lastInference']['role'], 'chat_tools')
        self.assertEqual(self.state['lastInference']['effectiveParams']['temperature'], 0.6)

    def test_agent_send_and_resume_consistency(self):
        captured = []
        preset_samp = providers.sampling({'temperature': 0.8, 'topP': 0.95, 'maxOutput': 1024})
        self.state['presets']['agent_p'] = dict(config=dict(self.cfg_main), sampling=preset_samp)
        self.state['routes']['agent'] = 'agent_p'
        fake_rt = SimpleNamespace(tasks=SimpleNamespace(
            t=None,
            run=Mock(), check=lambda: None, refresh_progress=lambda: None,
        ))

        def capture_run(prompt, mode, budget, resumed=False, validation=''):
            captured.append((dict(self.state['sampling']), self.state['lastRoute'], resumed))

        fake_rt.tasks.run = capture_run
        with patch.object(manager, 'state', self.state), \
             patch.object(manager, 'agent', self.agent), \
             patch.object(manager, 'runtime', fake_rt), \
             patch.object(manager, 'load_for_task', Mock()), \
             patch.object(manager, 'persist', Mock()):
            manager.work('send', dict(config=self.cfg_main, sampling={'temperature': 0.1}, agent=True, text='go', mode='human', budget={}))
            fake_rt.tasks.t = {'id': 't1', 'prompt': 'do it', 'mode': 'human', 'status': '已暂停', 'pending': None, 'sessionId': 's1'}
            manager.work('resume', dict(id='t1', session='s1', config=self.cfg_main, sampling={'temperature': 0.1}, budget={}))
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0][0]['temperature'], 0.8)
        self.assertEqual(captured[1][0]['temperature'], 0.8)
        self.assertEqual(captured[0][1], 'agent_p')
        self.assertEqual(captured[1][1], 'agent_p')

    def test_summary_and_review_use_aux_temperature_and_record_last_inference(self):
        sent = []
        def fake_req(path, body, timeout=120):
            sent.append(deepcopy(body))
            props = (((body.get('response_format') or {}).get('json_schema') or {}).get('schema') or {}).get('properties') or {}
            if 'summary' in props:
                return json_resp({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"summary":"short"}'}}]})
            return json_resp({'choices': [{'finish_reason': 'stop', 'message': {'content': '{"verdict":"ALLOW","code":"ALLOW_POLICY","reason":"ok","suggestion":""}'}}]})

        self.state['sampling'] = providers.sampling({'temperature': 0.9, 'auxTemperature': 0.55})
        self.state['history'] = [{'role': 'user', 'content': 'u1'}, {'role': 'assistant', 'content': 'a1'}]
        self.agent.request = fake_req
        self.agent.compress()
        self.assertEqual(sent[-1]['temperature'], 0.55)
        self.assertEqual(self.state['lastInference']['role'], 'summary')
        self.assertEqual(self.state['lastInference']['effectiveParams']['temperature'], 0.55)

        dec = orbit_tools.review('Get-Date', 'review', self.agent.complete, ctx=8192, return_decision=True)
        self.assertTrue(dec.allowed)
        self.assertEqual(sent[-1]['temperature'], 0.55)
        self.assertEqual(self.state['lastInference']['role'], 'review')
        self.assertEqual(self.state['lastInference']['effectiveParams']['temperature'], 0.55)

    def test_fallback_applies_both_config_and_sampling(self):
        fb_samp = providers.sampling({'temperature': 0.35, 'topP': 0.88, 'maxOutput': 768})
        self.state['presets']['fb_p'] = dict(config=dict(self.cfg_fb), sampling=fb_samp)
        self.state['routes']['fallback'] = 'fb_p'
        self.state['sampling'] = providers.sampling({'temperature': 0.9})
        loaded = []

        def fake_load(cfg, force=False):
            if cfg['model'] == 'main-model':
                raise RuntimeError('primary down')
            loaded.append(dict(cfg))

        manager.route_guard.enabled = True
        manager.route_guard.switched = False
        manager.route_guard.aux = False
        with patch.object(manager, 'state', self.state), \
             patch.object(manager, 'load', fake_load):
            manager.load_for_task(dict(self.cfg_main))

        self.assertEqual(loaded[0]['model'], 'fb-model')
        self.assertEqual(self.state['sampling']['temperature'], 0.35)
        self.assertEqual(self.state['sampling']['topP'], 0.88)
        self.assertEqual(self.state['lastRoute'], '备用 · fb_p')

    def test_save_sampling_persists_prefs(self):
        persisted = {}
        with patch.object(manager, 'state', self.state), \
             patch.object(manager, 'persist', lambda k, v: persisted.update({k: v})):
            manager.work('saveSampling', dict(
                config=self.cfg_main,
                other='Vulkan',
                sampling={'temperature': 0.85, 'auxTemperature': 0.45, 'maxOutput': 0},
            ))
        self.assertEqual(self.state['sampling']['temperature'], 0.85)
        self.assertEqual(self.state['sampling']['auxTemperature'], 0.45)
        self.assertEqual(self.state['sampling']['maxOutput'], 0)
        self.assertEqual(persisted['prefs.json']['sampling']['temperature'], 0.85)


if __name__ == '__main__':
    unittest.main()
