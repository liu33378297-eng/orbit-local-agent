"""Local LM Studio /api/v1/chat protocol bridge for MCP rerankers (e.g. smartsearch)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
from urllib.error import HTTPError
import providers


def _extract_input_text(raw_input):
    if isinstance(raw_input, str):
        return raw_input
    if isinstance(raw_input, list):
        parts = []
        for item in raw_input:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
        return '\n'.join(p for p in parts if p)
    return ''


def translate_chat_request(req_body, active_cfg, sampling=None):
    if not isinstance(req_body, dict):
        raise ValueError('请求体必须是 JSON 对象')
    input_text = _extract_input_text(req_body.get('input', ''))
    if not input_text.strip():
        raise ValueError('请求缺少 input 文本')
    system_prompt = req_body.get('system_prompt', '')
    if not isinstance(system_prompt, str):
        system_prompt = ''
    messages = []
    if system_prompt.strip():
        messages.append(dict(role='system', content=system_prompt.strip()))
    messages.append(dict(role='user', content=input_text))

    try:
        max_tokens = int(req_body.get('max_output_tokens') or 768)
    except (TypeError, ValueError):
        max_tokens = 768
    max_tokens = max(64, min(4096, max_tokens))

    try:
        temperature = float(req_body.get('temperature', 0.2))
    except (TypeError, ValueError):
        temperature = 0.2
    temperature = max(0.0, min(2.0, temperature))

    payload = dict(
        model='local',
        messages=messages,
        stream=False,
        cache_prompt=False,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    if 'top_p' in req_body:
        try:
            top_p = float(req_body['top_p'])
            if 0.0 < top_p <= 1.0:
                payload['top_p'] = top_p
        except (TypeError, ValueError):
            pass
    if not (active_cfg or {}).get('external') and 'top_k' in req_body:
        try:
            payload['top_k'] = max(0, min(500, int(req_body['top_k'])))
        except (TypeError, ValueError):
            pass

    disable_thinking = str(req_body.get('reasoning', 'off')).strip().lower() in ('off', 'false', '0', 'none', '')
    providers.apply_thinking_params(payload, active_cfg, sampling or {}, max_tokens, disable_thinking=disable_thinking)
    return payload


def translate_chat_response(result):
    if not isinstance(result, dict):
        raise ValueError('后端返回格式无效')
    choices = result.get('choices') or []
    msg = (choices[0].get('message') or {}) if choices and isinstance(choices[0], dict) else {}
    content = msg.get('content')
    if not isinstance(content, str) or not content.strip():
        raise ValueError('模型未返回有效排序内容')
    return dict(
        model_instance_id='orbit-local',
        output=[dict(type='message', content=content.strip())],
    )


class _BridgeServer(ThreadingHTTPServer):
    allow_reuse_address = (os.name != 'nt')


class RerankBridge:
    """Loopback HTTP server translating /api/v1/chat to Orbit's active /v1/chat/completions."""

    def __init__(self, get_active_fn):
        self._get_active = get_active_fn
        self._infer_lock = threading.Lock()
        self._server = None
        self._thread = None
        self.port = None
        self.base_url = ''

    def start(self):
        if self._server is not None:
            return self.base_url
        bridge = self

        class BridgeHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply_json(self, code, obj):
                body = json.dumps(obj, ensure_ascii=False).encode('utf8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                path = self.path.split('?', 1)[0]
                if path != '/api/v1/chat':
                    self._reply_json(404, {'error': 'Not found'})
                    return
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    if not 0 < length <= 2 * 1024 * 1024:
                        raise ValueError('Invalid Content-Length')
                    req_body = json.loads(self.rfile.read(length).decode('utf8'))
                except Exception as exc:
                    self._reply_json(400, {'error': f'Invalid JSON body: {exc}'})
                    return

                active_cfg, sampling, complete_fn = bridge._get_active()
                if not active_cfg or not callable(complete_fn):
                    self._reply_json(503, {'error': 'Orbit 当前未加载活跃模型'})
                    return
                try:
                    payload = translate_chat_request(req_body, active_cfg, sampling)
                except ValueError as exc:
                    self._reply_json(400, {'error': str(exc)})
                    return

                try:
                    with bridge._infer_lock:
                        active_now, sampling_now, complete_now = bridge._get_active()
                        if not active_now or not callable(complete_now):
                            self._reply_json(503, {'error': 'Orbit 当前未加载活跃模型'})
                            return
                        if active_now != active_cfg:
                            payload = translate_chat_request(req_body, active_now, sampling_now)
                        raw_res = complete_now(payload, timeout=28)
                    out = translate_chat_response(raw_res)
                    self._reply_json(200, out)
                except HTTPError as exc:
                    msg = exc.read(400).decode('utf8', 'replace') if hasattr(exc, 'read') else str(exc)
                    self._reply_json(502, {'error': msg})
                except Exception as exc:
                    self._reply_json(503, {'error': str(exc)[:300]})

        self._server = _BridgeServer(('127.0.0.1', 0), BridgeHandler)
        self.port = self._server.server_address[1]
        self.base_url = f'http://127.0.0.1:{self.port}'
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self):
        srv = self._server
        self._server = None
        self._thread = None
        self.port = None
        self.base_url = ''
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
