import base64
import hashlib
import http.server
import json
import os
import re
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHROME_CANDIDATES = [
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
]


class MinimalCDP:
    """Tiny RFC-6455 WebSocket + CDP JSON-RPC client using stdlib only."""

    def __init__(self, ws_url):
        m = re.match(r'^ws://([^/:]+):(\d+)(/.*)$', ws_url)
        if not m:
            raise RuntimeError(f'Unsupported WS URL: {ws_url}')
        host, port, path = m.group(1), int(m.group(2)), m.group(3)
        self.sock = socket.create_connection((host, port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        req = (
            f'GET {path} HTTP/1.1\r\n'
            f'Host: {host}:{port}\r\n'
            f'Upgrade: websocket\r\n'
            f'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            f'Sec-WebSocket-Version: 13\r\n\r\n'
        )
        self.sock.sendall(req.encode('ascii'))
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError('WebSocket handshake failed')
            buf += chunk
        self._buf = buf.split(b'\r\n\r\n', 1)[1]
        self._seq = 0
        self.events = []

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError('WebSocket closed')
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _recv_frame(self):
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack('!H', self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise RuntimeError('WebSocket close frame')
            if opcode == 0x9:
                # Ping -> Pong
                self._send_raw(0xA, payload)
                continue
            if opcode in (0x1, 0x2, 0x0):
                return payload.decode('utf8')

    def _send_raw(self, opcode, data_bytes):
        mask = os.urandom(4)
        n = len(data_bytes)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack('!H', n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack('!Q', n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data_bytes))
        self.sock.sendall(bytes(hdr) + masked)

    def call(self, method, params=None):
        self._seq += 1
        cid = self._seq
        msg = json.dumps({'id': cid, 'method': method, 'params': params or {}})
        self._send_raw(0x1, msg.encode('utf8'))
        while True:
            raw = self._recv_frame()
            obj = json.loads(raw)
            if obj.get('id') == cid:
                if 'error' in obj:
                    raise RuntimeError(f'CDP error in {method}: {obj["error"]}')
                return obj.get('result', {})
            self.events.append(obj)

    def eval_js(self, expr):
        res = self.call('Runtime.evaluate', {
            'expression': expr,
            'returnByValue': True,
            'awaitPromise': True,
        })
        if 'exceptionDetails' in res:
            raise RuntimeError(f'JS exception: {res["exceptionDetails"]}')
        return res.get('result', {}).get('value')


def make_base_state():
    long_prompt = '\n'.join([
        '# TASK-ORBIT-INLINE-TIMELINE-CHECK',
        'Line 2: Please inspect workspace files and verify unit tests.',
        'Line 3: Ensure dark and light theme contrast is clean.',
        'Line 4: Check inline pause recovery card and poll preservation.',
        'Line 5: Verify no horizontal overflow at 960x520 or 1280x720.',
        'Line 6: Report exact verified counts and line numbers.',
        'Line 7: Extra details pushing prompt past 6 lines and 320 chars ' + ('X' * 180),
    ])
    return {
        'models': {'demo-model': {'name': 'Demo Qwen3 35B', 'ctx': 32768, 'layers': 32}},
        'engines': ['llama.cpp'],
        'default': 'demo-model',
        'active': {'model': 'demo-model', 'engine': 'llama.cpp', 'ctx': 32768, 'external': True},
        'busy': False,
        'history': [],
        'prompt': '',
        'partial': '',
        'partialReasoning': '',
        'results': [],
        'error': '',
        'exclude': [],
        'compressed': 0,
        'summary': '',
        'memory': '',
        'memories': {'global': [], 'project': [], 'session': []},
        'memoryCandidates': [],
        'memoryConflicts': [],
        'unassignedCounts': {'candidates': 0, 'conflicts': 0},
        'skills': [],
        'skillsInvalid': [],
        'skillDirs': {'global': [], 'project': []},
        'manualSkills': [],
        'plugins': [],
        'pluginsInvalid': [],
        'mcp': [],
        'mcpServers': [],
        'presets': {},
        'stalePresets': [],
        'routes': {},
        'backends': {},
        'projects': [{'id': 'p1', 'name': 'Demo', 'folder': str(ROOT)}],
        'projectId': 'p1',
        'sessions': [
            {'id': 's1', 'name': 'Inline Timeline Session', 'archived': False, 'turns': 0, 'updated': 1765600000, 'taskStatus': '已暂停', 'taskRounds': 14},
        ],
        'sessionId': 's1',
        'sessionTitle': 'Inline Timeline Session',
        'workspace': str(ROOT),
        'policy': {'files': 'confirm', 'shell': 'host', 'git': False, 'prompt': '', 'replacePrompt': False, 'domains': '', 'snapshot': ''},
        'sampling': {'maxOutput': 1536, 'reasoningEffort': ''},
        'prefs': {},
        'useRules': True,
        'rules': '',
        'system': '',
        'events': [],
        'terminals': {},
        'shellHistory': {},
        'undoCount': 0,
        'toolStream': '',
        'pending': None,
        'sensors': {},
        'usage': {},
        'contextView': [],
        'skillTrace': [],
        'memoryTrace': {},
        'taskProgress': None,
        'task': {
            'id': 'task-paused-1',
            'sessionId': 's1',
            'status': '已暂停',
            'mode': 'human',
            'prompt': long_prompt,
            'notes': ['补充重点查看 scrollTop'],
            'reason': 'Token 预算耗尽（剩余 120 tokens）',
            'limits': {'rounds': 16, 'tools': 12, 'seconds': 600, 'tokens': 48000},
            'rounds': 14,
            'tools': 4,
            'tokens': 47880,
            'seconds': 35.4,
            'estimated': True,
            'plan': ['定位文件', '修复并验证'],
            'done': 1,
            'pending': {'name': 'terminal', 'args': {'command': 'python -m unittest'}},
            'handoffSummary': {
                'currentProgress': '已完成初步排查',
                'modifiedFiles': ['ui.js'],
                'latestValidation': 'exitCode 1 (1 failed)',
                'nextSteps': ['修复边界并重跑测试'],
                'avoidRepeat': ['不要重读完整 ui.js'],
                'summary': '已定位问题，待继续验证',
            },
            'reasoningSteps': [
                {'round': 1, 'action': 'read_file', 'reasoning': 'First inspect ui.js lines.\n' + ('detail ' * 40)},
                {'round': 2, 'action': 'terminal', 'reasoning': 'Run unit test to observe failure.'},
            ],
            'turns': [
                {
                    'round': 1,
                    'mode': 'native',
                    'assistant': {'content': '', 'tool_calls': [
                        {'id': 'c1', 'function': {'name': 'read_file', 'arguments': '{"path":"ui.js","start":1,"lines":80}'}},
                        {'id': 'c2', 'function': {'name': 'read_file', 'arguments': '{"path":"ui.js","start":1,"lines":80}'}},
                    ]},
                    'results': [
                        {'tool_call_id': 'c1', 'name': 'read_file', 'path': 'ui.js', 'start': 1, 'lines': 80, 'cached': False, 'isError': False, 'content': '\n'.join(f'line {i}: sample code content' for i in range(1, 50))},
                        {'tool_call_id': 'c2', 'name': 'read_file', 'path': 'ui.js', 'start': 1, 'lines': 80, 'cached': True, 'isError': False, 'content': '[读取缓存命中]'},
                    ],
                },
                {
                    'round': 2,
                    'mode': 'native',
                    'assistant': {'content': '', 'tool_calls': [
                        {'id': 'c3', 'function': {'name': 'terminal', 'arguments': '{"command":"python -m unittest test_ui"}'}},
                        {'id': 'c4', 'function': {'name': 'write_file', 'arguments': '{"path":"bad.txt"}'}},
                    ]},
                    'results': [
                        {'tool_call_id': 'c3', 'name': 'terminal', 'args': {'command': 'python -m unittest test_ui'}, 'exitCode': 1, 'isError': False, 'content': '退出码 1\nAssertionError on line 12'},
                        {'tool_call_id': 'c4', 'name': 'write_file', 'path': 'bad.txt', 'isError': True, 'error': True, 'content': '人工拒绝写入 bad.txt'},
                    ],
                },
            ],
            'log': [],
        },
    }


def main():
    chrome = next((p for p in CHROME_CANDIDATES if Path(p).is_file()), None)
    if not chrome:
        raise RuntimeError('Chrome or Edge executable not found')

    state_lock = threading.Lock()
    state_holder = {'state': make_base_state()}
    post_log = []
    action_log = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path == '/state':
                with state_lock:
                    data = json.dumps(state_holder['state'], ensure_ascii=False).encode('utf8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(data)
                return
            if path == '/search':
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', '2')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(b'[]')
                return
            if path == '/':
                path = '/index.html'
            target = (ROOT / path.lstrip('/')).resolve()
            if not target.is_file() or target.parent != ROOT:
                self.send_response(404)
                self.end_headers()
                return
            ct = 'text/html; charset=utf-8' if target.suffix == '.html' else 'application/javascript; charset=utf-8'
            raw = target.read_bytes()
            if target.name == 'index.html':
                raw = raw.replace(b'__LOCAL_TOKEN__', b'test-local-token')
            self.send_response(200)
            self.send_header('Content-Type', ct)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b''
            data = {}
            if raw:
                try:
                    data = json.loads(raw.decode('utf8'))
                except Exception:
                    data = {}
            if self.path == '/send' and data:
                post_log.append({'path': '/send', 'data': data})
            if self.path == '/decide' and data:
                post_log.append(data)
            if self.path == '/policy' and data:
                action_log.append(data)
                with state_lock:
                    state_holder['state']['policy'] = {
                        **state_holder['state']['policy'],
                        **{k: v for k, v in data.items() if k in ('shell', 'files', 'git', 'prompt', 'replacePrompt', 'domains', 'snapshot', 'reviewProfile', 'writeScopes', 'protectedPaths', 'commandAllow', 'commandDeny')},
                    }
            if self.path == '/inspect' and data.get('op') == 'previewReview':
                import orbit_review
                pol = orbit_review.normalize_policy(data.get('policy') or state_holder['state']['policy'])
                tool = str(data.get('tool') or 'terminal')
                target = str(data.get('target') or '')
                if tool in ('write_file', 'replace_text', 'apply_patch'):
                    dec = orbit_review.precheck_file(tool, target, str(data.get('diff') or ''), pol)
                else:
                    dec = orbit_review.precheck_terminal(target, str(ROOT), pol)
                resp = dict(
                    decision=('ALLOW_FAST' if dec.allowed else 'DENY_FAST') if dec else 'NEED_MODEL',
                    allowed=dec.allowed if dec else None,
                    source=dec.source if dec else 'model',
                    code=dec.code if dec else 'NEED_MODEL',
                    reason=dec.reason if dec else '需要模型审核',
                    allowedScope=dec.allowed_scope if dec else '',
                    suggestion=dec.suggestion if dec else '',
                )
                body = json.dumps(resp, ensure_ascii=False).encode('utf8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', '11')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    class ReusableServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    server = ReusableServer(('127.0.0.1', 0), Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    profile_dir = tempfile.TemporaryDirectory()
    proc = subprocess.Popen(
        [
            chrome,
            '--headless=new',
            '--disable-gpu',
            '--no-sandbox',
            '--remote-debugging-port=0',
            f'--user-data-dir={profile_dir.name}',
            '--window-size=1280,720',
            f'http://127.0.0.1:{port}/',
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        ws_url = None
        port_file = Path(profile_dir.name) / 'DevToolsActivePort'
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if port_file.is_file():
                try:
                    lines = port_file.read_text(encoding='utf8').splitlines()
                except OSError:
                    lines = []
                if lines and lines[0].strip().isdigit():
                    cdp_port = int(lines[0].strip())
                    try:
                        with urllib.request.urlopen(f'http://127.0.0.1:{cdp_port}/json/list', timeout=2) as resp:
                            targets = json.loads(resp.read().decode('utf8'))
                        page = next((t for t in targets if t.get('type') == 'page' and t.get('webSocketDebuggerUrl')), None)
                        if page:
                            ws_url = page['webSocketDebuggerUrl']
                            break
                    except Exception:
                        pass
            time.sleep(0.1)
        if not ws_url:
            raise RuntimeError('Failed to connect to headless Chrome CDP')

        cdp = MinimalCDP(ws_url)
        try:
            cdp.call('Runtime.enable')
            cdp.call('Page.enable')
            # Wait for initial render() to populate .task-timeline
            for _ in range(100):
                ready = cdp.eval_js('!!document.querySelector(".task-timeline")')
                if ready:
                    break
                time.sleep(0.1)
            if not ready:
                diag = cdp.eval_js('JSON.stringify({conn:document.getElementById("conn")?.textContent, err:document.getElementById("error")?.textContent, hasRenderChat:typeof renderChatMessages})')
                raise AssertionError(f'Timeline did not render in #messages. diag={diag} events={cdp.events}')

            # 1. Verify Paused inline timeline, folded user card, pauseCard hidden, sidebar subtitle
            res_a = cdp.eval_js("""(() => {
              const msg = document.getElementById('messages');
              const welcome = document.getElementById('empty');
              const userCard = msg.querySelector('.bubble.user.has-task-card');
              const userBody = userCard?.querySelector('.task-user-body');
              const toggleBtn = userCard?.querySelector('.task-user-toggle');
              const icons = [...msg.querySelectorAll('.tl-node .tl-icon')].map(n => n.textContent.trim());
              const titles = [...msg.querySelectorAll('.tl-node .tl-title')].map(n => n.textContent.trim());
              const inlinePause = msg.querySelector('.tl-pause-inline');
              const extPause = document.getElementById('pauseCard');
              const sidebarSmall = document.querySelector('#sessions .session small')?.textContent || '';
              return {
                hasWelcome: !!welcome,
                hasUserCard: !!userCard,
                userBodyHiddenInitially: !!userBody?.hidden,
                toggleTextInitially: toggleBtn?.textContent,
                icons,
                titles,
                hasInlinePause: !!inlinePause,
                inlinePauseReason: inlinePause?.querySelector('.pause-reason')?.textContent || '',
                inlinePending: inlinePause?.querySelector('.pause-pending')?.textContent || '',
                extPauseHidden: !!extPause?.hidden,
                sidebarSmall,
              };
            })()""")
            assert not res_a['hasWelcome'], 'Welcome screen should be hidden when inline task renders'
            assert res_a['hasUserCard'] and res_a['userBodyHiddenInitially'], f'User card should default folded: {res_a}'
            assert res_a['toggleTextInitially'] == '展开任务卡', res_a
            assert res_a['hasInlinePause'] and 'Token 预算耗尽' in res_a['inlinePauseReason'], res_a
            assert '上次操作结果未知' in res_a['inlinePending'], res_a
            assert res_a['extPauseHidden'], 'External #pauseCard must stay hidden when inline timeline renders'
            assert '暂停中 · 14 轮' in res_a['sidebarSmall'], f'Sidebar should show paused rounds: {res_a["sidebarSmall"]}'
            for sym in ('✓', '!', '✗', '⇄'):
                assert sym in res_a['icons'], f'Missing icon {sym} in {res_a["icons"]}'
            assert any('读取缓存命中' in t for t in res_a['titles']), res_a['titles']

            # Test clicking user card toggle + expanding node + scrolling body + typing draft + non-follow scroll preservation across poll()
            cdp.eval_js("""(() => {
              document.querySelector('.task-user-toggle').click();
              const nodes = [...document.querySelectorAll('.tl-node')];
              nodes[1].open = true; // thinking node with long reasoning
              nodes[1].dispatchEvent(new Event('toggle'));
              nodes[2].open = true; // first read_file with 50 lines
              nodes[2].dispatchEvent(new Event('toggle'));
              const body2 = nodes[2].querySelector('.tl-body');
              body2.style.height = '120px';
              body2.scrollTop = 45;
              body2.dispatchEvent(new Event('scroll', { bubbles: false }));
              const inp = document.getElementById('inlinePauseGuidance');
              inp.focus({ preventScroll: true });
              inp.value = 'keep this guidance draft';
              inp.dispatchEvent(new Event('input', { bubbles: true }));
              const msg = document.getElementById('messages');
              msg.scrollTop = 12; // away from bottom
            })()""")

            # Trigger backend /state update so next poll() MUST re-render DOM
            with state_lock:
                state_holder['state']['task']['rounds'] = 15
                state_holder['state']['task']['seconds'] = 41.0
                state_holder['state']['task']['notes'].append('live note added')

            cdp.eval_js('poll()')
            time.sleep(0.1)

            res_b = cdp.eval_js("""(() => {
              const userBody = document.querySelector('.task-user-body');
              const nodes = [...document.querySelectorAll('.tl-node')];
              const body2 = nodes[2].querySelector('.tl-body');
              const msg = document.getElementById('messages');
              const inp = document.getElementById('inlinePauseGuidance');
              const summary = document.querySelector('.tl-summary')?.textContent || '';
              return {
                userExpandedKept: userBody && !userBody.hidden,
                node1Open: !!nodes[1]?.open,
                node2Open: !!nodes[2]?.open,
                body2Scroll: Math.round(body2?.scrollTop || 0),
                msgScroll: Math.round(msg.scrollTop),
                draftVal: inp?.value || '',
                draftFocused: document.activeElement === inp,
                summary,
              };
            })()""")
            assert res_b['userExpandedKept'], f'User card open state lost across poll: {res_b}'
            assert res_b['node1Open'] and res_b['node2Open'], f'Details open state lost across poll: {res_b}'
            assert res_b['body2Scroll'] == 45, f'Inner detail scrollTop lost across poll: {res_b}'
            assert res_b['msgScroll'] == 12, f'Messages scrollTop jumped unexpectedly: {res_b}'
            assert res_b['draftVal'] == 'keep this guidance draft' and res_b['draftFocused'], f'Draft/focus lost across poll: {res_b}'
            assert '15 轮' in res_b['summary'], f'Header summary did not update: {res_b}'

            # 1b. Clicking inline pause buttons must access lexical `s` cleanly without false stale alerts
            btn_res = cdp.eval_js(r"""(() => {
              const alerts = [];
              const calls = [];
              const origAlert = window.alert;
              const origCtrl = window.taskControl;
              window.alert = msg => alerts.push(msg);
              window.taskControl = (op, text='') => { calls.push([op, text]); return Promise.resolve(); };
              try {
                document.getElementById('inlinePauseCopyGoal').click();
                const copied = document.getElementById('input').value;
                document.getElementById('input').value = '';
                document.getElementById('inlinePauseInject').click();
                document.getElementById('inlinePauseCancel').click();
                return { alerts, calls, copiedHasGoal: copied === [s.task.prompt, ...(s.task.notes || [])].join('\n') };
              } finally {
                window.alert = origAlert;
                window.taskControl = origCtrl;
              }
            })()""")
            assert not btn_res['alerts'], f'Inline pause button triggered unexpected alert: {btn_res}'
            assert btn_res['copiedHasGoal'], f'Copy goal to draft failed: {btn_res}'
            assert btn_res['calls'] == [['inject', 'keep this guidance draft'], ['cancel', '']], btn_res

            # 2. Check responsive layout at 960x520 and 1280x720 in dark AND light themes
            for w, h in ((1280, 720), (960, 520)):
                for theme in ('dark', 'light'):
                    cdp.call('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': False})
                    cdp.eval_js(f'document.documentElement.setAttribute("data-theme", "{theme}")')
                    time.sleep(0.05)
                    layout = cdp.eval_js("""(() => {
                      const msg = document.getElementById('messages').getBoundingClientRect();
                      const form = document.getElementById('form').getBoundingClientRect();
                      return {
                        msgH: Math.round(msg.height),
                        msgBottom: Math.round(msg.bottom),
                        formTop: Math.round(form.top),
                        formBottom: Math.round(form.bottom),
                        docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                      };
                    })()""")
                    assert layout['msgH'] >= 180, f'Messages height too small at {w}x{h} {theme}: {layout}'
                    assert layout['msgBottom'] <= layout['formTop'] + 2, f'Messages overlaps form at {w}x{h} {theme}: {layout}'
                    assert layout['formBottom'] <= h + 2, f'Form pushed out of viewport at {w}x{h} {theme}: {layout}'
                    assert layout['docOverflow'] <= 2, f'Horizontal overflow at {w}x{h} {theme}: {layout}'

            # 3. Switch to running -> completed committed history with taskTrace (check dedup!) + expand/collapse all
            with state_lock:
                st = state_holder['state']
                st['busy'] = True
                st['task']['status'] = '执行中'
                st['task']['rounds'] = 16
                st['task']['pending'] = {'name': 'read_file', 'args': {'path': 'studio.js'}}
                st['partialReasoning'] = 'Thinking live stream test...'
                st['toolStream'] = 'read_file(path="studio.js")'
                st['taskProgress'] = {'stage': '工具执行中', 'stageCode': 'tool_running', 'stageSeconds': 2.0, 'sinceLastOutputSeconds': 0.3, 'telemetryAvailable': True}
                st['sessions'][0]['taskStatus'] = '执行中'
                st['sessions'][0]['taskRounds'] = 16

            cdp.eval_js('poll()')
            time.sleep(0.1)
            run_res = cdp.eval_js("""(() => ({
              statusText: document.querySelector('.tl-status')?.textContent || '',
              sidebarSmall: document.querySelector('#sessions .session small')?.textContent || '',
              hasInlinePause: !!document.querySelector('.tl-pause-inline'),
              titles: [...document.querySelectorAll('.tl-node .tl-title')].map(n => n.textContent.trim()),
            }))()""")
            assert run_res['statusText'] == '执行中', run_res
            assert not run_res['hasInlinePause'], run_res
            assert '执行中 · 第 16 轮' in run_res['sidebarSmall'], run_res
            assert any('正在思考' in t for t in run_res['titles']) and any('正在生成' in t for t in run_res['titles']), run_res['titles']

            # Open live-reason box at round 16, then transition >5000 char thinking into archived reasoningSteps -> must stay open!
            cdp.eval_js("""(() => {
              const liveDet = document.querySelector('.tl-node[data-tl-key$=":live-reason"]');
              if (liveDet && !liveDet.open) { liveDet.open = true; liveDet.dispatchEvent(new Event('toggle')); }
            })()""")
            with state_lock:
                st = state_holder['state']
                st['partialReasoning'] = ''
                st['taskProgress']['stage'] = '工具执行中'
                st['taskProgress']['stageCode'] = 'tool_running'
                st['task']['reasoningSteps'].append({'round': 16, 'action': 'read_file', 'reasoning': 'Long thinking over 5000 chars ' + ('X' * 5200)})
            cdp.eval_js('poll()')
            time.sleep(0.1)
            arch_res = cdp.eval_js("""(() => {
              const nodes = [...document.querySelectorAll('.tl-node[data-tl-key*=":reason:r16:"]')];
              const last = nodes.at(-1);
              return { count: nodes.length, open: !!last?.open, len: last?.querySelector('.tl-body pre')?.textContent?.length || 0 };
            })()""")
            assert arch_res['count'] == 1 and arch_res['open'] and arch_res['len'] >= 5200, arch_res

            with state_lock:
                st = state_holder['state']
                st['busy'] = False
                st['partialReasoning'] = ''
                st['toolStream'] = ''
                st['taskProgress'] = None
                st['task']['status'] = '已完成'
                st['task']['pending'] = None
                st['sessions'][0]['turns'] = 1
                st['sessions'][0]['taskStatus'] = '已完成'
                st['history'] = [
                    {'role': 'user', 'content': st['task']['prompt']},
                    {
                        'role': 'assistant',
                        'content': '## 完成结果\n\n已修复并验证通过。',
                        'taskTrace': {
                            'taskId': st['task']['id'],
                            'status': '已完成',
                            'rounds': 16,
                            'tools': 4,
                            'tokens': 48000,
                            'seconds': 45.2,
                            'turns': st['task']['turns'],
                            'reasoningSteps': st['task']['reasoningSteps'],
                        },
                    },
                ]

            cdp.eval_js('poll()')
            time.sleep(0.1)
            done_res = cdp.eval_js("""(() => {
              const users = document.querySelectorAll('#messages .bubble.user').length;
              const assts = document.querySelectorAll('#messages .bubble.assistant').length;
              const mdH = document.querySelector('#messages .bubble.assistant .md-body h2, #messages .bubble.assistant .md-body h1, #messages .bubble.assistant .md-body p')?.textContent || '';
              const toggleBtn = document.querySelector('.tl-toggle-all');
              toggleBtn.click();
              const allOpenAfterExpand = [...document.querySelectorAll('.tl-node')].every(d => d.open);
              toggleBtn.click();
              const allClosedAfterCollapse = [...document.querySelectorAll('.tl-node')].every(d => !d.open);
              return { users, assts, mdH, allOpenAfterExpand, allClosedAfterCollapse };
            })()""")
            assert done_res['users'] == 1 and done_res['assts'] == 1, f'Duplicate bubbles on committed taskTrace: {done_res}'
            assert '完成结果' in done_res['mdH'], f'Final answer markdown missing: {done_res}'
            assert done_res['allOpenAfterExpand'] and done_res['allClosedAfterCollapse'], done_res

            # 3b. Follow-up normal chat after committed Agent task must NOT duplicate the finished task
            with state_lock:
                st = state_holder['state']
                st['sessions'][0]['turns'] = 2
                st['history'].extend([
                    {'role': 'user', 'content': '改完这些大概要多少token?'},
                    {'role': 'assistant', 'content': '大约 2 万 tokens。'},
                ])
            cdp.eval_js('poll()')
            time.sleep(0.1)
            followup_res = cdp.eval_js('(() => ({ users: document.querySelectorAll("#messages .bubble.user").length, assts: document.querySelectorAll("#messages .bubble.assistant").length }))()')
            assert followup_res['users'] == 2 and followup_res['assts'] == 2, f'Completed task duplicated after follow-up chat: {followup_res}'

            # 4. Verify legacy t.log fallback (turns empty) & smart follow-scroll when near bottom
            with state_lock:
                st = state_holder['state']
                st['history'] = []
                st['task'] = {
                    'id': 'legacy-log-task',
                    'sessionId': 's1',
                    'status': '已暂停',
                    'mode': 'human',
                    'prompt': 'Short legacy goal',
                    'reason': '旧版日志任务暂停',
                    'limits': {'rounds': 10, 'tools': 10, 'seconds': 300, 'tokens': 20000},
                    'rounds': 2,
                    'tools': 2,
                    'tokens': 500,
                    'seconds': 4.0,
                    'plan': [],
                    'done': 0,
                    'turns': [],
                    'reasoningSteps': [],
                    'log': [
                        {'round': 1, 'name': 'read_file', 'path': 'legacy.py', 'start': 1, 'lines': 10, 'output': 'ok'},
                        {'round': 2, 'name': 'terminal', 'command': 'echo hi', 'exitCode': 0, 'output': '退出码 0\nhi'},
                    ],
                }
            cdp.eval_js('poll()')
            time.sleep(0.1)
            legacy_res = cdp.eval_js("""(() => {
              const titles = [...document.querySelectorAll('.tl-node .tl-title')].map(n => n.textContent.trim());
              const msg = document.getElementById('messages');
              msg.scrollTop = msg.scrollHeight;
              return { titles, nearBottom: (msg.scrollHeight - msg.scrollTop - msg.clientHeight) < 90 };
            })()""")
            assert any('legacy.py' in t for t in legacy_res['titles']), legacy_res
            assert any('echo hi' in t for t in legacy_res['titles']), legacy_res
            with state_lock:
                state_holder['state']['task']['log'].append({'round': 3, 'name': 'list_dir', 'path': '.', 'output': 'a.py'})
                state_holder['state']['task']['rounds'] = 3
            cdp.eval_js('poll()')
            time.sleep(0.1)
            follow_res = cdp.eval_js('(() => { const m = document.getElementById("messages"); return m.scrollHeight - m.scrollTop - m.clientHeight; })()')
            assert follow_res <= 4, f'Smart follow-scroll failed to stay at bottom: gap={follow_res}'

            # 5. Unlimited budget default UI + no '/0' counter formatting
            with state_lock:
                st = state_holder['state']
                st['history'] = []
                st['task'] = {
                    'id': 'unlim-task-1',
                    'sessionId': 's1',
                    'status': '已暂停',
                    'mode': 'human',
                    'prompt': 'Unlimited budget task check',
                    'reason': '检测到重复操作，请补充指令后恢复',
                    'limits': {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0},
                    'rounds': 22,
                    'tools': 15,
                    'tokens': 94140,
                    'seconds': 64.0,
                    'estimated': False,
                    'plan': [],
                    'done': 0,
                    'turns': [],
                    'reasoningSteps': [],
                    'log': [{'round': 1, 'name': 'read_file', 'path': 'ui.js', 'start': 1, 'lines': 10, 'output': 'ok'}],
                }
            cdp.eval_js('poll()')
            time.sleep(0.1)
            unlim_ui = cdp.eval_js("""(() => {
              const chk = document.getElementById('unlimitedBudget');
              const initialChecked = !!chk?.checked;
              const initialDisabled = ['rounds', 'toolsLimit', 'seconds', 'tokens'].every(id => document.getElementById(id).disabled);
              const initialBudget = budget();
              const headerTxt = document.querySelector('.tl-summary')?.textContent || '';
              const pauseBudgetTxt = document.querySelector('.tl-pause-inline small')?.textContent || '';
              chk.checked = false;
              chk.dispatchEvent(new Event('change'));
              const customEnabled = ['rounds', 'toolsLimit', 'seconds', 'tokens'].every(id => !document.getElementById(id).disabled);
              document.getElementById('rounds').value = '25';
              const customBudget = budget();
              chk.checked = true;
              chk.dispatchEvent(new Event('change'));
              const refPreserved = document.getElementById('rounds').value === '25';
              const recheckedBudget = budget();
              return { initialChecked, initialDisabled, initialBudget, headerTxt, pauseBudgetTxt, customEnabled, customBudget, refPreserved, recheckedBudget };
            })()""")
            assert unlim_ui['initialChecked'] and unlim_ui['initialDisabled'], unlim_ui
            assert unlim_ui['initialBudget'] == {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0}, unlim_ui
            assert '/0' not in unlim_ui['headerTxt'] and '/0' not in unlim_ui['pauseBudgetTxt'], unlim_ui
            assert '不限' in unlim_ui['pauseBudgetTxt'] and '94140 tokens' in unlim_ui['pauseBudgetTxt'], unlim_ui
            assert unlim_ui['customEnabled'] and unlim_ui['customBudget']['rounds'] == 25, unlim_ui
            assert unlim_ui['refPreserved'] and unlim_ui['recheckedBudget'] == {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0}, unlim_ui

            # Verify partial limit formatting (only rounds has cap)
            with state_lock:
                state_holder['state']['task']['id'] = 'partial-unlim-1'
                state_holder['state']['task']['limits'] = {'rounds': 30, 'tools': 0, 'seconds': 0, 'tokens': 0}
            cdp.eval_js('poll()')
            time.sleep(0.1)
            partial_txt = cdp.eval_js('document.querySelector(".tl-pause-inline small")?.textContent || ""')
            assert '22/30 轮' in partial_txt and '/0' not in partial_txt and '15 工具' in partial_txt, partial_txt

            # 6. Approval modal single-call denial vs cancelTask, plus rejected tool timeline display
            with state_lock:
                st = state_holder['state']
                st['busy'] = True
                st['task']['status'] = '执行中'
                st['task']['turns'] = [{
                    'round': 1,
                    'mode': 'native',
                    'assistant': {'content': '', 'tool_calls': [{'id': 'c_rej', 'function': {'name': 'terminal', 'arguments': '{"command":"Get-Location"}'}}]},
                    'results': [{'tool_call_id': 'c_rej', 'name': 'terminal', 'args': {'command': 'Get-Location'}, 'rejected': True, 'rejectionStatus': '人工拒绝', 'isError': True, 'content': '[人工拒绝] 未执行'}],
                }]
                st['pending'] = {'id': 'pend-1', 'name': 'terminal', 'mode': '人工审核', 'args': {'command': 'Get-Location'}, 'note': '请确认'}
            cdp.eval_js('poll()')
            time.sleep(0.12)
            app_ui = cdp.eval_js("""(() => {
              const dlg = document.getElementById('approval');
              const denyBtn = document.getElementById('deny');
              const cancelBtn = document.getElementById('denyCancel');
              const reasonInp = document.getElementById('denyReason');
              const titles = [...document.querySelectorAll('.tl-node .tl-title')].map(n => n.textContent.trim());
              const hints = [...document.querySelectorAll('.tl-node .tl-hint')].map(n => n.textContent.trim());
              reasonInp.value = 'only run tests';
              denyBtn.click();
              return { open: !!dlg?.open, denyTxt: denyBtn?.textContent, cancelTxt: cancelBtn?.textContent, cancelHidden: !!cancelBtn?.hidden, titles, hints };
            })()""")
            assert app_ui['open'] and app_ui['denyTxt'] == '拒绝此次调用', app_ui
            assert not app_ui['cancelHidden'] and app_ui['cancelTxt'] == '拒绝并取消任务', app_ui
            assert any('已拒绝 terminal Get-Location' in t for t in app_ui['titles']), app_ui['titles']
            assert any('人工拒绝' in h for h in app_ui['hints']), app_ui['hints']
            time.sleep(0.1)
            assert post_log and post_log[-1]['approved'] is False and post_log[-1]['cancelTask'] is False and post_log[-1]['reason'] == 'only run tests', post_log

            with state_lock:
                state_holder['state']['pending'] = {'id': 'pend-2', 'name': 'terminal', 'mode': '人工审核', 'args': {'command': 'rm -rf'}, 'note': '危险'}
            cdp.eval_js('poll()')
            time.sleep(0.12)
            cdp.eval_js('document.getElementById("denyCancel").click()')
            time.sleep(0.1)
            assert post_log[-1]['id'] == 'pend-2' and post_log[-1]['approved'] is False and post_log[-1]['cancelTask'] is True, post_log

            # 7. Desktop sidebar collapse / expand geometry at 1280x720 + narrow 800x600 drawer & resetLayout()
            with state_lock:
                st = state_holder['state']
                st['pending'] = None
                st['busy'] = False
            cdp.call('Emulation.setDeviceMetricsOverride', {'width': 1280, 'height': 720, 'deviceScaleFactor': 1, 'mobile': False})
            cdp.eval_js('poll()')
            time.sleep(0.1)
            side_collapsed = cdp.eval_js("""(() => {
              document.getElementById('collapseSidebarBtn').click();
              const ws = document.querySelector('.workspace').getBoundingClientRect();
              const libStyle = getComputedStyle(document.getElementById('library'));
              const resStyle = getComputedStyle(document.getElementById('resizerLeft'));
              const formRect = document.getElementById('form').getBoundingClientRect();
              const toggleRect = document.getElementById('sessionsToggle').getBoundingClientRect();
              const docOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
              return { wsW: Math.round(ws.width), libDisp: libStyle.display, resDisp: resStyle.display, formW: Math.round(formRect.width), toggleW: Math.round(toggleRect.width), docOverflow };
            })()""")
            assert side_collapsed['libDisp'] == 'none' and side_collapsed['resDisp'] == 'none', side_collapsed
            assert side_collapsed['wsW'] >= 1260, f'Workspace should fill viewport when collapsed: {side_collapsed}'
            assert side_collapsed['formW'] >= 700 and side_collapsed['docOverflow'] <= 2, side_collapsed

            # Narrow 800x600 while collapsed -> drawer opens cleanly, then back to desktop & resetLayout()
            cdp.call('Emulation.setDeviceMetricsOverride', {'width': 800, 'height': 600, 'deviceScaleFactor': 1, 'mobile': False})
            time.sleep(0.05)
            narrow_open = cdp.eval_js("""(() => {
              document.getElementById('sessionsToggle').click();
              const lib = document.getElementById('library');
              return { expanded: lib.classList.contains('expanded'), libW: Math.round(lib.getBoundingClientRect().width) };
            })()""")
            assert narrow_open['expanded'] and narrow_open['libW'] >= 220, narrow_open

            cdp.call('Emulation.setDeviceMetricsOverride', {'width': 1280, 'height': 720, 'deviceScaleFactor': 1, 'mobile': False})
            time.sleep(0.05)
            restored = cdp.eval_js("""(() => {
              if (typeof resetLayout === 'function') resetLayout();
              document.getElementById('library').classList.remove('expanded');
              const lib = document.getElementById('library').getBoundingClientRect();
              const ws = document.querySelector('.workspace').getBoundingClientRect();
              return { libW: Math.round(lib.width), wsW: Math.round(ws.width), collapsed: document.getElementById('chatView').classList.contains('sidebar-collapsed') };
            })()""")
            assert not restored['collapsed'] and restored['libW'] >= 200 and restored['wsW'] >= 900, restored

            # Test clicking #sessionsToggle directly from desktop collapsed state restores dual-column
            toggle_back = cdp.eval_js("""(() => {
              document.getElementById('collapseSidebarBtn').click();
              document.getElementById('sessionsToggle').click();
              const lib = document.getElementById('library').getBoundingClientRect();
              const ws = document.querySelector('.workspace').getBoundingClientRect();
              return { libW: Math.round(lib.width), wsW: Math.round(ws.width), collapsed: document.getElementById('chatView').classList.contains('sidebar-collapsed') };
            })()""")
            assert not toggle_back['collapsed'] and toggle_back['libW'] >= 200 and toggle_back['wsW'] >= 900, toggle_back

            # 8. Context badge & contextPane metrics: paused task (0 history), 15-round completed (131k cumulative), agent toggle, live input
            with state_lock:
                st = state_holder['state']
                st['active']['ctx'] = 120000
                st['history'] = []
                st['usage'] = {}
                st['agentToolTokens'] = 0
                st['task'] = {
                    'id': 'paused-ctx-1',
                    'sessionId': 's1',
                    'status': '已暂停',
                    'mode': 'human',
                    'prompt': 'Fix inventory and CLI',
                    'notes': ['keep tests clean'],
                    'reason': '暂停验证上下文计算',
                    'limits': {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0},
                    'rounds': 5,
                    'tools': 4,
                    'tokens': 24500,
                    'seconds': 15.0,
                    'handoffSummary': {'throughTurn': 1, 'summary': 'Phase 1 done ' + ('summary ' * 60)},
                    'turns': [
                        {'round': 1, 'results': [{'name': 'read_file', 'content': 'A' * 600}]},
                        {'round': 2, 'results': [{'name': 'read_file', 'content': 'B' * 2400}]},
                        {'round': 3, 'results': [{'name': 'terminal', 'content': 'C' * 1800}]},
                    ],
                    'log': [],
                }
            cdp.eval_js('poll()')
            time.sleep(0.1)
            paused_ctx = cdp.eval_js("""(() => {
              const btn = document.getElementById('contextButton');
              const m = btn.textContent.match(/≈\\s*(\\d+)\\s*\\/\\s*(\\d+)/);
              return { text: btn.textContent, title: btn.title, n: m ? +m[1] : 0, ctx: m ? +m[2] : 0 };
            })()""")
            assert paused_ctx['ctx'] == 120000 and paused_ctx['n'] >= 2000, f'Paused context seriously underestimated: {paused_ctx}'
            assert '24500' in paused_ctx['title'] and '恢复单次估算' in paused_ctx['title'], paused_ctx

            # Completed 15-round task (131369 total tokens, 1 history pair) + #agent toggle + #input live update + #contextPane text
            with state_lock:
                st = state_holder['state']
                st['task']['status'] = '已完成'
                st['task']['rounds'] = 15
                st['task']['tokens'] = 131369
                st['usage'] = {'input': 14200, 'output': 410, 'ctx': 120000, 'estimated': False}
                st['history'] = [
                    {'role': 'user', 'content': 'Run 15 rounds inventory fix'},
                    {'role': 'assistant', 'content': 'All 8 tests passed.', 'taskTrace': {'taskId': 'paused-ctx-1', 'status': '已完成', 'rounds': 15, 'tools': 12, 'tokens': 131369, 'seconds': 40.0, 'turns': []}},
                ]
            cdp.eval_js('poll()')
            time.sleep(0.1)
            comp_ctx = cdp.eval_js("""(() => {
              const btn = document.getElementById('contextButton');
              const inp = document.getElementById('input');
              const agentChk = document.getElementById('agent');
              agentChk.checked = false;
              agentChk.dispatchEvent(new Event('change'));
              const plainN = +(btn.textContent.match(/≈\\s*(\\d+)/)?.[1] || 0);
              agentChk.checked = true;
              agentChk.dispatchEvent(new Event('change'));
              const agentN = +(btn.textContent.match(/≈\\s*(\\d+)/)?.[1] || 0);
              inp.value = 'X'.repeat(300);
              inp.dispatchEvent(new Event('input', { bubbles: true }));
              const typedN = +(btn.textContent.match(/≈\\s*(\\d+)/)?.[1] || 0);
              btn.click(); // open #contextPane
              const usageText = document.getElementById('usageText').textContent;
              const usageHelp = document.getElementById('usageHelp').textContent;
              document.getElementById('backChat').click();
              return { plainN, agentN, typedN, title: btn.title, usageText, usageHelp };
            })()""")
            assert comp_ctx['agentN'] - comp_ctx['plainN'] >= 800, f'Agent tool schema missing from context estimate: {comp_ctx}'
            assert comp_ctx['typedN'] - comp_ctx['agentN'] >= 80, f'Live typing did not update context badge: {comp_ctx}'
            assert '14200' in comp_ctx['usageText'] and '131369' in comp_ctx['usageText'] and '下轮单次估算' in comp_ctx['usageText'], comp_ctx
            assert '131369' in comp_ctx['title'] and '14200' in comp_ctx['title'], comp_ctx

            # Test Review 2.0 controls, previewReview, and reviewSource/reviewCode badges
            with state_lock:
                st = state_holder['state']
                st['policy'] = {
                    'files': 'review', 'shell': 'host', 'git': False, 'prompt': '', 'replacePrompt': False,
                    'domains': '', 'snapshot': '', 'reviewProfile': 'workspace_build',
                    'writeScopes': 'dist/**', 'protectedPaths': 'secrets/**', 'commandAllow': '', 'commandDeny': 'Remove-Item',
                }
                st['events'] = [
                    {'name': 'terminal', 'mode': '模型审核', 'status': '规则拦截', 'args': {'command': 'git push'}, 'reviewSource': 'rule', 'reviewCode': 'DESTRUCTIVE_OP', 'reviewer': 'policy-engine', 'note': '禁止 git push', 'reviewSuggestion': '在工作区操作', 'durationMs': 1},
                    {'name': 'write_file', 'mode': '工作区', 'status': '已完成', 'args': {'path': 'dist/app.zip'}, 'reviewSource': 'rule', 'reviewCode': 'ALLOW_SCOPED_WRITE', 'reviewer': 'policy-engine', 'note': '命中写范围', 'durationMs': 2},
                ]
                st['history'] = []
                st['task']['status'] = '已暂停'
                st['task']['turns'].append({
                    'round': 3,
                    'mode': 'native',
                    'assistant': {'content': '', 'tool_calls': [
                        {'id': 'c5', 'function': {'name': 'terminal', 'arguments': '{"command":"Get-Content src/app.py"}'}},
                        {'id': 'c6', 'function': {'name': 'write_file', 'arguments': '{"path":"README.md","content":"x"}'}},
                    ]},
                    'results': [
                        {'tool_call_id': 'c5', 'name': 'terminal', 'args': {'command': 'Get-Content src/app.py'}, 'exitCode': 0, 'reviewSource': 'rule', 'reviewCode': 'ALLOW_READONLY', 'content': 'ok'},
                        {'tool_call_id': 'c6', 'name': 'write_file', 'path': 'README.md', 'rejected': True, 'rejectionStatus': '规则拦截', 'reviewSource': 'rule', 'reviewCode': 'SCOPE_VIOLATION', 'isError': True, 'content': 'SCOPE_VIOLATION'},
                    ],
                })
            cdp.eval_js('poll()')
            time.sleep(0.15)
            rev2_ui = cdp.eval_js("""(async () => {
              const origConfirm = window.confirm;
              window.confirm = () => true;
              try {
                const modeLabel = document.querySelector('#tools .muted')?.textContent || '';
                document.getElementById('accessTab').click();
                const fa = document.getElementById('fileAccess').value;
                const rp = document.getElementById('reviewProfile').value;
                const ws = document.getElementById('writeScopes').value;
                document.getElementById('previewTool').value = 'write_file';
                document.getElementById('previewTarget').value = 'dist/bundle.zip';
                document.getElementById('testReviewRule').click();
                await new Promise(r => setTimeout(r, 120));
                const prevAllow = document.getElementById('previewReviewResult').textContent;
                document.getElementById('previewTarget').value = '.env';
                document.getElementById('testReviewRule').click();
                await new Promise(r => setTimeout(r, 120));
                const prevDeny = document.getElementById('previewReviewResult').textContent;
                document.getElementById('applyAccess').click();
                await new Promise(r => setTimeout(r, 80));
                document.getElementById('toChat').click();
                const hints = [...document.querySelectorAll('.tl-hint')].map(x => x.textContent);
                const evText = document.getElementById('events')?.textContent || '';
                return { modeLabel, fa, rp, ws, prevAllow, prevDeny, hints, evText };
              } finally {
                window.confirm = origConfirm;
              }
            })()""")
            assert rev2_ui['modeLabel'] == '审核模式', rev2_ui
            assert rev2_ui['fa'] == 'review' and rev2_ui['rp'] == 'workspace_build' and 'dist/**' in rev2_ui['ws'], rev2_ui
            assert 'ALLOW_FAST' in rev2_ui['prevAllow'] and 'ALLOW_SCOPED_WRITE' in rev2_ui['prevAllow'], rev2_ui
            assert 'DENY_FAST' in rev2_ui['prevDeny'] and 'SENSITIVE_TARGET' in rev2_ui['prevDeny'], rev2_ui
            assert any('规则预检 · 放行' in h for h in rev2_ui['hints']) and any('ALLOW_READONLY' in h for h in rev2_ui['hints']), rev2_ui['hints']
            assert any('规则预检 · 拦截' in h for h in rev2_ui['hints']) and any('SCOPE_VIOLATION' in h for h in rev2_ui['hints']), rev2_ui['hints']
            assert '规则预检' in rev2_ui['evText'] and 'DESTRUCTIVE_OP' in rev2_ui['evText'], rev2_ui['evText']
            assert any(d.get('reviewProfile') == 'workspace_build' and d.get('files') == 'review' for d in action_log if isinstance(d, dict)), action_log

            # 9. Chat Read-Only Tools (#chatTools), chatTrace timeline, and '交给 Agent 执行' handoff button
            with state_lock:
                st = state_holder['state']
                st['task'] = None
                st['prompt'] = ''
                st['partial'] = ''
                st['busy'] = False
                st['chatProgress'] = None
                st['chatToolTokens'] = 640
                st['history'] = [
                    {'role': 'user', 'content': '帮我看下 ui.js 并起草一个任务卡'},
                    {
                        'role': 'assistant',
                        'content': '已探查完毕，任务卡如下：\n```markdown\n# 任务卡：修复主题样式\n- 目标：更新 ui.js 样式\n- 验收：运行 test_timeline_browser.py\n```\n你可以确认后执行。',
                        'chatTrace': {
                            'mode': 'readonly',
                            'rounds': 2,
                            'tools': 3,
                            'seconds': 1.8,
                            'turns': [
                                {
                                    'round': 1,
                                    'mode': 'native',
                                    'assistant': {'content': '', 'tool_calls': [
                                        {'id': 'ct1', 'function': {'name': 'read_file', 'arguments': '{"path":"ui.js","start":1,"lines":40}'}},
                                        {'id': 'ct2', 'function': {'name': 'mcp.docs.search', 'arguments': '{"q":"theme"}'}},
                                    ]},
                                    'results': [
                                        {'tool_call_id': 'ct1', 'name': 'read_file', 'path': 'ui.js', 'start': 1, 'lines': 40, 'complete_file': False, 'content': 'line 1'},
                                        {'tool_call_id': 'ct2', 'name': 'mcp.docs.search', 'args': {'q': 'theme'}, 'content': 'theme doc'},
                                    ],
                                },
                                {
                                    'round': 2,
                                    'mode': 'native',
                                    'assistant': {'content': '', 'tool_calls': [
                                        {'id': 'ct3', 'function': {'name': 'terminal', 'arguments': '{"command":"Get-Content ui.js -TotalCount 5"}'}},
                                    ]},
                                    'results': [
                                        {'tool_call_id': 'ct3', 'name': 'terminal', 'args': {'command': 'Get-Content ui.js -TotalCount 5'}, 'exitCode': 0, 'reviewSource': 'rule', 'reviewCode': 'ALLOW_READONLY', 'content': 'ok'},
                                    ],
                                },
                            ],
                        },
                    },
                ]
            cdp.eval_js('poll()')
            time.sleep(0.15)
            ct_ui = cdp.eval_js("""(async () => {
              const ct = document.getElementById('chatTools');
              const ag = document.getElementById('agent');
              const btn = document.getElementById('contextButton');
              ag.checked = false;
              ag.dispatchEvent(new Event('change'));
              const initDisabled = ct.disabled;
              ct.checked = true;
              ct.dispatchEvent(new Event('change'));
              const ctTitle = btn.title;
              ag.checked = true;
              ag.dispatchEvent(new Event('change'));
              const disabledWithAgent = ct.disabled;
              ag.checked = false;
              ag.dispatchEvent(new Event('change'));
              const reEnabled = !ct.disabled;

              // Send with chatTools=true
              document.getElementById('input').value = 'explore readonly';
              await act('send');
              await new Promise(r => setTimeout(r, 80));

              const traceEl = document.querySelector('.chat-trace');
              const collapsedByDefault = traceEl ? !traceEl.open : null;
              const sumText = traceEl?.querySelector('summary')?.textContent || '';
              if (traceEl) traceEl.open = true;
              const expandedHints = [...(traceEl?.querySelectorAll('.tl-hint') || [])].map(x => x.textContent);

              // Open context pane then click handoff button to verify switch back to Chat + extraction + #agent checked
              document.getElementById('contextButton').click();
              const handoffBtns = [...document.querySelectorAll('.handoff-agent-btn')];
              handoffBtns[0].click();
              const chatVisible = !document.getElementById('chat').hidden;
              const ctxHidden = document.getElementById('contextPane').hidden;
              const inputVal = document.getElementById('input').value;
              const agentAfterHandoff = document.getElementById('agent').checked;
              const ctDisabledAfterHandoff = document.getElementById('chatTools').disabled;
              const activeId = document.activeElement?.id || '';
              return {
                initDisabled, ctTitle, disabledWithAgent, reEnabled,
                collapsedByDefault, sumText, expandedHints,
                chatVisible, ctxHidden, inputVal, agentAfterHandoff, ctDisabledAfterHandoff, activeId,
              };
            })()""")
            assert not ct_ui['initDisabled'] and ct_ui['disabledWithAgent'] and ct_ui['reEnabled'], ct_ui
            assert 'Chat（工具），含工具定义' in ct_ui['ctTitle'], ct_ui
            assert ct_ui['collapsedByDefault'] is True, ct_ui
            assert '已探查 2 轮 · 3 次只读调用' in ct_ui['sumText'], ct_ui
            assert any('规则预检 · 放行' in h for h in ct_ui['expandedHints']) and any('ALLOW_READONLY' in h for h in ct_ui['expandedHints']), ct_ui['expandedHints']
            assert ct_ui['chatVisible'] and ct_ui['ctxHidden'], ct_ui
            assert '# 任务卡：修复主题样式' in ct_ui['inputVal'] and '你可以确认后执行' not in ct_ui['inputVal'], ct_ui
            assert ct_ui['agentAfterHandoff'] is True and ct_ui['ctDisabledAfterHandoff'] is True, ct_ui
            assert ct_ui['activeId'] == 'input', ct_ui
            send_posts = [x for x in post_log if isinstance(x, dict) and x.get('path') == '/send']
            assert len(send_posts) == 1 and send_posts[0]['data'].get('chatTools') is True and send_posts[0]['data'].get('agent') is False, send_posts

            # Verify zero console.error / uncaught exceptions
            bad_events = [
                ev for ev in cdp.events
                if (ev.get('method') == 'Runtime.consoleAPICalled' and ev.get('params', {}).get('type') == 'error')
                or ev.get('method') == 'Runtime.exceptionThrown'
            ]
            assert not bad_events, f'Browser console/runtime errors detected: {bad_events}'
            print('PASS | Headless Chrome UI test: inline timeline, fold, pause card, poll state/scroll/draft preservation, 1280x720 & 960x520 dark/light, zero console errors')
        finally:
            cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        server.shutdown()
        profile_dir.cleanup()


if __name__ == '__main__':
    main()
