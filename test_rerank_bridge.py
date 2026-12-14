import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import manager
import orbit_mcp
import orbit_rerank


class RerankBridgeTests(unittest.TestCase):
    def test_translate_request_and_response(self):
        local_cfg = {'external': False, 'engine': 'ROCm 2.86.1', 'model': 'qwen4.gguf', 'ctx': 60000}
        req_body = {
            'model': 'local',
            'system_prompt': 'Score search candidates.',
            'input': 'Search query:\nlatest news',
            'reasoning': 'off',
            'temperature': 0.6,
            'top_p': 0.95,
            'top_k': 20,
            'max_output_tokens': 768,
            'store': False,
        }
        payload = orbit_rerank.translate_chat_request(req_body, local_cfg, {})
        self.assertEqual(payload['messages'][0], {'role': 'system', 'content': 'Score search candidates.'})
        self.assertEqual(payload['messages'][1], {'role': 'user', 'content': 'Search query:\nlatest news'})
        self.assertEqual(payload['max_tokens'], 768)
        self.assertEqual(payload['top_k'], 20)
        self.assertEqual(payload['chat_template_kwargs'], {'enable_thinking': False})
        self.assertEqual(payload['reasoning_budget'], 0)
        self.assertFalse(payload['stream'])

        ext_cfg = {'external': True, 'engine': 'OpenAI Compatible', 'model': 'gpt-demo', 'ctx': 32768}
        ext_payload = orbit_rerank.translate_chat_request(req_body, ext_cfg, {})
        self.assertNotIn('top_k', ext_payload)
        self.assertNotIn('chat_template_kwargs', ext_payload)

        out = orbit_rerank.translate_chat_response({
            'choices': [{'message': {'content': '{"results":[{"id":"c0001","score":0.92}]}'}}]
        })
        self.assertEqual(out['output'][0]['type'], 'message')
        self.assertIn('c0001', out['output'][0]['content'])

    def test_bridge_http_and_dynamic_model_switching(self):
        active_holder = {'cfg': None, 'calls': []}

        def get_active():
            if not active_holder['cfg']:
                return None, {}, None
            cfg = dict(active_holder['cfg'])
            def complete(payload, timeout=28):
                active_holder['calls'].append((cfg['model'], payload))
                return {'choices': [{'message': {'content': json.dumps({
                    'results': [{'id': 'c0001', 'score': 0.91}]
                })}}]}
            return cfg, {}, complete

        bridge = orbit_rerank.RerankBridge(get_active)
        base_url = bridge.start()
        self.addCleanup(bridge.stop)

        def post_chat(body):
            req = Request(
                base_url + '/api/v1/chat',
                data=json.dumps(body).encode('utf8'),
                headers={'Content-Type': 'application/json'},
            )
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode('utf8'))

        # 1) No active model -> 503
        with self.assertRaises(HTTPError) as ctx:
            post_chat({'model': 'local', 'input': 'test'})
        self.assertEqual(ctx.exception.code, 503)

        # 2) Load model A -> works
        active_holder['cfg'] = {'external': False, 'model': 'model-A.gguf', 'ctx': 32768}
        code, data = post_chat({'model': 'local', 'system_prompt': 'rank', 'input': 'q1', 'reasoning': 'off'})
        self.assertEqual(code, 200)
        self.assertEqual(data['output'][0]['type'], 'message')
        self.assertIn('c0001', data['output'][0]['content'])

        # 3) Switch to model B without restarting bridge or changing URL -> routes to B dynamically
        active_holder['cfg'] = {'external': True, 'engine': 'LM Studio', 'model': 'model-B', 'ctx': 32768}
        code2, data2 = post_chat({'model': 'local', 'input': 'q2'})
        self.assertEqual(code2, 200)
        self.assertEqual([m for m, _ in active_holder['calls']], ['model-A.gguf', 'model-B'])

    def test_mcp_smartsearch_env_injection_and_config(self):
        smart_entry = {
            'transport': 'stdio',
            'enabled': True,
            'command': sys.executable,
            'args': ['-m', 'smart_search_mcp'],
            'env': {'SMART_SEARCH_RANKING_MODE': 'local_llm'},
        }
        other_entry = {
            'transport': 'stdio',
            'enabled': True,
            'command': sys.executable,
            'args': ['index.js'],
            'env': {},
        }
        self.assertTrue(orbit_mcp.is_smartsearch_server('smartsearch', smart_entry))
        self.assertFalse(orbit_mcp.is_smartsearch_server('markfetch', other_entry))

        with patch.object(manager.rerank_bridge, 'base_url', 'http://127.0.0.1:54321'):
            injected = manager._mcp_extra_env('smartsearch', smart_entry)
            self.assertEqual(injected['SMART_SEARCH_LOCAL_LLM_ENABLED'], 'true')
            self.assertEqual(injected['SMART_SEARCH_LOCAL_LLM_BASE_URL'], 'http://127.0.0.1:54321')
            self.assertEqual(injected['SMART_SEARCH_LOCAL_LLM_MODEL'], 'local')
            self.assertIsNone(manager._mcp_extra_env('markfetch', other_entry))

            env_map, _ = orbit_mcp.child_environment(smart_entry, extra_env=injected)
            self.assertEqual(env_map['SMART_SEARCH_RANKING_MODE'], 'local_llm')
            self.assertEqual(env_map['SMART_SEARCH_LOCAL_LLM_BASE_URL'], 'http://127.0.0.1:54321')

        # Verify workspace mcp.json is configured for local_llm
        cfg = json.loads((Path(__file__).resolve().parent / 'mcp.json').read_text('utf-8-sig'))
        self.assertEqual(cfg['mcpServers']['smartsearch']['env']['SMART_SEARCH_RANKING_MODE'], 'local_llm')


if __name__ == '__main__':
    unittest.main()
