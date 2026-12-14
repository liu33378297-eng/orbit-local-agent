"""CLI worker bridge for dispatching task cards to a running Orbit instance and collecting acceptance evidence."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request


DEFAULT_URL = os.environ.get('ORBIT_URL', 'http://127.0.0.1:8765').rstrip('/')


class OrbitClient:
    """Thin HTTP client for Orbit's local control API."""

    def __init__(self, base_url=DEFAULT_URL):
        self.base_url = base_url.rstrip('/')
        self.host = self.base_url.split('://', 1)[-1]
        self._token = None

    def token(self):
        if self._token:
            return self._token
        with urllib.request.urlopen(self.base_url + '/', timeout=5) as resp:
            html = resp.read().decode('utf-8', 'replace')
        match = re.search(r'localToken\s*=\s*"([0-9a-f]{16,})"', html) or re.search(r"['\"]([0-9a-f]{32,})['\"]", html)
        if not match:
            raise RuntimeError('Unable to locate localToken in Orbit index HTML')
        self._token = match.group(1)
        return self._token

    def state(self):
        with urllib.request.urlopen(self.base_url + '/state', timeout=5) as resp:
            return json.loads(resp.read().decode('utf-8'))

    def post(self, action, payload, timeout=30):
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            f'{self.base_url}/{action.lstrip("/")}',
            data=data,
            headers={
                'Content-Type': 'application/json',
                'X-Local': self.token(),
                'Origin': self.base_url,
                'Host': self.host,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode('utf-8')
        except urllib.error.HTTPError as exc:
            body = exc.read(500).decode('utf-8', 'replace')
            raise RuntimeError(f'Orbit /{action} failed with HTTP {exc.code}: {body}') from exc
        result = json.loads(raw) if raw.strip() else {}
        if isinstance(result, dict) and result.get('error'):
            raise RuntimeError(result['error'])
        return result

    def wait_idle(self, timeout=60, poll_interval=0.4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.state()
            if not st.get('busy'):
                return st
            time.sleep(poll_interval)
        raise TimeoutError('Timed out waiting for Orbit to become idle')

    def chosen_config(self, st):
        if st.get('active'):
            return st['active']
        pref_cfg = (st.get('prefs') or {}).get('config')
        if pref_cfg:
            return pref_cfg
        models = st.get('models') or {}
        engines = st.get('engines') or []
        model = st.get('default') if st.get('default') in models else next(iter(models), '')
        engine = next((e for e in engines if e.startswith('ROCm')), engines[0] if engines else '')
        if not model or not engine:
            raise RuntimeError('No active model or scanned local model/engine available in Orbit')
        return {'model': model, 'engine': engine, 'ctx': 32768, 'layers': 99, 'fa': 'auto'}


def build_report(st, event_offset=0):
    """Extract a compact acceptance bundle from Orbit /state."""
    task = st.get('task') or {}
    history = st.get('history') or []
    last_assistant = None
    for msg in reversed(history):
        if msg.get('role') == 'assistant':
            last_assistant = {
                'content': msg.get('content', ''),
                'reasoning': msg.get('reasoning', ''),
            }
            break
    events = st.get('events') or []
    recent_events = [
        {
            'name': e.get('name'),
            'status': e.get('status'),
            'mode': e.get('mode'),
            'durationMs': e.get('durationMs'),
            'isError': bool(e.get('isError')),
            'scope': e.get('scope', ''),
            'args': e.get('args'),
            'output': (e.get('output') or '')[:1200],
        }
        for e in events[event_offset:]
    ]
    return {
        'sessionId': st.get('sessionId'),
        'sessionTitle': st.get('sessionTitle'),
        'workspace': st.get('workspace'),
        'error': st.get('error') or '',
        'externalTask': st.get('externalTask'),
        'taskProgress': st.get('taskProgress'),
        'task': {
            'id': task.get('id'),
            'status': task.get('status'),
            'mode': task.get('mode'),
            'reason': task.get('reason'),
            'rounds': task.get('rounds'),
            'tools': task.get('tools'),
            'errors': task.get('errors'),
            'verifyErrors': task.get('verifyErrors'),
            'tokens': task.get('tokens'),
            'seconds': task.get('seconds'),
            'proof': task.get('proof'),
            'pending': task.get('pending'),
            'liveProgress': task.get('liveProgress'),
            'plan': task.get('plan'),
            'log': task.get('log'),
        } if task else None,
        'assistantReply': last_assistant,
        'events': recent_events,
        'mcpServers': [
            {
                'alias': m.get('alias'),
                'status': m.get('status'),
                'callCount': m.get('callCount'),
                'lastError': m.get('lastError'),
            }
            for m in (st.get('mcpServers') or [])
        ],
        'undoCount': st.get('undoCount', 0),
    }


def wait_task(client, timeout=600, event_offset=0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = client.state()
        task = st.get('task') or {}
        if not st.get('busy') and task.get('status') != '执行中':
            return build_report(st, event_offset=event_offset)
        if task.get('pending') and not st.get('busy'):
            return build_report(st, event_offset=event_offset)
        time.sleep(1.5)
    raise TimeoutError('Timed out waiting for Orbit task completion')


def cmd_status(client, _args):
    st = client.state()
    print(json.dumps({
        'baseUrl': client.base_url,
        'busy': st.get('busy'),
        'phase': st.get('phase'),
        'error': st.get('error'),
        'sessionId': st.get('sessionId'),
        'sessionTitle': st.get('sessionTitle'),
        'workspace': st.get('workspace'),
        'active': st.get('active'),
        'speed': st.get('speed'),
        'first': st.get('first'),
        'externalTask': st.get('externalTask'),
        'taskProgress': st.get('taskProgress'),
        'task': (st.get('task') or {}) and {
            'id': st['task'].get('id'),
            'status': st['task'].get('status'),
            'mode': st['task'].get('mode'),
            'reason': st['task'].get('reason'),
            'rounds': st['task'].get('rounds'),
            'tools': st['task'].get('tools'),
            'pending': st['task'].get('pending'),
        },
        'mcpServers': [
            {
                'alias': m.get('alias'),
                'status': m.get('status'),
                'callCount': m.get('callCount'),
                'lastError': m.get('lastError'),
            }
            for m in (st.get('mcpServers') or [])
        ],
    }, ensure_ascii=False, indent=2))


def _budget_from_args(args, resume=False):
    if getattr(args, 'unlimited', None) is True:
        return {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0}
    explicit = [getattr(args, k, None) for k in ('rounds', 'tools', 'seconds', 'tokens')]
    if getattr(args, 'unlimited', None) is None:
        if all(v is None for v in explicit):
            return {'rounds': 0, 'tools': 0, 'seconds': 0, 'tokens': 0}
        return {
            k: (getattr(args, k) if getattr(args, k) is not None else 0)
            for k in ('rounds', 'tools', 'seconds', 'tokens')
        }
    defaults = (
        {'rounds': 24, 'tools': 16, 'seconds': 600, 'tokens': 64000}
        if resume else
        {'rounds': 16, 'tools': 12, 'seconds': 600, 'tokens': 48000}
    )
    return {
        k: (getattr(args, k) if getattr(args, k) is not None else defaults[k])
        for k in ('rounds', 'tools', 'seconds', 'tokens')
    }


def cmd_run(client, args):
    prompt = Path(args.prompt_file).read_text('utf-8') if args.prompt_file else args.prompt
    prompt = (prompt or '').strip()
    if not prompt:
        raise ValueError('Task prompt cannot be empty')

    st = client.wait_idle(timeout=30)
    if args.project and args.project != st.get('projectId'):
        client.post('library', {'op': 'project', 'id': args.project, 'session': st['sessionId']})
        st = client.wait_idle(timeout=20)

    if args.connect_mcp:
        need_mcp = any(m.get('enabled') and m.get('status') != '已连接' for m in (st.get('mcpServers') or []))
        if need_mcp:
            client.post('mcp', {'op': 'discover', 'session': st['sessionId']})
            st = client.wait_idle(timeout=60)

    if args.new_session:
        client.post('library', {'op': 'new', 'session': st['sessionId']})
        st = client.wait_idle(timeout=20)
        if args.title:
            client.post('library', {'op': 'rename', 'id': st['sessionId'], 'name': args.title[:80], 'session': st['sessionId']})
            st = client.wait_idle(timeout=20)
    elif args.session and args.session != st.get('sessionId'):
        client.post('library', {'op': 'open', 'id': args.session, 'session': st['sessionId']})
        st = client.wait_idle(timeout=20)

    event_offset = len(st.get('events') or [])
    cfg = client.chosen_config(st)
    budget = _budget_from_args(args)
    delegation = {'source': args.source, 'title': args.title or prompt.splitlines()[0][:60]}
    if args.task_scope:
        delegation['taskScopeSummary'] = str(args.task_scope).strip()[:400]
    payload = {
        'session': st['sessionId'],
        'agent': True,
        'mode': args.mode,
        'text': prompt,
        'config': cfg,
        'sampling': st.get('sampling') or {},
        'budget': budget,
        'validation': args.validation or '',
        'delegation': delegation,
    }
    client.post('send', payload)
    if args.no_wait:
        print(json.dumps({'dispatched': True, 'sessionId': st['sessionId'], 'title': payload['delegation']['title']}, ensure_ascii=False, indent=2))
        return
    report = wait_task(client, timeout=args.timeout, event_offset=event_offset)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def cmd_resume(client, args):
    st = client.wait_idle(timeout=20)
    task = st.get('task') or {}
    if not task or task.get('status') != '已暂停':
        raise RuntimeError('No paused task in current session')
    event_offset = len(st.get('events') or [])
    payload = {
        'session': st['sessionId'],
        'id': task['id'],
        'reconciled': bool(args.reconciled),
        'config': client.chosen_config(st),
        'sampling': st.get('sampling') or {},
        'budget': _budget_from_args(args, resume=True),
    }
    client.post('resume', payload)
    report = wait_task(client, timeout=args.timeout, event_offset=event_offset)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def cmd_control(client, args):
    st = client.state()
    task = st.get('task') or {}
    if not task:
        raise RuntimeError('No task in current session')
    if args.op == 'cancel' and task.get('status') == '执行中':
        client.post('cancel', {'session': st['sessionId']})
    else:
        payload = {'session': st['sessionId'], 'id': task['id'], 'op': args.op}
        if args.op == 'inject':
            payload['text'] = args.text
        client.post('control', payload)
    print(json.dumps({'ok': True, 'op': args.op, 'taskId': task.get('id')}, ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Orbit worker CLI bridge')
    parser.add_argument('--url', default=DEFAULT_URL, help='Orbit server base URL')
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('status', help='Inspect current Orbit status')

    p_run = sub.add_parser('run', help='Dispatch a task card to Orbit')
    p_run.add_argument('--title', default='', help='Task card title shown on Orbit banner & session')
    p_run.add_argument('--source', default='Antigravity', help='Delegation source label')
    p_run.add_argument('--prompt', default='', help='Task card markdown/text prompt')
    p_run.add_argument('--prompt-file', default='', help='Path to a task card file')
    p_run.add_argument('--mode', default='review', choices=('human', 'review', 'explain', 'allow'))
    p_run.add_argument('--validation', default='', help='Optional pre-completion verification command')
    p_run.add_argument('--task-scope', default='', help='Optional short task scope summary for reviewer boundary card')
    p_run.add_argument('--project', default='', help='Target project ID')
    p_run.add_argument('--session', default='', help='Target session ID when reusing a session')
    p_run.add_argument('--new-session', dest='new_session', action='store_true', default=True)
    p_run.add_argument('--reuse-session', dest='new_session', action='store_false')
    p_run.add_argument('--no-connect-mcp', dest='connect_mcp', action='store_false', default=True)
    p_run.add_argument('--no-wait', action='store_true', default=False)
    p_run.add_argument('--unlimited', dest='unlimited', action='store_true', default=None, help='Track stats without round/tool/time/token caps (default)')
    p_run.add_argument('--finite', '--no-unlimited', dest='unlimited', action='store_false', help='Enable finite default caps instead of unlimited tracking')
    p_run.add_argument('--rounds', type=int, default=None)
    p_run.add_argument('--tools', type=int, default=None)
    p_run.add_argument('--seconds', type=int, default=None)
    p_run.add_argument('--tokens', type=int, default=None)
    p_run.add_argument('--timeout', type=int, default=1800)

    p_res = sub.add_parser('resume', help='Resume a paused Orbit task')
    p_res.add_argument('--reconciled', action='store_true', default=False)
    p_res.add_argument('--unlimited', dest='unlimited', action='store_true', default=None, help='Lift caps when resuming (default)')
    p_res.add_argument('--finite', '--no-unlimited', dest='unlimited', action='store_false', help='Apply finite default caps when resuming')
    p_res.add_argument('--rounds', type=int, default=None)
    p_res.add_argument('--tools', type=int, default=None)
    p_res.add_argument('--seconds', type=int, default=None)
    p_res.add_argument('--tokens', type=int, default=None)
    p_res.add_argument('--timeout', type=int, default=1800)

    p_ctl = sub.add_parser('control', help='Pause, cancel, or inject guidance into current task')
    p_ctl.add_argument('op', choices=('pause', 'cancel', 'inject'))
    p_ctl.add_argument('--text', default='')

    args = parser.parse_args(argv)
    client = OrbitClient(args.url)
    try:
        if args.cmd == 'status':
            cmd_status(client, args)
        elif args.cmd == 'run':
            cmd_run(client, args)
        elif args.cmd == 'resume':
            cmd_resume(client, args)
        elif args.cmd == 'control':
            cmd_control(client, args)
    except Exception as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
