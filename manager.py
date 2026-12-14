"""Single-user local engine manager. Python 3.11+ / Windows x64."""
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request
import webbrowser
import sys

import gpu
import tuning
import projects
import providers
import orbit_mcp
import orbit_rerank
import orbit_tray
import orbit_vectors
from orbit_backends import Registry
from urllib.parse import urlsplit,parse_qs
from contextlib import contextmanager
from urllib.error import URLError
from http.client import RemoteDisconnected
from statistics import median
from orbit_agent import Agent
from chat import ROOT, DEFAULT, HTTP

BASE = Path(__file__).resolve().parent
MODEL_ROOT = DEFAULT.parents[1]
DATA = BASE / 'data'
DATA.mkdir(exist_ok=True)
registry=Registry(BASE)
CUSTOM = BASE / 'engines'
CUSTOM.mkdir(exist_ok=True)
ORIGIN = 'http://127.0.0.1:8765'
TOKEN = secrets.token_hex()
lock = threading.RLock()
cancel = threading.Event()
capacity, card = gpu.adapter()
proc = None
history = []
engines = {}
models = {}
library = adapter = None
detected = {}


def read(name, default):
    try:
        return json.loads((DATA / name).read_text('utf8'))
    except (ValueError, OSError):
        return default


def save(name, value):
    temp = DATA / (name + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), 'utf8')
    temp.replace(DATA / name)


detected = read('detected.json', {})
if not isinstance(detected, dict):
    detected = {}


state = dict(card=card, capacity=capacity, used=None, busy=False, active=None,vramComparison=None,
             capability='unknown',restarts=0,sampling=providers.sampling({}),lastInference=None,
             sensors={},profiles=read('profiles.json',{}),winners=read('winners.json',{}),batch=None,
             phase='待机', error='', speed=None, first=None, partial='', prompt='',
             externalTask=None, taskProgress=None, chatProgress=None, chatToolTokens=0,
             history=history, results=read('results.json', []), prefs=read('prefs.json', {}))


def normalize_delegation(raw, session_id=''):
    if not isinstance(raw, dict):
        return None
    source = str(raw.get('source') or '').strip()[:40]
    title = str(raw.get('title') or '').strip()[:120]
    scope = str(raw.get('taskScopeSummary') or '').strip()[:400]
    if not source and not title:
        return None
    out = dict(
        id=secrets.token_hex(6),
        source=source or '外部代理',
        title=title or '托管任务',
        sessionId=session_id or '',
        status='执行中',
        startedAt=round(time.time(), 2),
    )
    if scope:
        out['taskScopeSummary'] = scope
    return out


def stale_presets(presets):
    stale=[]
    for name,preset in presets.items():
        cfg=(preset or {}).get('config') or {}
        if cfg.get('external'):
            continue
        reasons=[]
        engine=cfg.get('engine')
        if engine and engine not in engines:
            reasons.append(f'本地引擎未扫描到：{engine}')
        for role,path,entry in tuning.selected_weights(cfg,models):
            if entry is None:
                reasons.append(f'{role}未扫描到：{Path(path).name}')
            elif issue:=tuning.weight_issue(entry,role):
                reasons.append(issue)
        if reasons:
            stale.append(dict(preset=name,reason='；'.join(reasons)))
    return stale


def scan():
    try:
        state['backends']=registry.scan()
    except Exception as exc:
        state.setdefault('backends',{})
        state['error']='backends.json · '+str(exc)
    found,_=tuning.catalog(MODEL_ROOT)
    models.clear()
    models.update(found)
    engines.clear()
    for p in sorted(ROOT.glob('*/llama-server.exe'), reverse=True):
        match = re.fullmatch(r'llama.cpp-win-x86_64-(amd-rocm-|vulkan-)?avx2-([\d.]+)', p.parent.name)
        if match:
            tag = {'amd-rocm-':'ROCm', 'vulkan-':'Vulkan', None:'CPU'}[match[1]]
            engines[f'{tag} {match[2]}'] = p
    for p in sorted(CUSTOM.rglob('llama-server.exe')):
        engines['自定义 / ' + str(p.parent.relative_to(CUSTOM))] = p
    engine_caps={}
    for ename,exe in engines.items():
        try:
            vendor=str(ROOT/'vendor/win-llama-rocm-vendor-v6/bin') if ename.startswith('ROCm') else ''
            ht=tuning.capabilities(exe,exe.stat().st_mtime_ns,vendor)
            engine_caps[ename]=tuning.engine_caps(ht)
        except Exception:
            engine_caps[ename]={}
    presets=(library.p.get('presets') or {}) if library is not None else {}
    state.update(models=models, engines=list(engines), engineCaps=engine_caps, default=str(DEFAULT),
                 stalePresets=stale_presets(presets))


def telemetry():
    if 'AMD' not in card:
        return
    try:
        with subprocess.Popen([sys.executable,'-I',str(BASE/'sensors.py')],stdout=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as child:
            for line in child.stdout:
                state['sensors']=json.loads(line)
    finally:
        state['sensors']={}


def monitor():
    try:
        for value in gpu.memory():
            with lock:
                state['used'] = value
            time.sleep(.5)
    except OSError:
        state['used'] = None


def stop():
    global proc
    registry.stop()
    if proc and proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)
    proc = None
    state.update(active=None, vramComparison=None, phase='待机', speed=None, first=None,capability='unknown')


runtime=None

def check():
    if cancel.is_set():
        raise InterruptedError('操作已停止')
    if runtime:
        runtime.tasks.check()


def normalized(cfg):
    if cfg.get('external') is True:
        return providers.normalize(cfg)
    return tuning.normalize(cfg,models,engines)


def identity(c):
    return (c.get('url',''),c['engine'],c['model'])


def vram_comparison(cfg, baseline, stable, help_text):
    est=tuning.estimate_vram(cfg,models[cfg['model']],help_text,models=models)
    weights,kv=est['gpu_weights'],est['kv_bytes']
    total=weights+kv if kv is not None else None
    before,after=baseline['bytes'],stable['bytes']
    delta=after-before if before is not None and after is not None else None
    reasons=[f'{label}：{sample["reason"]}' for label,sample in
             (('加载前基线',baseline),('就绪后样本',stable)) if sample['bytes'] is None]
    if total is None:
        reasons.append(est['reason'] or '无法估算 KV 显存')
    return dict(config=cfg,requested=state['requested'],baseline=baseline,stable=stable,
                expected_weights=weights,expected_kv=kv,expected_total=total,system_delta=delta,
                difference=delta-total if delta is not None and total is not None else None,
                reason=' · '.join(reasons))


def load(cfg, force=False):
    global proc, adapter
    check()
    if cfg.get('external'):
        cfg=providers.normalize(cfg)
        new=providers.Compatible(cfg)
        if not state.get('active',{} ) or cfg!=state['active']:
            stop()
        state['phase']='连接后端 · '+cfg['engine']
        registry.ensure(cfg,new,check)
        adapter=new
        state.update(requested=cfg,active=cfg,phase='外部服务',capability=detected.get(identity(cfg),'unknown'))
        return
    cfg=tuning.normalize(cfg,models,engines)
    if not force and cfg == state.get('requested') and state['active'] and proc and proc.poll() is None:
        return
    tuning.recheck_weights(cfg,models)
    stop()
    state['requested']=cfg
    engine = cfg['engine']
    exe = engines[engine]
    env = os.environ.copy()
    if engine.startswith('ROCm'):
        env['PATH'] = str(ROOT / 'vendor/win-llama-rocm-vendor-v6/bin') + os.pathsep + env['PATH']
    help_text=tuning.capabilities(exe,exe.stat().st_mtime_ns,env['PATH'].split(os.pathsep)[0] if engine.startswith('ROCm') else '')
    time.sleep(.35)
    baseline=gpu.sample_memory(timeout=3) if cfg['autoCtx'] else gpu.sample_memory()
    if cfg['autoCtx']:
        used=baseline['bytes']
        if used is None:
            raise ValueError('加载前显存采样失败：'+baseline['reason']+'，请重试或使用手动上下文')
        cfg=tuning.fit(cfg,models[cfg['model']],capacity-used,help_text,models=models)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    address = f'http://127.0.0.1:{port}'
    key = secrets.token_hex()
    adapter=providers.LlamaCpp(address,'local',key)
    args = [str(exe), '--host', '127.0.0.1', '--port', str(port), '--api-key', key,
            '-m', cfg['model'], '-c', str(cfg['ctx']), '-ngl', str(cfg['layers']),
            '-np', '1', '--alias', 'local', '--jinja']
    args+=tuning.flags(cfg,help_text)
    check()
    state['phase'] = '加载中 · ' + engine
    start = time.monotonic()
    with (DATA / 'server.log').open('wb') as log:
        proc = subprocess.Popen(args, env=env, cwd=exe.parent, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    while time.monotonic() - start < 180:
        check()
        if proc.poll() is not None:
            raise RuntimeError(f'{engine} 启动失败 ({proc.returncode})，请查看 data/server.log')
        try:
            with request('/health', None, 2) as response:
                ready=json.load(response).get('status')=='ok'
        except OSError:
            ready=False
        if ready:
            time.sleep(.35)
            stable=gpu.sample_memory()
            check()
            if proc.poll() is not None:
                raise RuntimeError(f'{engine} 就绪后退出 ({proc.returncode})，请查看 data/server.log')
            comparison=vram_comparison(cfg,baseline,stable,help_text)
            state.update(active=cfg, vramComparison=comparison,phase='运行中',
                         capability=detected.get(identity(cfg),'unknown'))
            return
        time.sleep(.2)
    raise TimeoutError('加载超时，请检查 data/server.log')


route_guard=threading.local()
NETWORK_ERRORS=(URLError,RemoteDisconnected,ConnectionError,TimeoutError)

def fallback(primary):
    route=state.get('routes',{}).get('fallback')
    if (not route or not getattr(route_guard,'enabled',False) or getattr(route_guard,'switched',False)
            or getattr(route_guard,'aux',False)):
        return False
    entry=state['presets'][route]
    target=normalized(entry['config'])
    if identity(target)==identity(primary):
        return False
    route_guard.switched=True
    load(target)
    if 'sampling' in entry:
        state['sampling']=providers.sampling(entry['sampling'])
    state.update(lastRoute='备用 · '+route,failover=primary['engine']+' → '+target['engine'])
    return True

def load_for_task(cfg):
    try:
        load(cfg)
    except (RuntimeError,OSError) as exc:
        check()
        if isinstance(exc,HTTPError) and exc.code not in (502,503,504):
            raise
        if not fallback(cfg):
            raise

def request(path, payload, timeout=120):
    check()
    active=state.get('active')
    try:
        return adapter.request(path,payload,timeout)
    except NETWORK_ERRORS as exc:
        if (not active or path=='/health' or
                isinstance(exc,HTTPError) and exc.code not in (502,503,504)):
            raise
        check()
        # Retry only before receiving response headers. Never replay a tool or a partial stream.
        try:
            if not active.get('external'):
                if not proc or proc.poll() is not None:
                    load(state['requested'],True)
                    state['restarts']+=1
            elif registry.child and registry.child.poll() is not None:
                load(active,True)
                state['restarts']+=1
            else:
                time.sleep(.2)
            check()
            return adapter.request(path,payload,timeout)
        except (OSError,RuntimeError,RemoteDisconnected) as retry:
            check()
            if isinstance(retry,HTTPError) and retry.code not in (502,503,504):
                raise
            if path!='/v1/chat/completions' or not fallback(active):
                raise
            if state['active']['ctx']<active['ctx']:
                raise ValueError('备用上下文较小，请重新发送或恢复任务以重新组织输入')
            return adapter.request(path,payload,timeout)


def persist(name,value):
    if library:
        library.sync(name,value)
    else:
        save(name,value)


def auto_discover_mcp_async():
    def _run():
        try:
            servers = agent.tools.mcp_mgr.servers() if hasattr(agent.tools, 'mcp_mgr') else {}
            if any(isinstance(cfg, dict) and cfg.get('enabled', True) is not False for cfg in (servers or {}).values()):
                agent.tools.discover()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


def probe():
    state['phase']='探测工具调用能力'
    result=providers.capability(request,check)
    state['capability']=detected[identity(state['active'])]=result
    save('detected.json', detected)
    return result


@contextmanager
def summary_engine(role='summary'):
    preset=state.get('routes',{}).get(role)
    prior=getattr(route_guard,'aux',False)
    route_guard.aux=True
    if not preset:
        try:
            yield
        finally:
            route_guard.aux=prior
        return
    previous=state.get('requested') if state['active'] else None
    previous_route=state.get('lastRoute','')
    previous_sampling=dict(state.get('sampling') or {})
    entry=state['presets'][preset]
    cfg=entry['config']
    try:
        load(cfg)
        if 'sampling' in entry:
            state['sampling']=providers.sampling(entry['sampling'])
        state['lastRoute']=('摘要 · ' if role=='summary' else '审核 · ')+preset
        yield
    finally:
        try:
            if previous and not cancel.is_set():
                load(previous)
        finally:
            state['sampling']=previous_sampling
            state['lastRoute']=previous_route
            route_guard.aux=prior


def _rerank_active_target():
    with lock:
        active = dict(state['active']) if isinstance(state.get('active'), dict) else None
        sampling = dict(state.get('sampling') or {})
        cur_adapter = adapter
    if not active or cur_adapter is None:
        return None, sampling, None
    def _complete(payload, timeout=28):
        with cur_adapter.request('/v1/chat/completions', payload, timeout) as r:
            return json.load(r)
    return active, sampling, _complete


rerank_bridge = orbit_rerank.RerankBridge(_rerank_active_target)


def _mcp_extra_env(alias, entry):
    if not rerank_bridge.base_url or not orbit_mcp.is_smartsearch_server(alias, entry):
        return None
    return {
        'SMART_SEARCH_LOCAL_LLM_ENABLED': 'true',
        'SMART_SEARCH_LOCAL_LLM_BASE_URL': rerank_bridge.base_url,
        'SMART_SEARCH_LOCAL_LLM_MODEL': 'local',
    }


agent = Agent(state,lock,check,request,read,persist)
agent.summary_engine=summary_engine
agent.tools.mcp_mgr.extra_env_fn=_mcp_extra_env


REQUEST_READONLY_TOOL = {
    'type': 'function',
    'function': {
        'name': 'request_readonly_tools',
        'description': 'Request temporary read-only exploration tools (read_file, list_dir, search_files, git_status/diff, read-only MCP/terminal) ONLY when you need to inspect local files, project context, or external MCP/web docs to answer accurately. Do not call for general knowledge.',
        'parameters': {
            'type': 'object',
            'properties': {
                'reason': {'type': 'string', 'description': 'Brief reason why read-only tools are needed'},
            },
            'required': ['reason'],
        },
    },
}


def generate(messages,image=None,prompt='',mode='human',allow_tool_request=True):
    original=messages[-1]['content']
    if image:
        messages=messages[:-1]+[dict(role='user',content=[
            dict(type='text',text=original),dict(type='image_url',image_url=dict(url=image))])]
        original='[图片] '+original
    state.update(phase='生成中', partial='', speed=None, first=None)
    params=state['sampling']
    body = dict(model='local', messages=messages, stream=True,
                temperature=params['temperature'], top_p=params['topP'],
                top_k=params['topK'], min_p=params['minP'],
                repeat_penalty=params['repeatPenalty'], presence_penalty=params['presencePenalty'],
                stream_options={'include_usage':True})
    if allow_tool_request and not image and state.get('capability')=='native':
        body['tools']=[REQUEST_READONLY_TOOL]
        body['tool_choice']='auto'
    if params['maxOutput'] > 0:
        body['max_tokens'] = min(params['maxOutput'], state['active']['ctx']//2)
    effort = params.get('reasoningEffort', '')
    rb = params.get('reasoningBudget', 0)
    providers.apply_thinking_params(body, state['active'], params, body.get('max_tokens') or state['active']['ctx'], disable_thinking=bool(image))
    providers.record_effective_inference(state, 'chat', body)
    start = time.monotonic()
    answer = reasoning = ''
    tool_calls_map = {}
    chunks = 0
    first = None
    tokens = None
    timings = {}
    with request('/v1/chat/completions', body) as response:
        for line in response:
            check()
            if not line.startswith(b'data:'):
                continue
            if line[5:].strip() == b'[DONE]':
                break
            event = json.loads(line[5:])
            if 'error' in event:
                raise ValueError(str(event['error'])[:250])
            tokens = (event.get('usage') or {}).get('completion_tokens', tokens)
            if event.get('usage'):
                u=event['usage']
                state.setdefault('usage',{}).update(input=u.get('prompt_tokens',state.get('usage',{}).get('input',0)),
                    output=u.get('completion_tokens',0),estimated='prompt_tokens' not in u,
                    cached=(u.get('prompt_tokens_details') or {}).get('cached_tokens'))
            timings = event.get('timings') or timings
            if not event.get('choices'):
                continue
            delta = event['choices'][0].get('delta', {})
            part = delta.get('content') or ''
            thought = delta.get('reasoning_content') or delta.get('reasoning') or ''
            tcs = delta.get('tool_calls') or []
            if tcs:
                for tc in tcs:
                    idx = tc.get('index', 0)
                    slot = tool_calls_map.setdefault(idx, dict(id='', name='', arguments=''))
                    if tc.get('id'):
                        slot['id'] = tc['id']
                    fn = tc.get('function') or {}
                    if fn.get('name'):
                        slot['name'] += fn['name']
                    if fn.get('arguments'):
                        slot['arguments'] += fn['arguments']
            if not (part or thought or tcs):
                continue
            now = time.monotonic()
            if first is None:
                first = now
                state['first'] = round((now-start)*1000)
            chunks += 1
            state.setdefault('usage',{})['output']=chunks
            reasoning += thought
            answer += part
            state['partial'] = answer or ('申请 Chat（工具）中…' if tool_calls_map else '思考中…')
            state['partialReasoning'] = reasoning
            if now-first > .15:
                gen_bytes = len((answer + reasoning).encode('utf8', 'ignore'))
                est_tokens = max(chunks - 1, round(gen_bytes / 3.2))
                state['speed'] = round(est_tokens/(now-first), 1)
    if tool_calls_map:
        req_tc = next((v for _, v in sorted(tool_calls_map.items()) if v.get('name') == 'request_readonly_tools'), None)
        if req_tc is not None:
            try:
                req_args = json.loads(req_tc.get('arguments') or '{}')
            except ValueError:
                req_args = {}
            reason = str(req_args.get('reason') or '').strip()[:300] or '需要查看工作区文件或只读工具以准确回答'
            approved = agent.confirm(dict(
                name='request_readonly_tools',
                mode='申请 Chat（工具）',
                scope=f"{state.get('workspace', '')} · 只读文件/终端/MCP 与 .md/.txt 文档",
                command=reason,
                note='模型请求临时开启「Chat（工具）」权限以查证信息或起草文档任务卡（不修改代码/配置）。',
            ))
            if approved:
                state['partial'] = ''
                state['partialReasoning'] = ''
                agent.chat_with_tools(prompt or original, mode=mode)
                return
            reject_reason = (getattr(agent, '_last_decision', None) or {}).get('reason', '')
            note = f'[系统提示：用户拒绝了 Chat（工具）请求{("（原因：" + reject_reason + "）") if reject_reason else ""}。请不要调用任何工具，直接基于已有信息或说明无法查证的部分回答。]'
            fallback_msgs = list(messages) + [dict(role='user', content=note)]
            generate(fallback_msgs, image=None, prompt=prompt, mode=mode, allow_tool_request=False)
            return
    if not answer.strip():
        raise ValueError('未收到正文，请检查模型模板或输出长度')
    speed = timings.get('predicted_per_second')
    if not speed and tokens and tokens > 1:
        speed = (tokens-1)/max(.001, time.monotonic()-first)
    state['speed'] = round(speed, 1) if speed else None
    if tokens:
        state['usage']['output']=tokens
    agent.commit(original,answer,reasoning=reasoning)


def bench(cfg, group,repeats=1):
    load(cfg, True)
    state['phase'] = '预热 · ' + cfg['engine']
    def complete(prompt, n):
        body = dict(prompt=prompt, n_predict=n, temperature=0, seed=42, ignore_eos=True,
                    cache_prompt=False, stream=False)
        with request('/completion', body) as response:
            return json.load(response)['timings']
    complete('Warm up GPU.', 8)
    check()
    state['phase'] = '测试中 · ' + cfg['engine']
    prompt = 'The quick brown fox jumps over the lazy dog. ' * 32
    samples=[]
    for i in range(repeats):
        check()
        state['phase']=f"测试 {i+1}/{repeats} · "+cfg['engine']
        t=complete(prompt,128)
        check()
        if t['predicted_n']!=128 or t['prompt_n']<2:
            raise ValueError('测试长度异常')
        samples.append(t)
    def rate(name):
        return round(median(t[name+'_per_second'] for t in samples),2)
    result=dict(cfg,group=group,stamp=time.strftime('%m-%d %H:%M'),pp=rate('prompt'),tg=rate('predicted'),
                n=t['prompt_n'],used=state['used'],effective=state['active']['ctx'],repeats=repeats,
                sensors=state['sensors'],drafted=t.get('draft_n'),accepted=t.get('draft_n_accepted'))
    with lock:
        state['results'] = [result, *state['results']][:250]
        save('results.json', state['results'])
        state['speed'] = result['tg']
    return result


def profile(cfg):
    profiles=state['profiles']
    profiles.setdefault(cfg['model'],{})[cfg['engine']]=cfg
    save('profiles.json',profiles)


@contextmanager
def benchmark_engine():
    previous_proc,previous_active=proc,state.get('active')
    try:
        yield
    finally:
        if proc is not previous_proc or state.get('active') is not previous_active:
            stop()


def batch(cfg,data):
    names=data.get('names',[])
    plans,skipped=tuning.candidate_plan_groups(cfg,names,data.get('search') is True,models,engines)
    repeats=data.get('repeats',2)
    goal=data.get('goal','tg')
    if repeats not in (1,2,3,5) or goal not in ('tg','pp'):
        raise ValueError('无效的测试参数')
    group=secrets.token_hex(5)
    progress=dict(group=group,index=0,total=len(plans),errors=list(skipped),status='运行中',goal=goal)
    state['batch']=progress
    rows=[]
    try:
        for i,plan in enumerate(plans,1):
            check()
            progress.update(index=i,plan=plan)
            try:
                with benchmark_engine():
                    rows.append(bench(plan,group,repeats))
            except Exception as exc:
                check()
                progress['errors'].append(dict(plan=plan,error=str(exc)[:300]))
        check()
        winner=tuning.best(rows,goal)
        if not winner:
            raise ValueError('所有组合均未完成，请检查失败记录')
        for name in names:
            row=tuning.best([r for r in rows if r['engine']==name],goal)
            if row:
                profile(tuning.normalize(row,models,engines))
        selected=tuning.normalize(winner,models,engines)
        state['winners'][cfg['model']]=dict(config=selected,score=winner[goal],goal=goal,group=group,
                                            stamp=winner['stamp'])
        save('winners.json',state['winners'])
        state['prefs']['config']=selected
        persist('prefs.json',state['prefs'])
        progress.update(status='已完成',selected=selected)
    except Exception:
        progress['status']='已取消' if cancel.is_set() else '失败'
        raise


def select_route(task_kind, data, apply_route=True):
    route=state.get('routes',{}).get(task_kind) if apply_route else None
    presets=state.get('presets',{})
    choice=presets[route] if route and route in presets else data
    sampling=providers.sampling(choice.get('sampling',{}))
    state['sampling']=sampling
    state['lastRoute']=route or ''
    return route,choice


def work(action, data):
    route_guard.enabled=action in ('send','resume') and not data.get('image')
    route_guard.switched=route_guard.aux=False
    state['failover']=''
    try:
        if action in ('library','clear'):
            d=data if action=='library' else dict(op='clear')
            if d['op']=='preset':
                d['value']=dict(config=normalized(d['config']),sampling=providers.sampling(d['sampling']))
            old=state['projectId']
            with lock:
                old_ws = state.get('workspace')
                oldsession=state['sessionId']
                library.change(d)
                state['stalePresets']=stale_presets(state.get('presets',{}))
                if runtime:
                    if d['op']=='clear':
                        save(runtime.tasks.key,None)
                        save(runtime.logkey,[])
                    if oldsession!=state['sessionId'] or d['op'] in ('settings','clear'):
                        state.update(first=None,speed=None,error='')
                        runtime.bind(keep=d['op'] not in ('settings','clear'))
                    else:
                        state['events']=read(runtime.logkey,[])
                agent.tokens.cache_clear()
                if old!=state['projectId'] or d['op']=='settings':
                    if old_ws != state.get('workspace') or d['op'] == 'settings':
                        agent.tools.close_mcp()
                        auto_discover_mcp_async()
                    state.update(sampling=state['prefs'].get('sampling',providers.sampling({})))
                if d['op'] in ('addMemory','editMemory','deleteMemory','resolveCandidate','resolveConflict') and hasattr(agent,'vectors') and (state.get('embedding') or {}).get('enabled'):
                    try:
                        if d['op']=='deleteMemory':
                            agent.vectors.delete(d.get('id',''))
                        else:
                            cfg=state['embedding']
                            client=orbit_vectors.EmbeddingClient(cfg)
                            for sc in ('global','project','session'):
                                for item in state['memories'].get(sc,[]):
                                    agent.vectors.upsert(item,state['projectId'],state['sessionId'],client.embed,cfg.get('model',''))
                    except Exception:
                        pass
        elif action == 'testEmbedding':
            cfg=state.get('embedding') or {}
            client=orbit_vectors.EmbeddingClient(dict(cfg,enabled=True))
            vecs=client.embed(['中文向量测试','english vector test'])
            library.change(dict(op='setEmbedding',dimensions=len(vecs[0])))
        elif action == 'rebuildVectors':
            cfg=state.get('embedding') or {}
            client=orbit_vectors.EmbeddingClient(cfg)
            records=[]
            for item in library.db.get('memories',[]):
                records.append((item,'',''))
            for pid,proj in library.db.get('projects',{}).items():
                for item in proj.get('memories',[]):
                    records.append((item,pid,''))
                for sid,sess in proj.get('sessions',{}).items():
                    for item in sess.get('memories',[]):
                        records.append((item,pid,sid))
            if not hasattr(agent,'vectors'):
                agent.vectors=orbit_vectors.VectorIndex(DATA/'memory_vectors.json')
            agent.vectors.rebuild(records,client.embed,cfg.get('model',''))
            library.change(dict(op='setEmbedding',dimensions=agent.vectors.data.get('dimensions',0)))
        elif action == 'scan':
            with lock:
                scan()
        elif action == 'memory':
            memory=data['memory'].strip()
            if len(memory)>3000:
                raise ValueError('长期记忆最多 3000 字符')
            persist('memory.json',memory)
            state['memory']=memory
        elif action == 'mcp':
            op=data.get('op','discover')
            mgr=agent.tools.mcp_mgr
            if op=='save':
                mgr.merge_servers(data['servers'])
                agent.tools._sync_mcp_state()
            elif op=='update':
                mgr.update_server(data['alias'],data['changes'],data.get('envRows'))
                agent.tools._sync_mcp_state()
            elif op=='setEnabled':
                mgr.update_server(data['alias'],{'enabled':data['enabled']},existing=True)
                agent.tools._sync_mcp_state()
            elif op=='setTrust':
                mgr.update_server(data['alias'],{'trust':data['trust']},existing=True)
                agent.tools._sync_mcp_state()
            elif op=='import':
                mgr.confirm_import(data['source'],data['revision'])
                agent.tools._sync_mcp_state()
            elif op=='reconnect':
                state['phase']='重连 MCP'
                agent.tools.reconnect_mcp(data['alias'])
            elif op=='toggleTool':
                servers=mgr.servers()
                alias,tool_name,enabled=data['alias'],data['tool'],bool(data['enabled'])
                entry=servers.get(alias)
                if not entry:
                    raise ValueError('未找到 MCP 服务 '+str(alias))
                disabled=set(entry.get('disabledTools') or [])
                if enabled:
                    disabled.discard(tool_name)
                else:
                    disabled.add(tool_name)
                mgr.update_server(alias,{'disabledTools':sorted(disabled)},existing=True)
                agent.tools._sync_mcp_state()
                if entry.get('enabled'):
                    agent.tools.discover(alias)
            elif op=='discover':
                state['phase']='连接 MCP'
                agent.tools.discover(data.get('alias'))
            else:
                raise ValueError('未知 MCP 操作')
        elif action == 'terminal':
            agent.tools.run('terminal',dict(command=data['command']),data['mode'],data.get('terminal','主终端'),data.get('background',False))
        elif action=='policy':
            runtime.configure(data)
        elif action=='edit':
            if data['op'] not in ('write_file','apply_patch','replace_text','undo','rollback','restore','stage','unstage','commit','new_branch','switch_branch'):
                raise ValueError('编辑类型无效')
            agent.tools.run(data['op'],data.get('args',{}),'human')
        elif action=='resume':
            if not runtime:
                raise ValueError('当前任务不可恢复')
            t=runtime.tasks.t
            if not t or t['id']!=data.get('id') or t['status']!='已暂停':
                raise ValueError('当前任务不可恢复')
            if data.get('session') and data['session']!=state.get('sessionId'):
                raise ValueError('会话已切换，任务与当前会话不匹配')
            if t.get('sessionId') and t['sessionId']!=state.get('sessionId'):
                raise ValueError('任务所属会话不匹配')
            if t['pending'] and data.get('reconciled') is not True:
                raise ValueError('上次操作结果未知，请补充核查结果并确认后恢复')
            if t['pending'] and data.get('reconciled') is True:
                t['log'].append(dict(**t['pending'],output='Interrupted. Outcome unknown. Verify before acting.'))
                t['pending']=None
            _,choice=select_route('agent',data,apply_route=True)
            load_for_task(normalized(choice['config']))
            if state['capability']=='unknown':
                probe()
            if state['capability']=='unsupported':
                raise ValueError('请切换支持工具的模型')
            runtime.tasks.run(t['prompt'],t['mode'],data['budget'],True)
        elif action == 'stop':
            stop()
        elif action=='listModels':
            cfg=providers.normalize(data['config'] if data['config']['engine'] in providers.REGISTERED else dict(data['config'],model='list'))
            state['available']=[]
            with providers.Compatible(cfg).request('/v1/models',timeout=10) as r:
                state['available']=[x['id'] for x in json.load(r)['data']][:500]
        else:
            if action=='send' and data.get('agent') is True and runtime and runtime.tasks.t and runtime.tasks.t.get('status')=='已暂停':
                raise ValueError('当前会话有已暂停的 Agent 任务，请先继续或取消该任务，或新建/切换会话。')
            task='agent' if data.get('agent') else 'chat'
            route,choice=select_route(task,data,apply_route=(action=='send'))
            cfg=normalized(choice['config'])
            if action=='send' and not route and not cfg.get('external') and data.get('autoBest') and not data.get('image'):
                best=state['winners'].get(cfg['model'],{}).get('config',{})
                if best.get('engine') in engines:
                    cfg=normalized(dict(cfg,engine=best['engine']))
            if cfg.get('external') and action in ('bench','batch','saveProfile'):
                raise ValueError('本机基准测试仅用于托管的 llama.cpp 引擎')
            if not route:
                prefs=dict(config=cfg,other=data.get('other'),sampling=state['sampling'])
                persist('prefs.json',prefs)
                state['prefs']=prefs
            if action=='saveProfile':
                profile(cfg)
            elif action=='saveSampling':
                samp=providers.sampling(data.get('sampling',{}))
                prefs=dict(config=cfg,other=data.get('other'),sampling=samp)
                persist('prefs.json',prefs)
                state.update(sampling=samp,prefs=prefs)
            elif action=='batch':
                batch(cfg,data)
            elif action == 'bench':
                other = data['other']
                if other not in engines or other == cfg['engine']:
                    raise ValueError('请选择两个不同的引擎')
                group = secrets.token_hex(5)
                with benchmark_engine():
                    for name in (cfg['engine'], other):
                        bench(dict(cfg, engine=name), group)
            elif action in ('load','send','probe','compress','preview'):
                image=data.get('image')
                if image:
                    if (not cfg.get('vision') and not cfg.get('external')) or data.get('agent'):
                        raise ValueError('图片需要选择视觉投影并关闭 Agent 模式')
                    image=tuning.image_url(image)
                prev_active = state.get('active')
                (load_for_task if action=='send' else load)(cfg)
                if state['capability']=='unknown' and (action=='load' or (action=='send' and not image and state.get('active') is not prev_active)):
                    try:
                        probe()
                    except Exception:
                        pass
                if action=='probe':
                    probe()
                if action=='compress':
                    agent.compress()
                if action=='preview':
                    resv=state['sampling']['maxOutput'] or min(1024,state['active']['ctx']//4)
                    agent.context(data.get('text',''),reserve=resv,preview=True)
                if action == 'send':
                    prompt = data['text'].strip()
                    if not prompt:
                        raise ValueError('请输入消息')
                    state['prompt'] = prompt
                    if data.get('agent') is True:
                        if state['capability']=='unknown':
                            probe()
                        if state['capability']=='unsupported':
                            raise ValueError('未通过工具调用探测，请切换模型或使用普通对话')
                        if runtime:
                            runtime.tasks.run(prompt,data['mode'],data.get('budget',{}),validation=data.get('validation',''))
                        else:
                            agent.run(prompt,data['mode'])
                    elif data.get('chatTools') is True:
                        if state['capability']=='unknown':
                            probe()
                        if state['capability']=='unsupported':
                            raise ValueError('当前模型未通过工具调用探测，请关闭“Chat（工具）”或切换支持工具的模型')
                        agent.chat_with_tools(prompt,image=image)
                    else:
                        resv=state['sampling']['maxOutput'] or min(1024,state['active']['ctx']//4)
                        generate(agent.context(prompt,reserve=resv),image,prompt=prompt,mode=data.get('mode','human'))
    except Exception as exc:
        if isinstance(exc, HTTPError):
            state['error'] = exc.read(600).decode('utf8', 'replace')
        else:
            state['error'] = str(exc)
        if not state['active'] or cancel.is_set():
            stop()
    finally:
        with lock:
            route_guard.enabled=False
            state.update(busy=False, phase='运行中' if state['active'] else '待机', partial='', partialReasoning='', prompt='', chatProgress=None)
            if runtime and hasattr(runtime,'tasks') and hasattr(runtime.tasks,'refresh_progress'):
                runtime.tasks.refresh_progress()
            ext = state.get('externalTask')
            if ext and action in ('send', 'resume') and ext.get('sessionId') == state.get('sessionId'):
                t = state.get('task') or {}
                ext['status'] = '失败' if state.get('error') else (t.get('status') or '已完成')
                ext['finishedAt'] = round(time.time(), 2)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, mime='application/json'):
        self.send_response(200)
        self.send_header('Content-Type', mime+'; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if 'http://' + self.headers.get('Host','') != ORIGIN:
            return self.send_error(403)
        if self.path == '/':
            self.reply((BASE/'index.html').read_bytes().replace(b'__TOKEN__', TOKEN.encode()), 'text/html')
        elif self.path in ('/workspace.js','/studio.js','/ui.js','/settings.js'):
            self.reply((BASE/self.path[1:]).read_bytes(),'text/javascript')
        elif self.path.startswith('/search?'):
            with lock:
                self.reply(json.dumps(library.search(parse_qs(urlsplit(self.path).query).get('q',[''])[0])).encode())
        elif self.path == '/state':
            with lock:
                if runtime and hasattr(runtime,'tasks') and hasattr(runtime.tasks,'refresh_progress'):
                    runtime.tasks.refresh_progress()
                if not state['busy'] and proc and proc.poll() is not None:
                    state['vramComparison']=None
                    cfg=state['requested']
                    if state.get('recovered')==cfg:
                        stop()
                        state['error']='引擎再次意外退出，已停止自动恢复'
                    else:
                        state.update(busy=True,recovered=cfg,restarts=state['restarts']+1)
                        cancel.clear()
                        threading.Thread(target=work,args=('load',dict(config=cfg,sampling=state['sampling'])),daemon=True).start()
                self.reply(json.dumps(state, ensure_ascii=False).encode())
        else:
            self.send_error(404)

    def do_POST(self):
        if (self.headers.get('X-Local') != TOKEN or self.headers.get('Origin') != ORIGIN
                or 'http://' + self.headers.get('Host','') != ORIGIN):
            return self.send_error(403)
        action = self.path[1:]
        if action not in ('scan','stop','load','bench','send','clear','cancel','exit','dismissExternal',
                          'terminal','control','closeShell','policy','inspect','estimate','edit','resume','decide','memory','mcp','batch','saveProfile','saveSampling','library','probe','compress','preview','listModels','testEmbedding','rebuildVectors'):
            return self.send_error(404)
        try:
            n = int(self.headers['Content-Length'])
            if not 0 < n < ((26000000 if action=='edit' else 5800000) if action in ('send','library','edit') else 100000):
                raise ValueError
            data = json.loads(self.rfile.read(n))
            if not isinstance(data,dict):
                raise ValueError
        except (TypeError, ValueError):
            return self.send_error(400)
        with lock:
            if action not in ('cancel','decide','exit') and data.get('session')!=state.get('sessionId'):
                return self.send_error(409)
            if action=='mcp' and data.get('op')=='previewImport':
                if state['busy']:
                    return self.send_error(409)
                try:
                    result=agent.tools.mcp_mgr.preview_import(data.get('source'))
                except (OSError,ValueError) as exc:
                    result=dict(error=str(exc))
                self.reply(json.dumps(result,ensure_ascii=False).encode())
                return
            if action in ('control','closeShell','inspect','estimate'):
                try:
                    if action=='control':
                        runtime.tasks.control(data)
                    elif action=='closeShell':
                        runtime.close(str(data['terminal']))
                    elif action=='estimate':
                        raw_cfg=data.get('config') if isinstance(data.get('config'),dict) else data
                        if raw_cfg.get('external'):
                            self.reply(json.dumps(dict(external=True,estimable=False)).encode())
                            return
                        norm=tuning.normalize(raw_cfg,models,engines)
                        eng=norm['engine']
                        ht=''
                        if eng in engines:
                            exe=engines[eng]
                            vendor=str(ROOT/'vendor/win-llama-rocm-vendor-v6/bin') if eng.startswith('ROCm') else ''
                            try:
                                ht=tuning.capabilities(exe,exe.stat().st_mtime_ns,vendor)
                            except Exception:
                                ht=''
                        avail=(capacity-state['used']) if state.get('used') is not None else None
                        applied=state.get('active') if norm==state.get('requested') else None
                        res=tuning.preview_estimate(norm,models,ht,avail,applied)
                        if norm['autoCtx'] and state.get('active') and not applied:
                            res['fit_notice']='当前占用包含已加载实例，应用配置时将重新采样'
                        self.reply(json.dumps(res,ensure_ascii=False).encode())
                        return
                    else:
                        if state['busy']:
                            raise ValueError('请在任务空闲时查询')
                        self.reply(json.dumps(runtime.inspect(data)).encode())
                        return
                except Exception as exc:
                    self.reply(json.dumps(dict(error=str(exc))).encode())
                    return
            elif action == 'dismissExternal':
                state['externalTask'] = None
                self.reply(b'{}')
                return
            elif action == 'decide':
                if not agent.decide(data):
                    return self.send_error(409)
            elif action == 'cancel':
                cancel.set()
                if state['busy'] and proc and proc.poll() is None:
                    proc.terminate()
            elif state['busy']:
                return self.send_error(409)
            elif action == 'send' and data.get('agent') is True and runtime and runtime.tasks.t and runtime.tasks.t.get('status')=='已暂停':
                self.reply(json.dumps(dict(error='当前会话有已暂停的 Agent 任务，请先继续或取消该任务，或新建/切换会话。')).encode())
                return
            elif action == 'resume':
                t = runtime.tasks.t if runtime else None
                if (not t or t.get('id') != data.get('id') or t.get('status') != '已暂停'
                        or (t.get('sessionId') and t['sessionId'] != state.get('sessionId'))):
                    self.reply(json.dumps(dict(error='任务状态已变化或与当前会话/任务 ID 不匹配，无法恢复')).encode())
                    return
                if t.get('pending') and data.get('reconciled') is not True:
                    self.reply(json.dumps(dict(error='上次操作结果未知，请核查并确认后再继续')).encode())
                    return
                if state.get('externalTask') and state['externalTask'].get('sessionId') == state.get('sessionId'):
                    state['externalTask']['status'] = '执行中'
                cancel.clear()
                state.update(busy=True, error='')
                threading.Thread(target=work, args=(action,data), daemon=True).start()
            elif action == 'exit':
                self.reply(b'{}')
                self.server.shutdown()
                return
            else:
                if action == 'send':
                    state['externalTask'] = normalize_delegation(data.get('delegation'), state.get('sessionId'))
                elif action == 'clear':
                    state['externalTask'] = None
                cancel.clear()
                state.update(busy=True, error='')
                threading.Thread(target=work, args=(action,data), daemon=True).start()
        self.reply(b'{}')


class OrbitHTTPServer(ThreadingHTTPServer):
    """Disable SO_REUSEADDR on Windows so stale instances cannot silently share port 8765."""
    allow_reuse_address = (os.name != 'nt')


if __name__ == '__main__':
    guard = gpu.child_guard()
    library=projects.Library(state,read,save)
    agent.vectors=orbit_vectors.VectorIndex(DATA/'memory_vectors.json')
    from orbit_runtime import Runtime
    runtime=Runtime(agent,library,read,save)
    state['sampling']=state['prefs'].get('sampling',providers.sampling({}))
    scan()
    auto_discover_mcp_async()
    state['rerankBridge'] = rerank_bridge.start()
    threading.Thread(target=monitor, daemon=True).start()
    threading.Thread(target=telemetry,daemon=True).start()
    with OrbitHTTPServer(('127.0.0.1',8765), Handler) as app:
        tray=None
        if '--no-tray' not in sys.argv:
            try:
                def _tray_unload():
                    with lock:
                        if not state['busy']:
                            stop()
                def _tray_exit():
                    cancel.set()
                    app.shutdown()
                tray=orbit_tray.TrayIcon(lambda:webbrowser.open(ORIGIN),_tray_unload,_tray_exit)
                tray.start()
            except Exception:
                tray=None
        print(ORIGIN, flush=True)
        if '--headless' not in sys.argv:
            webbrowser.open(ORIGIN)
        try:
            app.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if tray:
                tray.stop()
            cancel.set()
            agent.tools.close_mcp()
            rerank_bridge.stop()
            runtime.close()
            stop()
