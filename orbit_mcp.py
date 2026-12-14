"""Persistent stdio & Streamable HTTP MCP client manager with per-tool authorization."""
import json
import hmac
import math
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

VERSION = '2025-06-18'
TRUST_POLICIES = ('confirm', 'allowReadOnly', 'review', 'allow')
MAX_RESULT_CHARS = 65536


def trust_policy(entry):
    value = (entry or {}).get('trust', 'confirm')
    return value if isinstance(value, str) and value in TRUST_POLICIES else 'confirm'


def redact_secrets(text, secrets_list=None):
    raw=set(filter(None,secrets_list or ()))
    escaped={json.dumps(value,ensure_ascii=ascii_only)[1:-1] for value in raw for ascii_only in (False,True)}
    values=sorted(raw|escaped,key=len,reverse=True)
    text=str(text or '')
    return re.sub('|'.join(map(re.escape,values)),'***',text) if values else text


def redact_result(value, credentials):
    if isinstance(value,str):
        return redact_secrets(value,credentials)
    if isinstance(value,list):
        return [redact_result(item,credentials) for item in value]
    if isinstance(value,dict):
        return {redact_secrets(key,credentials):redact_result(item,credentials) for key,item in value.items()}
    return value


class MCPResult(str):
    """Text for display with an MCP error flag independent of clipping."""

    def __new__(cls, text, is_error=False, raw_text=None):
        result=super().__new__(cls,text)
        result.is_error=is_error
        result.raw_text=text if raw_text is None else raw_text
        return result

    @classmethod
    def from_payload(cls, payload, credentials):
        is_error=isinstance(payload,dict) and payload.get('isError') is True
        text=json.dumps(redact_result(payload,credentials),ensure_ascii=False)
        return cls(text[:8192],is_error,raw_text=text[:MAX_RESULT_CHARS])


def safe_error(exc, credentials):
    msg=redact_secrets(str(exc),credentials)
    if isinstance(exc,(PermissionError,TimeoutError,InterruptedError,ConnectionError)):
        return type(exc)(msg)
    return ValueError(msg)


def transport(entry):
    return entry.get('transport','http' if entry.get('url') else 'stdio')


def validate_http_url(url):
    parsed=urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or (parsed.scheme!='https' and not (parsed.scheme=='http' and parsed.hostname in ('127.0.0.1','localhost')))):
        raise ValueError('HTTP MCP 仅允许本机 HTTP 或远程 HTTPS 地址，鉴权请使用 keyEnv')
    parsed.port  # Reject invalid ports during preview as well as at connection time.


def env_name(name):
    if (not isinstance(name,str) or not name.strip() or name!=name.strip()
            or any(ch=='=' or ord(ch)<32 for ch in name)):
        raise ValueError('环境变量名不能为空，且不能包含等号、控制字符或首尾空白')
    return name.casefold()


def validate_env(entry):
    seen=set()
    for field in ('env','envRefs'):
        values=entry.get(field,{})
        if not isinstance(values,dict):
            raise ValueError(f'{field} 必须是对象')
        for name,value in values.items():
            normalized=env_name(name)
            if normalized in seen:
                raise ValueError(f'环境变量名重复：{name}')
            seen.add(normalized)
            if not isinstance(value,str) or '\0' in value:
                raise ValueError(f'{name} 的环境变量值必须是字符串且不能包含 NUL')
            if field=='envRefs':
                env_name(value)


def validate_server(alias, entry):
    if not isinstance(alias,str) or not alias.strip() or alias!=alias.strip() or any(ord(ch)<32 for ch in alias):
        raise ValueError('MCP 服务名不能为空或包含控制字符')
    try:
        if not isinstance(entry,dict):
            raise ValueError('服务配置必须是对象')
        if type(entry.get('enabled',False)) is not bool:
            raise ValueError('启用状态必须为布尔值')
        tr=transport(entry)
        if tr=='stdio':
            command=entry.get('command','')
            if (not isinstance(command,str) or '\0' in command or not Path(command).is_absolute()
                    or Path(command).suffix.lower()!='.exe'):
                raise ValueError('MCP command 需要 .exe 绝对路径')
        elif tr=='http':
            url=entry.get('url')
            if not isinstance(url,str):
                raise ValueError('需要 HTTP MCP 地址')
            validate_http_url(url.strip())
            key=entry.get('keyEnv','')
            if not isinstance(key,str) or key and (not key.startswith('ORBIT_API_') or not env_name(key)):
                raise ValueError('HTTP 鉴权变量需要 ORBIT_API_ 前缀')
        else:
            raise ValueError('不支持的 MCP 传输方式')
        for field in ('args','disabledTools'):
            items=entry.get(field,[])
            if not isinstance(items,list) or any(not isinstance(item,str) or '\0' in item for item in items):
                raise ValueError(f'{field} 必须是字符串数组')
        cwd=entry.get('cwd','')
        if not isinstance(cwd,str) or '\0' in cwd or cwd and not Path(cwd).is_absolute():
            raise ValueError('工作目录需要绝对路径')
        timeout=entry.get('timeout')
        if timeout is not None and (type(timeout) not in (float,int) or not 0<timeout<=86400 or not math.isfinite(timeout)):
            raise ValueError('超时需要是正数（秒，最多 86400）')
        trust=entry.get('trust','confirm')
        if not isinstance(trust,str) or trust not in TRUST_POLICIES:
            raise ValueError('MCP 调用策略无效，仅支持 confirm、allowReadOnly、review、allow')
        validate_env(entry)
    except ValueError as exc:
        raise ValueError(f'{alias} · {exc}') from None


def child_environment(entry, extra_env=None):
    validate_env(entry)
    parent=os.environ.copy()
    keys={name.casefold():name for name in parent}
    env=parent.copy()
    values=dict(entry.get('env',{}))
    if isinstance(extra_env, dict):
        explicit = {k.casefold() for k in values} | {k.casefold() for k in entry.get('envRefs', {})}
        for k, v in extra_env.items():
            if isinstance(k, str) and isinstance(v, str) and k.casefold() not in explicit:
                values[k] = v
    credentials=[value for name,value in values.items() if re.search(
        r'(^|[_.-])(key|token|secret|password|passwd|credential|auth|apikey)([_.-]|$)',name,re.I)]
    for name,source in entry.get('envRefs',{}).items():
        source_key=keys.get(source.casefold())
        if source_key is None or not parent[source_key]:
            raise ValueError(f'MCP 环境变量引用缺失或为空：{source}（目标 {name}）')
        values[name]=parent[source_key]
        credentials.append(values[name])
    for name,value in values.items():
        previous=keys.get(name.casefold(),name)
        env.pop(previous,None)
        env[name]=value
    return env,tuple(credentials)


def is_smartsearch_server(alias, entry):
    if str(alias or '').strip().casefold() == 'smartsearch':
        return True
    if not isinstance(entry, dict):
        return False
    args_text = ' '.join(str(x) for x in (entry.get('args') or ()))
    if 'smart_search_mcp' in args_text.casefold():
        return True
    return any(str(k).startswith('SMART_SEARCH_') for k in (entry.get('env') or {}))


def edit_env(entry, rows):
    if not isinstance(rows,list):
        raise ValueError('环境变量行必须是数组')
    combined={name.casefold():(field,value) for field in ('env','envRefs') for name,value in entry.get(field,{}).items()}
    result=dict(env={},envRefs={})
    seen=set()
    for row in rows:
        if not isinstance(row,dict):
            raise ValueError('环境变量行无效')
        name=row.get('name')
        normalized=env_name(name)
        if normalized in seen:
            raise ValueError(f'环境变量名重复：{name}')
        seen.add(normalized)
        mode=row.get('mode')
        if mode=='keep' and normalized in combined:
            field,value=combined[normalized]
        elif mode in ('value','ref'):
            field='env' if mode=='value' else 'envRefs'
            value=row.get('value')
        else:
            raise ValueError(f'{name} 的环境变量编辑方式无效')
        result[field][name]=value
    return result


def config_view(alias, entry):
    return dict(alias=alias,transport=transport(entry),enabled=bool(entry.get('enabled',False)),
                command=entry.get('command',''),args=entry.get('args',[]),cwd=entry.get('cwd',''),
                url=entry.get('url',''),keyEnv=entry.get('keyEnv',''),timeout=entry.get('timeout'),
                trust=trust_policy(entry),
                envNames=sorted(entry.get('env') or {}),envRefs=dict(entry.get('envRefs') or {}),
                disabledTools=entry.get('disabledTools',[]))


def load_config(path):
    p = Path(path)
    if not p.exists():
        return {}
    raw = json.loads(p.read_text('utf-8-sig'))
    servers = raw.get('mcpServers')
    if not isinstance(servers, dict):
        raise ValueError('mcp.json 缺少 mcpServers 对象')
    return servers


def save_config(path, servers):
    if not isinstance(servers, dict):
        raise ValueError('mcpServers 必须为对象')
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({'mcpServers': servers}, ensure_ascii=False, indent=2)
    tmp = p.with_suffix('.json.tmp')
    tmp.write_text(payload, 'utf8')
    tmp.replace(p)


def _kill_proc(p):
    if p is None:
        return
    try:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
    except Exception:
        pass
    for stream in (getattr(p, 'stdin', None), getattr(p, 'stdout', None), getattr(p, 'stderr', None)):
        if stream:
            try:
                stream.close()
            except Exception:
                pass


class StdioSession:
    """Persistent local stdio MCP session reused across list and call requests."""

    def __init__(self, alias, entry, cwd, extra_env=None):
        self.alias = alias
        self.entry = dict(entry)
        self.cwd = str(entry.get('cwd') or cwd)
        self.extra_env = dict(extra_env) if isinstance(extra_env, dict) else None
        self.proc = None
        self.lock = threading.Lock()
        self.next_id = 1
        self.status = '未连接'
        self.last_error = ''
        self.call_count = 0
        self.tools = []
        self._credentials=()

    def _ensure(self, check):
        if self.proc is not None and self.proc.poll() is None:
            return
        self.close()
        program = Path(self.entry.get('command', ''))
        if not program.is_absolute() or program.suffix.lower() != '.exe':
            raise ValueError('MCP command 需要 .exe 绝对路径')
        self._credentials=()
        env,self._credentials=child_environment(self.entry, extra_env=self.extra_env)
        self.proc = subprocess.Popen(
            [str(program), *[str(a) for a in self.entry.get('args', [])]],
            cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        hello = self._rpc('initialize', {
            'protocolVersion': VERSION,
            'capabilities': {},
            'clientInfo': {'name': 'Orbit', 'version': '2.0'},
        }, check, timeout=float(self.entry.get('timeout') or 30))
        if hello.get('protocolVersion') != VERSION:
            raise ValueError('MCP 服务需要支持 ' + VERSION)
        self._send({'method': 'notifications/initialized'})
        self.status = '已连接'
        self.last_error = ''

    def _send(self, payload):
        line = (json.dumps({'jsonrpc': '2.0', **payload}, ensure_ascii=False) + '\n').encode('utf8')
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def _rpc(self, method, params, check, timeout=30.0):
        req_id = self.next_id
        self.next_id += 1
        self._send({'id': req_id, 'method': method, 'params': params})

        result_q = queue.Queue()

        def reader():
            try:
                while True:
                    line = self.proc.stdout.readline(1048577)
                    if not line or len(line) > 1048576:
                        raise ValueError('MCP 连接已断开或响应过大')
                    obj = json.loads(line)
                    if 'method' in obj:
                        if 'id' in obj:
                            if obj['method'] == 'ping':
                                self._send({'id': obj['id'], 'result': {}})
                            else:
                                self._send({'id': obj['id'], 'error': {'code': -32601, 'message': 'Not supported'}})
                        continue
                    if obj.get('id') == req_id:
                        if 'error' in obj:
                            raise ValueError(str(redact_result(obj['error'],self._credentials))[:500])
                        result_q.put((True, obj['result']))
                        return
            except Exception as exc:
                result_q.put((False, exc))

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            check()
            try:
                ok, val = result_q.get(timeout=0.1)
            except queue.Empty:
                continue
            if not ok:
                raise val
            return val
        raise TimeoutError('MCP 请求超时')

    def list_tools(self, check):
        with self.lock:
            try:
                self._ensure(check)
                res = self._rpc('tools/list', {}, check, timeout=float(self.entry.get('timeout') or 30))
                self.tools = redact_result(res.get('tools', []),self._credentials)
                self.status = '已连接'
                self.last_error = ''
                return self.tools
            except Exception as exc:
                self.status = '错误'
                err=safe_error(exc,self._credentials)
                self.last_error = str(err)[:300]
                self.close()
                raise err from None

    def call_tool(self, name, arguments, check):
        with self.lock:
            try:
                self._ensure(check)
                res = self._rpc(
                    'tools/call',
                    {'name': name, 'arguments': arguments},
                    check,
                    timeout=float(self.entry.get('timeout') or 45),
                )
                self.call_count += 1
                self.status = '已连接'
                result=MCPResult.from_payload(res,self._credentials)
                self.last_error = 'MCP 工具返回 isError=true' if result.is_error else ''
                return result
            except Exception as exc:
                # Never auto-replay unconfirmed write operations after disconnect
                self.status = '错误'
                err=safe_error(exc,self._credentials)
                self.last_error = str(err)[:300]
                self.close()
                raise err from None

    def close(self):
        if self.proc is not None:
            _kill_proc(self.proc)
            self.proc = None
        if self.status == '已连接':
            self.status = '未连接'


class HttpSession:
    """Streamable HTTP MCP client with env-based auth and secret-free error reporting."""

    def __init__(self, alias, entry):
        self.alias = alias
        self.entry = dict(entry)
        self.session_id = ''
        self.next_id = 1
        self.status = '未连接'
        self.last_error = ''
        self.call_count = 0
        self.tools = []
        self.initialized = False
        self.lock = threading.Lock()

    def _auth_secret(self):
        key_env = (self.entry.get('keyEnv') or '').strip()
        if key_env and key_env.startswith('ORBIT_API_'):
            return os.environ.get(key_env, '')
        return ''

    def _post(self, payload, timeout, expected_id=None):
        url = (self.entry.get('url') or '').strip()
        validate_http_url(url)
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
        }
        secret = self._auth_secret()
        if secret:
            headers['Authorization'] = f'Bearer {secret}'
        if self.session_id:
            headers['Mcp-Session-Id'] = self.session_id
        data = json.dumps({'jsonrpc': '2.0', **payload}, ensure_ascii=False).encode('utf8')
        req = Request(url, data=data, headers=headers, method='POST')
        try:
            with urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get('Mcp-Session-Id')
                if sid:
                    self.session_id = sid
                ctype = (resp.headers.get('Content-Type') or '').lower()
                if 'text/event-stream' in ctype:
                    data_lines = []
                    last_obj = {}
                    while True:
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode('utf8', 'replace').rstrip('\r\n')
                        if not line:
                            if data_lines:
                                chunk = '\n'.join(data_lines).strip()
                                data_lines.clear()
                                if chunk and chunk != '[DONE]':
                                    obj = json.loads(chunk)
                                    if expected_id is not None:
                                        if obj.get('id') == expected_id:
                                            return obj
                                    else:
                                        last_obj = obj
                            continue
                        if line.startswith('data:'):
                            data_lines.append(line[5:].lstrip())
                    if data_lines:
                        chunk = '\n'.join(data_lines).strip()
                        if chunk and chunk != '[DONE]':
                            obj = json.loads(chunk)
                            if expected_id is None or obj.get('id') == expected_id:
                                return obj
                            last_obj = obj
                    return last_obj
                raw = resp.read().decode('utf8', 'replace')
                if not raw.strip():
                    return {}
                return json.loads(raw)
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (401, 403):
                raise PermissionError(f'HTTP MCP 鉴权失败 (HTTP {code})')
            raise ValueError(redact_secrets(f'HTTP MCP 请求失败 (HTTP {code})', [secret]))
        except (TimeoutError, URLError) as exc:
            msg = str(getattr(exc, 'reason', exc))
            if 'timed out' in msg.lower():
                raise TimeoutError('HTTP MCP 请求超时')
            raise ConnectionError(redact_secrets(f'HTTP MCP 连接失败: {msg}', [secret]))

    def _ensure(self, check):
        if self.initialized:
            return
        check()
        timeout = float(self.entry.get('timeout') or 20)
        rid = self.next_id
        self.next_id += 1
        res = self._post({
            'id': rid,
            'method': 'initialize',
            'params': {
                'protocolVersion': VERSION,
                'capabilities': {},
                'clientInfo': {'name': 'Orbit', 'version': '2.0'},
            },
        }, timeout, expected_id=rid)
        if 'error' in res:
            raise ValueError(str(redact_result(res['error'],(self._auth_secret(),)))[:300])
        self._post({'method': 'notifications/initialized'}, timeout)
        self.initialized = True
        self.status = '已连接'
        self.last_error = ''

    def list_tools(self, check):
        with self.lock:
            try:
                self._ensure(check)
                rid = self.next_id
                self.next_id += 1
                res = self._post({'id': rid, 'method': 'tools/list', 'params': {}}, float(self.entry.get('timeout') or 20), expected_id=rid)
                if 'error' in res:
                    raise ValueError(str(redact_result(res['error'],(self._auth_secret(),)))[:300])
                self.tools = redact_result(res.get('result', {}).get('tools', []),(self._auth_secret(),))
                self.status = '已连接'
                self.last_error = ''
                return self.tools
            except Exception as exc:
                self.status = '错误'
                err=safe_error(exc,(self._auth_secret(),))
                self.last_error = str(err)[:300]
                self.initialized = False
                raise err from None

    def call_tool(self, name, arguments, check):
        with self.lock:
            try:
                self._ensure(check)
                rid = self.next_id
                self.next_id += 1
                res = self._post(
                    {'id': rid, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}},
                    float(self.entry.get('timeout') or 30),
                    expected_id=rid,
                )
                if 'error' in res:
                    raise ValueError(str(redact_result(res['error'],(self._auth_secret(),)))[:300])
                self.call_count += 1
                self.status = '已连接'
                result=MCPResult.from_payload(res.get('result',{}),(self._auth_secret(),))
                self.last_error = 'MCP 工具返回 isError=true' if result.is_error else ''
                return result
            except Exception as exc:
                self.status = '错误'
                err=safe_error(exc,(self._auth_secret(),))
                self.last_error = str(err)[:300]
                raise err from None

    def close(self):
        self.initialized = False
        self.session_id = ''
        if self.status == '已连接':
            self.status = '未连接'


class MCPManager:
    """Manages persistent MCP sessions, tool discovery, and per-tool authorization."""

    def __init__(self, config_path, cwd, extra_env_fn=None):
        self.config_path = Path(config_path)
        self.cwd = Path(cwd)
        self.extra_env_fn = extra_env_fn
        self.sessions = {}
        self.tools = {}
        self.pending_reconnect=set()
        self._preview_key=secrets.token_bytes(32)

    def servers(self):
        return load_config(self.config_path)

    def save_servers(self, servers):
        save_config(self.config_path, servers)
        changed=set()
        def _conn_key(item):
            return {k: v for k, v in item.items() if k != 'trust'} if isinstance(item, dict) else item
        for alias in list(self.sessions):
            entry = servers.get(alias)
            if not entry or not entry.get('enabled', False) or _conn_key(self.sessions[alias].entry) != _conn_key(entry):
                self.sessions.pop(alias).close()
                changed.add(alias)
            else:
                self.sessions[alias].entry = dict(entry)
        self.pending_reconnect.update(changed)
        self.pending_reconnect.intersection_update(alias for alias,entry in servers.items() if entry.get('enabled',False))
        for label in list(self.tools):
            alias, item = self.tools[label]
            entry = servers.get(alias)
            if (alias in changed or not entry or not entry.get('enabled', False)
                    or item['name'] in (entry.get('disabledTools') or ())):
                del self.tools[label]

    def update_server(self, alias, changes, env_rows=None, *, existing=False):
        servers=self.servers()
        if not isinstance(alias,str) or not isinstance(changes,dict):
            raise ValueError('需要 MCP 服务名及配置对象')
        if existing and alias not in servers:
            raise ValueError(f'未找到 MCP 服务 {alias}')
        prev=servers.get(alias,{})
        entry={**prev,**changes}
        if 'trust' not in prev and entry.get('trust')=='confirm':
            entry.pop('trust',None)
        if env_rows is not None:
            for field,values in edit_env(prev,env_rows).items():
                if values or field in entry:
                    entry[field]=values
        validate_server(alias,entry)
        if servers.get(alias)!=entry:
            self.save_servers({**servers,alias:entry})

    def _merge(self, current, changes):
        if not isinstance(changes,dict):
            raise ValueError('mcpServers 必须为对象')
        merged=dict(current)
        for alias,patch in changes.items():
            if not isinstance(patch,dict):
                raise ValueError('MCP 服务配置必须是对象')
            merged[alias]={**current.get(alias,{}),**patch}
            validate_server(alias,merged[alias])
        return merged

    def merge_servers(self, changes):
        self.save_servers(self._merge(self.servers(),changes))

    def _import_plan(self, source):
        if not isinstance(source,str):
            raise ValueError('需要 mcp.json 的文本')
        try:
            config=json.loads(source)
        except ValueError as exc:
            raise ValueError('MCP JSON 格式无效') from exc
        changes=config.get('mcpServers') if isinstance(config,dict) else None
        if not changes:
            raise ValueError('mcpServers 必须包含至少一个服务')
        current=self.servers()
        proposed=self._merge(current,changes)
        digest=hmac.digest(self._preview_key,json.dumps([current,proposed],sort_keys=True).encode(),'sha256').hex()
        rows=[dict(config_view(alias,proposed[alias]),operation='更新' if alias in current else '新增') for alias in changes]
        for row in rows:
            row.pop('args')  # Command arguments may include existing credentials.
        return proposed,dict(revision=digest,services=rows)

    def preview_import(self, source):
        return self._import_plan(source)[1]

    def confirm_import(self, source, revision):
        proposed,preview=self._import_plan(source)
        if not isinstance(revision,str) or not re.fullmatch('[0-9a-f]{64}',revision) or not hmac.compare_digest(revision,preview['revision']):
            raise ValueError('MCP 配置已变化，请重新预览后确认导入')
        self.save_servers(proposed)

    def _get_session(self, alias, entry):
        cur = self.sessions.get(alias)
        if cur is not None and cur.entry == entry:
            return cur
        if cur is not None:
            cur.close()
        extra_env = self.extra_env_fn(alias, entry) if callable(getattr(self, 'extra_env_fn', None)) else None
        sess = HttpSession(alias, entry) if transport(entry)=='http' else StdioSession(alias, entry, self.cwd, extra_env=extra_env)
        self.sessions[alias] = sess
        return sess

    def discover(self, check, target_alias=None):
        servers = self.servers()
        if target_alias is None:
            for alias in list(self.sessions):
                if alias not in servers or not servers[alias].get('enabled', False):
                    self.sessions.pop(alias).close()
            self.tools.clear()
        else:
            for label,(alias,_) in list(self.tools.items()):
                if alias==target_alias:
                    del self.tools[label]

        for alias, entry in servers.items():
            if target_alias is not None and alias != target_alias:
                continue
            if not entry.get('enabled', False):
                continue
            sess = self._get_session(alias, entry)
            self.pending_reconnect.discard(alias)
            disabled = set(entry.get('disabledTools') or ())
            for item in sess.list_tools(check):
                if item['name'] in disabled:
                    continue
                label = f'mcp.{alias}.{item["name"]}'
                self.tools[label] = (alias, item)
        return dict(self.tools)

    def call(self, label, arguments, check):
        if label not in self.tools:
            raise ValueError('未注册或已禁用的 MCP 工具 ' + str(label))
        alias, item = self.tools[label]
        servers = self.servers()
        entry = servers.get(alias)
        if not entry or not entry.get('enabled', False):
            raise PermissionError('MCP 服务已停用')
        if item['name'] in (entry.get('disabledTools') or ()):
            raise PermissionError('该 MCP 工具已被禁用')
        sess = self._get_session(alias, entry)
        return sess.call_tool(item['name'], arguments, check)

    def reconnect(self, alias, check):
        if alias in self.sessions:
            self.sessions[alias].close()
        return self.discover(check, target_alias=alias)

    def close_all(self):
        for sess in self.sessions.values():
            sess.close()
        self.sessions.clear()
        self.tools.clear()

    def status(self):
        try:
            servers = self.servers()
        except Exception:
            servers = {}
        rows = []
        for alias, entry in servers.items():
            sess = self.sessions.get(alias)
            disabled = set(entry.get('disabledTools') or ())
            tools = [
                {
                    'name': t['name'],
                    'description': t.get('description', ''),
                    'enabled': t['name'] not in disabled,
                    'readOnly': isinstance(t.get('annotations'), dict) and t['annotations'].get('readOnlyHint') is True,
                }
                for t in (sess.tools if sess else [])
            ]
            rows.append({**config_view(alias,entry),
                'status': sess.status if sess else '待重连' if alias in self.pending_reconnect else '未连接',
                'lastError': sess.last_error if sess else '',
                'callCount': sess.call_count if sess else 0,
                'pid': sess.proc.pid if (sess and getattr(sess, 'proc', None) and sess.proc.poll() is None) else None,
                'tools': tools,
            })
        return rows
