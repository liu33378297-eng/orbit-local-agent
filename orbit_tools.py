"""Local tools. Only the orchestrator decides permissions, never tool arguments."""
from contextlib import contextmanager, nullcontext
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import queue
import re
import subprocess
import threading
import time
import orbit_files
import orbit_mcp
import orbit_plugins
import orbit_review

BASE = Path(__file__).resolve().parent
WORK = BASE / 'workspace'
WORK.mkdir(exist_ok=True)
SHELL = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
MODES = {'allow':'放行', 'human':'人工审核', 'review':'模型审核', 'explain':'模型解释命令'}
MCP_TRUST_LABELS = {'confirm':'人工确认', 'allowReadOnly':'只读放行', 'review':'模型审核', 'allow':'信任放行'}
CHAT_DOC_EXTS = frozenset({'.md', '.txt'})
CHAT_DOC_WRITE_TOOLS = frozenset({'write_file', 'replace_text', 'apply_patch'})
READONLY_FORBIDDEN_TOOLS = frozenset({
    'undo', 'rollback', 'restore',
    'stage', 'unstage', 'commit', 'new_branch', 'switch_branch',
    'progress',
})


def is_chat_doc_write_allowed(name, args):
    if name not in CHAT_DOC_WRITE_TOOLS or not isinstance(args, dict):
        return False
    p = str(args.get('path') or '').strip()
    return Path(p).suffix.lower() in CHAT_DOC_EXTS
VERSION = '2025-06-18'
OFFLINE_ACCESS_HINT = (
    '离线终端只能使用 work:/ 中已配置的临时快照，无法访问项目外的主机磁盘。'
    '请让用户将材料放入项目工作区并用相对路径读取，或提供只读附件。'
    '需要在终端处理时，可请用户将指定文件加入快照。'
)
MISSING_PATH = re.compile(
    r'''(?:cannot find path|could not find (?:file|a part of the path)|找不到路径|未能找到文件|找不到文件)[ \t]*[:：]?[ \t]*'''
    r'''(?:'([^'\r\n]+)'|"([^"\r\n]+)"|“([^”\r\n]+)”|‘([^’\r\n]+)’|([^\r\n]+?)(?=\s+because\b|[，,。]|\r?$))''',
    re.IGNORECASE | re.MULTILINE,
)


def offline_failure_hint(output, *workspace_roots):
    exit_code=re.match(r'^退出码 (-?\d+)\b',output)
    if not exit_code or int(exit_code[1])==0:
        return ''
    if re.search(r'access (?:is )?denied|unauthorizedaccess|拒绝访问|访问(?:被)?拒绝|0x80070005',output,re.I):
        return OFFLINE_ACCESS_HINT
    roots=[PureWindowsPath(ntpath.normpath(root)) for root in workspace_roots if root]
    for match in MISSING_PATH.finditer(output):
        path=PureWindowsPath(ntpath.normpath(next(x for x in match.groups() if x is not None).strip()))
        if path.is_absolute() and not any(path.is_relative_to(root) for root in roots):
            return '该路径可能在沙箱中不可见，也可能确实不存在。'+OFFLINE_ACCESS_HINT
    return ''


def spawn(args):
    return subprocess.Popen(args, cwd=WORK, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def finish(p):
    if p.poll() is None:
        subprocess.run([str(Path(os.environ['SystemRoot']) / 'System32/taskkill.exe'),
                        '/T', '/F', '/PID', str(p.pid)], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
        if p.poll() is None:
            p.kill()
    p.wait()
    for stream in (p.stdin,p.stdout):
        if stream:
            stream.close()


def bounded(p, callback, check, seconds=45):
    result = queue.Queue()
    def runner():
        try:
            result.put((True, callback()))
        except Exception as exc:
            result.put((False, exc))
    threading.Thread(target=runner, daemon=True).start()
    deadline = time.monotonic()+seconds
    try:
        while time.monotonic()<deadline:
            check()
            try:
                ok, value = result.get(timeout=.1)
            except queue.Empty:
                continue
            if not ok:
                raise value
            return value
        raise TimeoutError('工具运行超时')
    finally:
        finish(p)


def shell(command, check):
    check()
    prefix = "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); $ErrorActionPreference='Stop';\n"
    p = subprocess.Popen([str(SHELL), '-NoLogo','-NoProfile','-NonInteractive','-Command',prefix+command],
                         cwd=WORK, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
    def collect():
        data = p.stdout.read(32769)
        if len(data)>32768:
            return '输出超过 32 KiB，已中止\n'+data[:32768].decode('utf8','replace')
        return f'退出码 {p.wait()}\n'+data.decode('utf8','replace')
    return bounded(p, collect, check, 60)


def local_file(name, content=None, start=1, lines=160, char_limit=12000):
    path = Path(name)
    if not name or path.anchor or ':' in name or '..' in path.parts or any(
            os.path.isreserved(x) if hasattr(os.path,'isreserved') else Path(x).is_reserved()
            for x in path.parts):
        raise ValueError('需要工作区内的相对文件名')
    dest = (WORK/path).resolve()
    if not dest.is_relative_to(WORK.resolve()) or dest == WORK.resolve():
        raise ValueError('文件超出工作区')
    if dest.exists() and (not dest.is_file() or dest.stat().st_nlink>1):
        raise ValueError('只允许普通文件')
    if content is None:
        if type(start)!=int or type(lines)!=int or start<1 or not 1<=lines<=500:
            raise ValueError('start 从 1 开始，lines 取 1–500')
        import itertools
        with dest.open('r',encoding='utf-8-sig') as f:
            result=[]
            size=0
            for i,line in enumerate(itertools.islice(f,start-1,start+lines),start):
                if i>=start+lines or (result and size+len(line)>char_limit):
                    return ''.join(result)+f'\n[还有内容，请从第 {i} 行继续]'
                result.append(line[:char_limit]+('…[单行截断]' if len(line)>char_limit else ''))
                size+=len(line)
            return ''.join(result)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding='utf8')
    return f'已写入 {name}，{len(content)} 字符'


def mcp_config():
    path = BASE/'mcp.json'
    if not path.exists():
        return {}
    return json.loads(path.read_text('utf-8-sig'))['mcpServers']


def mcp(entry, check, tool=None, arguments=None):
    """One trusted local stdio server session per list or call."""
    check()
    program = Path(entry['command'])
    if not program.is_absolute() or program.suffix.lower() != '.exe':
        raise ValueError('MCP command 需要 .exe 绝对路径')
    p = spawn([str(program), *entry.get('args',[])])
    def send(payload):
        p.stdin.write((json.dumps(dict(jsonrpc='2.0', **payload))+'\n').encode())
        p.stdin.flush()
    def rpc(i, method, params):
        send(dict(id=i, method=method, params=params))
        while True:
            line = p.stdout.readline(1048577)
            if not line or len(line)>1048576:
                raise ValueError('MCP 连接已断开或响应过大')
            obj = json.loads(line)
            if 'method' in obj:
                if 'id' in obj:
                    if obj['method']=='ping':
                        send(dict(id=obj['id'],result={}))
                    else:
                        send(dict(id=obj['id'],error=dict(code=-32601,message='Not supported')))
                continue
            if obj.get('id')==i:
                if 'error' in obj:
                    raise ValueError(str(obj['error'])[:500])
                return obj['result']
    def session():
        hello = rpc(1,'initialize',dict(protocolVersion=VERSION,capabilities={},
                                        clientInfo=dict(name='Orbit',version='2.0')))
        if hello.get('protocolVersion')!=VERSION:
            raise ValueError('MCP 服务需要支持 '+VERSION)
        send(dict(method='notifications/initialized'))
        if tool:
            return json.dumps(rpc(2,'tools/call',dict(name=tool,arguments=arguments)),ensure_ascii=False)[:65536]
        return rpc(2,'tools/list',{})['tools']
    return bounded(p,session,check)


def _run_review_prompt(instruction, payload, mode, complete, ctx=None, max_output=None, size_fn=None,
                       messages=None, boundary=None, return_decision=False):
    explain = mode=='explain'
    if messages is None:
        messages = [dict(role='system',content=instruction),dict(role='user',content=payload)]
    est = size_fn or (lambda text: max(1, (len(text.encode('utf8')) + 2) // 3))
    input_tokens = est(json.dumps(messages, ensure_ascii=False)) + 64
    ctx_limit = int(ctx) if isinstance(ctx, int) and ctx > 0 else 4096
    ctx_left = ctx_limit - input_tokens
    if ctx_left < 64:
        raise ValueError('审核模型可用上下文不足，未执行命令，请增大审核模型上下文或缩短命令')
    if explain:
        schema=dict(type='object',properties={k:dict(type='string') for k in ('effect','risk')},
                    required=['effect','risk'],additionalProperties=False)
        target = ctx_left if max_output == 0 else min(int(max_output or 1536), ctx_left)
        limit1 = max(64, target)
        try:
            raw = complete(messages, schema=schema, limit=limit1)
        except Exception as exc:
            if getattr(exc, 'kind', '') == 'length' and ctx_left > limit1:
                limit2 = min(ctx_left, max(limit1 * 2, limit1 + 512))
                try:
                    raw = complete(messages, schema=schema, limit=limit2)
                except Exception as exc2:
                    raise ValueError('命令解释输出被截断，未执行；请增大审核模型输出上限或改用人工审核：'+str(exc2)) from exc2
            elif getattr(exc, 'kind', '') == 'empty':
                raise ValueError('模型未返回有效解释正文（可能思考内容占满输出），未执行；请切换审核模型或改用人工审核') from exc
            elif isinstance(exc, TimeoutError):
                raise TimeoutError('命令解释超时，未执行：'+str(exc)) from exc
            elif getattr(exc, 'kind', '') == 'length':
                raise ValueError('命令解释输出被截断且无剩余上下文空间，未执行；请增大上下文或改用人工审核') from exc
            else:
                raise ValueError('命令解释失败，未执行：'+str(exc)) from exc
        try:
            info = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError('模型解释输出不是合法 JSON，未执行；请重试或改用人工审核') from exc
        if (type(info) is not dict or set(info) != {'effect', 'risk'}
                or not all(isinstance(info.get(k), str) and info[k].strip() for k in ('effect', 'risk'))):
            raise ValueError('模型未提供完整解释，未执行')
        note = '作用：'+info['effect'].strip()+'\n风险：'+info['risk'].strip()
        if return_decision:
            return orbit_review.ReviewDecision(allowed=False, source='model', code='EXPLAIN', reason=note)
        return False, note
    schema = dict(
        type='object',
        properties=dict(
            verdict=dict(type='string',enum=['ALLOW','DENY']),
            reason=dict(type='string'),
            code=dict(type='string'),
            suggestion=dict(type='string'),
        ),
        required=['verdict','reason'],
        additionalProperties=False,
    )
    review_limit = max(64, ctx_left if max_output == 0 else min(int(max_output or 512), ctx_left))
    raw = complete(messages, schema=schema, limit=review_limit)
    decision = orbit_review.parse_verdict_json(raw, boundary=boundary)
    return decision if return_decision else (decision.allowed, decision.reason)


def review(command, mode, complete, custom='', cwd=None, replace=False, ctx=None, max_output=None, size_fn=None,
           policy=None, registered_validation='', task_scope_summary='', return_decision=False, referenced_scripts=None):
    # Explicitly separate messages. No history, user goal, tools, or prior verdicts.
    messages, boundary = orbit_review.build_terminal_review_messages(
        command, cwd or str(WORK), mode, policy, custom=custom, replace=replace,
        registered_validation=registered_validation, task_scope_summary=task_scope_summary,
        referenced_scripts=referenced_scripts,
    )
    return _run_review_prompt(
        '', '', mode, complete, ctx=ctx, max_output=max_output, size_fn=size_fn,
        messages=messages, boundary=boundary, return_decision=return_decision,
    )


def review_file(op, path, diff_preview, complete, custom='', replace=False, ctx=None, max_output=None, size_fn=None,
                policy=None, registered_validation='', task_scope_summary='', return_decision=False):
    messages, boundary = orbit_review.build_file_review_messages(
        op, path, diff_preview, policy, custom=custom, replace=replace,
        registered_validation=registered_validation, task_scope_summary=task_scope_summary,
    )
    return _run_review_prompt(
        '', '', 'review', complete, ctx=ctx, max_output=max_output, size_fn=size_fn,
        messages=messages, boundary=boundary, return_decision=return_decision,
    )


def review_mcp(alias, tool_name, arguments, tool_meta, mode, complete, custom='', replace=False, ctx=None,
               max_output=None, size_fn=None, policy=None, registered_validation='', task_scope_summary='',
               return_decision=False):
    # Explicitly separate messages. No history, user goal, memory, or prior verdicts.
    messages, boundary = orbit_review.build_mcp_review_messages(
        alias, tool_name, arguments, tool_meta, mode, policy, custom=custom, replace=replace,
        registered_validation=registered_validation, task_scope_summary=task_scope_summary,
    )
    return _run_review_prompt(
        '', '', mode, complete, ctx=ctx, max_output=max_output, size_fn=size_fn,
        messages=messages, boundary=boundary, return_decision=return_decision,
    )


class Tools:
    def __init__(self, state, check, complete, confirm):
        self.state, self.check, self.complete, self.confirm = state, check, complete, confirm
        self.remote = {}
        self._readonly_enforced = False
        self._events_lock = threading.RLock()
        self.mcp_mgr = orbit_mcp.MCPManager(BASE / 'mcp.json', WORK)
        self.state['mcpServers'] = self.mcp_mgr.status()

    @contextmanager
    def readonly_session(self):
        prev = self._readonly_enforced
        self._readonly_enforced = True
        try:
            yield
        finally:
            self._readonly_enforced = prev

    @staticmethod
    def _is_mcp_readonly_meta(tool_item):
        if not isinstance(tool_item, dict):
            return False
        annotations = tool_item.get('annotations')
        if isinstance(annotations, dict) and annotations.get('readOnlyHint') is True:
            return True
        return tool_item.get('readOnlyHint') is True

    def is_chat_readonly_mcp_allowed(self, name):
        if name not in self.remote:
            return False
        alias, tool_item = self.remote[name]
        if self._is_mcp_readonly_meta(tool_item):
            return True
        mgr = getattr(self, 'mcp_mgr', None)
        servers = mgr.servers() if mgr and hasattr(mgr, 'servers') else {}
        server_entry = servers.get(alias, {}) if isinstance(servers, dict) else {}
        return orbit_mcp.trust_policy(server_entry) == 'allow'

    def _sync_mcp_state(self):
        self.remote = dict(self.mcp_mgr.tools)
        self.state['mcp'] = list(self.remote)
        self.state['mcpServers'] = self.mcp_mgr.status()

    def discover(self, alias=None):
        self.mcp_mgr.cwd = WORK
        try:
            self.mcp_mgr.discover(self.check, target_alias=alias)
        finally:
            self._sync_mcp_state()

    def reconnect_mcp(self, alias):
        self.mcp_mgr.cwd = WORK
        try:
            self.mcp_mgr.reconnect(alias, self.check)
        finally:
            self._sync_mcp_state()

    def close_mcp(self):
        self.mcp_mgr.close_all()
        self._sync_mcp_state()

    def save_mcp(self, servers):
        self.mcp_mgr.save_servers(servers)
        self._sync_mcp_state()

    def _review_context(self, rt, readonly_enforced=False):
        policy = orbit_review.normalize_policy(self.state.get('policy'))
        val_cmd = ''
        scope_summary = ''
        if rt and getattr(rt, 'tasks', None) and getattr(rt.tasks, 't', None):
            val_cmd = rt.tasks._validation_command()
            scope_summary = (rt.tasks.t.get('prompt') or '')[:400]
        ext = self.state.get('externalTask') or {}
        if isinstance(ext, dict) and ext.get('taskScopeSummary'):
            scope_summary = str(ext['taskScopeSummary'])[:400]
        elif isinstance(ext, dict) and ext.get('title') and not scope_summary:
            scope_summary = str(ext['title'])[:400]
        if readonly_enforced:
            policy['reviewProfile'] = 'readonly'
            policy['writeScopes'] = ''
            policy['commandAllow'] = ''
            val_cmd = ''
            if not scope_summary:
                scope_summary = '只读对话探查（readonly）'
        return policy, val_cmd, scope_summary

    def _apply_review_decision(self, event, decision, started):
        event['reviewSource'] = decision.source
        event['reviewCode'] = decision.code
        event['reviewSuggestion'] = decision.suggestion
        event['reviewAllowedScope'] = decision.allowed_scope
        event['reviewDurationMs'] = max(0, round((time.monotonic() - started) * 1000))
        event['note'] = decision.reason
        if decision.source == 'rule':
            event['reviewer'] = 'policy-engine'
        if not decision.allowed:
            event['status'] = '规则拦截' if decision.source == 'rule' else '模型拒绝'
        return decision.allowed

    def _run_model_review(self, event, rt, mode, reviewer_fn):
        if not self.state.get('active') and not (rt and self.state.get('routes', {}).get('review')):
            raise ValueError('请先加载模型，再提交审核。没有执行命令。')
        self.state['phase'] = event['status'] = MODES[mode] + '中'
        if rt and getattr(rt.tasks, 'live', False) and hasattr(rt.tasks, 'set_progress_stage'):
            rt.tasks.set_progress_stage(
                'reviewing', MODES[mode] + '中',
                current_tool=event.get('name', ''),
                pending_action=rt.tasks.format_pending_action(event.get('name', ''), event.get('args', '')),
            )
        started = time.monotonic()
        if rt:
            policy = self.state.get('policy', {})
            ctx_mgr = rt.a.summary_engine('review') if hasattr(rt.a, 'summary_engine') else nullcontext()
            with ctx_mgr:
                active_cfg = self.state.get('active') or {}
                event['reviewer'] = active_cfg.get('model', '')
                r_preset = self.state.get('routes', {}).get('review')
                r_max = None
                if r_preset and r_preset in self.state.get('presets', {}):
                    r_max = (self.state['presets'][r_preset].get('sampling') or {}).get('maxOutput')
                result = reviewer_fn(
                    policy.get('prompt', ''), policy.get('replacePrompt', False),
                    active_cfg.get('ctx'), r_max, getattr(rt.a, 'size', None),
                )
        else:
            active_cfg = self.state.get('active') or {}
            if active_cfg.get('model'):
                event['reviewer'] = active_cfg['model']
            result = reviewer_fn('', False, active_cfg.get('ctx'), None, None)
        self.check()
        if isinstance(result, orbit_review.ReviewDecision):
            return self._apply_review_decision(event, result, started)
        allowed, note = result
        event['note'] = note
        event['reviewSource'] = 'model'
        event['reviewDurationMs'] = max(0, round((time.monotonic() - started) * 1000))
        return allowed

    def _review_terminal(self, command, event, rt, mode, readonly_enforced=False):
        policy, val_cmd, scope_summary = self._review_context(rt, readonly_enforced=readonly_enforced)
        workspace_root = str(rt.files.root) if (rt and getattr(rt, 'files', None)) else (self.state.get('workspace') or str(WORK))
        if mode == 'review' and (readonly_enforced or rt is not None or 'policy' in self.state):
            started = time.monotonic()
            dec = orbit_review.precheck_terminal(command, workspace_root, policy, registered_validation=val_cmd)
            if dec is not None:
                return self._apply_review_decision(event, dec, started)
        scripts = orbit_review.extract_referenced_scripts(command, workspace_root, policy)
        return self._run_model_review(
            event, rt, mode,
            lambda custom, replace, ctx, max_output, size_fn: review(
                command, mode, self.complete, custom, event.get('scope'),
                replace, ctx=ctx, max_output=max_output, size_fn=size_fn,
                policy=policy, registered_validation=val_cmd, task_scope_summary=scope_summary,
                return_decision=True, referenced_scripts=scripts,
            ),
        )

    def _review_file(self, op, args, diff, event, rt):
        policy, val_cmd, scope_summary = self._review_context(rt)
        started = time.monotonic()
        path = args.get('path', '') if isinstance(args, dict) else ''
        event.update(diff=diff, mode='模型审核')
        dec = orbit_review.precheck_file(op, path, diff, policy)
        if dec is not None:
            allowed = self._apply_review_decision(event, dec, started)
            if not allowed:
                event['status'] = '模型拒绝'
            return allowed
        allowed = self._run_model_review(
            event, rt, 'review',
            lambda custom, replace, ctx, max_output, size_fn: review_file(
                op, path, diff, self.complete, custom=custom, replace=replace,
                ctx=ctx, max_output=max_output, size_fn=size_fn,
                policy=policy, registered_validation=val_cmd, task_scope_summary=scope_summary,
                return_decision=True,
            ),
        )
        if not allowed:
            event['status'] = '模型拒绝'
        return allowed

    def _review_mcp_call(self, alias, tool_name, arguments, tool_meta, event, rt, mode, readonly_enforced=False):
        policy, val_cmd, scope_summary = self._review_context(rt, readonly_enforced=readonly_enforced)
        if mode == 'review':
            started = time.monotonic()
            dec = orbit_review.precheck_mcp(alias, tool_name, arguments, tool_meta, policy)
            if dec is not None:
                return self._apply_review_decision(event, dec, started)
        return self._run_model_review(
            event, rt, mode,
            lambda custom, replace, ctx, max_output, size_fn: review_mcp(
                alias, tool_name, arguments, tool_meta, mode, self.complete,
                custom=custom, replace=replace, ctx=ctx, max_output=max_output, size_fn=size_fn,
                policy=policy, registered_validation=val_cmd, task_scope_summary=scope_summary,
                return_decision=True,
            ),
        )

    def run(self, name, args, mode, terminal='主终端', background=False, readonly_enforced=False):
        rt=getattr(self,'runtime',None)
        if mode not in MODES or not isinstance(args,dict):
            raise ValueError('工具参数无效')
        self.check()
        enforced = bool(readonly_enforced or getattr(self, '_readonly_enforced', False))
        if enforced:
            if name in READONLY_FORBIDDEN_TOOLS or (isinstance(name, str) and name.startswith('plugin.')):
                raise PermissionError(f'Chat 工具模式禁止执行此操作或插件工具: {name}')
            if name in CHAT_DOC_WRITE_TOOLS and not is_chat_doc_write_allowed(name, args):
                raise PermissionError(f'Chat 工具模式仅允许写入 .md / .txt 文档或任务卡，禁止修改代码或配置: {args.get("path", "")}')
            if name in self.remote:
                if not self.is_chat_readonly_mcp_allowed(name):
                    raise PermissionError(f'只读探查模式禁止调用未声明 readOnlyHint=true 且未设为信任放行的 MCP 工具: {name}')
                mode = 'review'
            elif name == 'terminal':
                mode = 'review'
        started = time.monotonic()
        event = dict(time=time.time(),name=name, args=args, mode=MODES[mode] if name=='terminal' else '工作区',
                     status='准备中', note='', output='', durationMs=0)
        with self._events_lock:
            self.state['events'] = [*self.state.get('events', [])[-19:], event]
        try:
            if name in ('search_transcript','read_transcript'):
                output=self.transcript.run(name,args)
            elif name=='terminal':
                command = args['command']
                if ('command' not in args or not set(args)<={'command','host','reason'} or not isinstance(command,str) or not command.strip()
                    or len(command)>6000 or any(ord(c)<32 and c not in '\t\n\r' for c in command)
                    or any(c in command for c in '\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069')):
                    raise ValueError('命令无效或超过 6000 字符')
                host_requested = bool(args.get('host'))
                host_reason = str(args.get('reason') or '').strip()[:300]
                host_escalation = False
                if rt:
                    policy=self.state['policy']
                    if policy['shell']=='off':
                        raise PermissionError('项目终端已关闭')
                    host_escalation = host_requested and policy['shell']=='offline'
                    fresh=mode in ('review','explain') or rt.tasks.live or host_escalation
                    key='主机提权' if host_escalation else (('Agent' if rt.tasks.live else '审核') if fresh else terminal)
                    if not fresh and key in ('Agent','审核','主机提权'):
                        raise ValueError('终端名保留')
                    cwd=self.state['terminals'].get(key,{}).get('cwd') if not fresh else None
                    scope='⚠ 临时主机提权（仅本次）· 当前用户文件与网络权限' if host_escalation else ('AppContainer · 无网络能力，临时快照' if policy['shell']=='offline' else '主机 · 当前用户文件与网络权限')
                    event.update(terminal=key,background=background is True,fresh=fresh,
                        scope=scope+' · '+key+(' · 后台' if background else ' · 前台')+' · '+(cwd or rt.start_dir(key,fresh))+(' · '+policy['snapshot'] if (policy['shell']=='offline' and not host_escalation) else ''))
                    if host_escalation:
                        event['hostEscalation']=True
                if host_escalation:
                    if mode in ('review','explain') or enforced:
                        pol, val_cmd, _ = self._review_context(rt, readonly_enforced=enforced)
                        workspace_root = str(rt.files.root) if (rt and getattr(rt, 'files', None)) else (self.state.get('workspace') or str(WORK))
                        dec = orbit_review.precheck_terminal(command, workspace_root, pol, registered_validation=val_cmd)
                        if dec is not None and not dec.allowed:
                            self._apply_review_decision(event, dec, time.monotonic())
                            event['status']='规则拦截'
                            return None
                    event['mode']='主机提权'
                    event['reviewSource']='human'
                    event['note']=f'⚠ 模型申请临时主机权限（仅本次生效，项目仍保持 AppContainer 隔离）：{host_reason or "未填写原因"}'
                    if not self.confirm(event):
                        event['status']='人工拒绝'
                        return None
                else:
                    if mode in ('review','explain'):
                        allowed = self._review_terminal(command, event, rt, mode, readonly_enforced=enforced)
                        if mode=='review' and not allowed:
                            event['status']='规则拦截' if event.get('reviewSource')=='rule' else '模型拒绝'
                            return None
                    if mode in ('human','explain') and not self.confirm(event):
                        event['status']='人工拒绝'
                        event.setdefault('reviewSource','human')
                        return None
                self.check()
                self.state['phase'] = event['status'] = '执行中'
                if rt and getattr(rt.tasks, 'live', False) and hasattr(rt.tasks, 'set_progress_stage'):
                    rt.tasks.set_progress_stage('tool_running', '工具执行中', current_tool='terminal', pending_action=rt.tasks.format_pending_action('terminal', args))
                try:
                    output = rt.execute(command,event) if rt else shell(command,self.check)
                except PermissionError as exc:
                    if rt and policy['shell']=='offline' and not host_escalation:
                        raise PermissionError(f'{exc}\n{OFFLINE_ACCESS_HINT}') from None
                    raise
                if rt and background:
                    return output
                if rt and policy['shell']=='offline' and not host_escalation:
                    shell_process=getattr(rt,'shells',{}).get(key)
                    hint=offline_failure_hint(output,self.state.get('workspace'),getattr(shell_process,'snapshot_root',None))
                    if hint:
                        output+='\n'+hint
            elif rt and name=='https_get':
                import orbit_network
                parsed=orbit_network.validate(args['url'],self.state['policy']['domains'].lower().split())
                event['note']='将由主机向此完整地址发送一次 HTTPS GET，不附加身份信息，响应将交给模型。'
                if not self.confirm(event):
                    event['status']='人工拒绝'
                    return None
                self.check()
                output=orbit_network.fetch(parsed)
            elif rt and name in ('read_file','write_file','replace_text','apply_patch','search_files','list_dir','git_diff','git_status','undo','rollback','restore','stage','unstage','commit','new_branch','switch_branch'):
                output=rt.edit(name,args,event,mode=mode)
                if output is None:
                    if event.get('status') not in ('规则拦截','模型拒绝','人工拒绝'):
                        event['status']='人工拒绝'
                        event.setdefault('reviewSource','human')
                    return None
            elif name in ('list_dir','search_files','git_status','git_diff'):
                self.check()
                pol = orbit_review.normalize_policy(self.state.get('policy'))
                output = orbit_files.Files(Path(self.state.get('workspace') or WORK), pol, [], lambda: None).run(name, args, None, None)
            elif name in ('read_file','write_file'):
                if name=='write_file':
                    if not isinstance(args['content'],str):
                        raise ValueError('缺少文件内容')
                    event['note']='写入 UTF-8 文件，已有文件将被覆盖。'
                    if not self.confirm(event):
                        event['status']='人工拒绝'
                        return None
                elif enforced and (self.state.get('policy') or {}).get('files') == 'off':
                    raise PermissionError('项目文件访问已关闭')
                self.check()
                output = local_file(args['path'],args['content'] if name=='write_file' else None,
                                    args.get('start',1),args.get('lines',160),
                                    char_limit=max(12000,int((self.state.get('active') or {}).get('ctx') or 0)//4))
            elif name in self.remote:
                alias, tool_item = self.remote[name]
                server_entry = self.mcp_mgr.servers().get(alias, {})
                trust = orbit_mcp.trust_policy(server_entry)
                annotations = tool_item.get('annotations')
                read_only_hint = (isinstance(annotations, dict) and annotations.get('readOnlyHint') is True) or (tool_item.get('readOnlyHint') is True)
                event['mode'] = MODES[mode]
                event['scope'] = f'MCP · {alias} · {MCP_TRUST_LABELS[trust]}' + (' · readOnlyHint' if read_only_hint else '')
                event['note'] = '将参数传给已配置的 MCP 服务。'
                if mode == 'human':
                    if not self.confirm(event):
                        event['status'] = '人工拒绝'
                        return None
                elif mode == 'allow':
                    event['note'] = '放行模式：已直接传给已配置的 MCP 服务。'
                elif mode == 'explain':
                    if trust == 'review':
                        self._review_mcp_call(alias, tool_item.get('name', name), args, tool_item, event, rt, mode, readonly_enforced=enforced)
                    if not self.confirm(event):
                        event['status'] = '人工拒绝'
                        event.setdefault('reviewSource', 'human')
                        return None
                elif mode == 'review':
                    if trust == 'allow':
                        event['note'] = f'服务 {alias} 已配置信任放行，免确认执行。'
                    elif trust == 'allowReadOnly':
                        if read_only_hint:
                            event['note'] = f'服务 {alias} 已配置只读放行且工具声明 readOnlyHint=true，免确认执行。'
                        else:
                            event['note'] = f'服务 {alias} 仅信任只读工具，当前工具未声明 readOnlyHint=true，需人工确认。'
                            if not self.confirm(event):
                                event['status'] = '人工拒绝'
                                event.setdefault('reviewSource', 'human')
                                return None
                    elif trust == 'review':
                        allowed = self._review_mcp_call(alias, tool_item.get('name', name), args, tool_item, event, rt, mode, readonly_enforced=enforced)
                        if not allowed:
                            event['status'] = '规则拦截' if event.get('reviewSource') == 'rule' else '模型拒绝'
                            return None
                    else:
                        if not self.confirm(event):
                            event['status'] = '人工拒绝'
                            return None
                self.check()
                self.state['phase'] = event['status'] = '执行中'
                if rt and getattr(rt.tasks, 'live', False) and hasattr(rt.tasks, 'set_progress_stage'):
                    rt.tasks.set_progress_stage('tool_running', '工具执行中', current_tool=name, pending_action=rt.tasks.format_pending_action(name, args))
                try:
                    output = self.mcp_mgr.call(name, args, self.check)
                finally:
                    self._sync_mcp_state()
            elif isinstance(name,str) and name.startswith('plugin.'):
                pname=name[7:]
                spec=next((x for x in self.state.get('plugins',[]) if x.get('name')==pname and x.get('enabled')),None)
                if not spec:
                    raise PermissionError('插件未启用或未注册: '+pname)
                orbit_plugins.validate_args(args,spec['parameters'])
                event['note']='将在独立 Python 进程运行自定义插件。'
                if not self.confirm(event):
                    event['status']='人工拒绝'
                    return None
                if rt and getattr(rt.tasks, 'live', False) and hasattr(rt.tasks, 'set_progress_stage'):
                    rt.tasks.set_progress_stage('tool_running', '工具执行中', current_tool=name, pending_action=rt.tasks.format_pending_action(name, args))
                output = orbit_plugins.run_plugin(spec, args, WORK, self.check)
            else:
                raise ValueError('未注册工具 '+str(name))
            if isinstance(output,orbit_mcp.MCPResult) and output.is_error:
                event.update(status='失败',isError=True,output=getattr(output,'raw_text',None) or str(output))
            else:
                event.update(status='已完成',output=getattr(output,'raw_text',None) or output)
            return output
        except Exception as exc:
            event.update(status='已中止',output=str(exc)[:600])
            raise
        finally:
            event['durationMs'] = round((time.monotonic() - started) * 1000)
            if rt:
                event.pop('diff',None)
                if name in ('write_file','replace_text','apply_patch'):
                    event['args']={k:v if not isinstance(v,str) or len(v)<4000 else v[:4000]+'…' for k,v in args.items()}
                rt.audit()
