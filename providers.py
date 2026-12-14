"""Common request boundary for managed llama.cpp and OpenAI-compatible chat services."""
import io
import json
import os
import re
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError,URLError
from http.client import RemoteDisconnected

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*a,**kw):
        return None

CLIENT=build_opener(ProxyHandler({}),NoRedirect())
REGISTERED={}
KINDS=('LM Studio','vLLM','SGLang','OpenAI Compatible')


def normalize(c):
    if c['engine'] in REGISTERED:
        cfg=REGISTERED[c['engine']]
        if any(c.get(k)!=cfg[k] for k in ('url','model','keyEnv','ctx')):
            raise ValueError('已注册后端配置固定，请重新选择或更新 backends.json')
        return dict(cfg)
    url=c['url'].strip().rstrip('/')
    parsed=urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment or
        '\\' in url or any(ord(ch)<33 for ch in url) or
        not (parsed.scheme=='https' or (parsed.scheme=='http' and parsed.hostname in ('localhost','127.0.0.1','::1')))):
        raise ValueError('API 地址需使用 HTTPS 或本机 HTTP，不支持内嵌凭据及查询参数')
    key=c.get('keyEnv','').strip()
    if key and not re.fullmatch('ORBIT_API_[A-Z0-9_]{1,60}',key):
        raise ValueError('仅填写 ORBIT_API_ 开头的密钥环境变量名')
    if c['engine'] not in KINDS or not c['model'].strip() or type(c['ctx'])!=int or not 1024<=c['ctx']<=1048576:
        raise ValueError('请检查服务名称、模型 ID 和上下文长度')
    return dict(external=True,engine=c['engine'],url=url,model=c['model'].strip(),ctx=c['ctx'],keyEnv=key)


def sampling(d):
    temp=float(d.get('temperature',.2))
    aux_temp=float(d.get('auxTemperature',.6))
    top=float(d.get('topP',1))
    top_k=int(d.get('topK',40))
    min_p=float(d.get('minP',.05))
    repeat_p=float(d.get('repeatPenalty',1.0))
    presence_p=float(d.get('presencePenalty',0.0))
    limit=int(d.get('maxOutput',1536))
    rb=int(d.get('reasoningBudget',0))
    rb_msg=str(d.get('reasoningBudgetMessage','') or '').strip()[:300]
    effort=str(d.get('reasoningEffort','') or '')
    if not (0<=temp<=2 and 0<=aux_temp<=2 and 0<top<=1 and 0<=top_k<=500 and 0<=min_p<=1
            and 0.5<=repeat_p<=2.0 and -2.0<=presence_p<=2.0
            and (limit==0 or 16<=limit<=32768) and 0<=rb<=32768
            and effort in ('','off','low','medium','high')):
        raise ValueError('采样参数无效，请检查温度、Top P、Top K、Min P、惩罚项、输出上限或思考参数')
    return dict(temperature=temp,auxTemperature=aux_temp,topP=top,topK=top_k,minP=min_p,
                repeatPenalty=repeat_p,presencePenalty=presence_p,
                maxOutput=limit,reasoningBudget=rb,reasoningBudgetMessage=rb_msg,reasoningEffort=effort)


class Adapter:
    def __init__(self,url,model,key):
        self.url,self.model,self.key=url,model,key

    def prepare(self,path,body):
        return path,body

    def request(self,path,payload=None,timeout=120):
        path,body=self.prepare(path,dict(payload) if payload else None)
        headers={'Content-Type':'application/json'}
        if self.key:
            headers['Authorization']='Bearer '+self.key
        req=Request(self.url+path,json.dumps(body).encode() if body else None,headers)
        return CLIENT.open(req,timeout=timeout)


class LlamaCpp(Adapter):
    def prepare(self,path,body):
        if body and path=='/v1/chat/completions':
            body.setdefault('cache_prompt',True)
        return path,body


class Compatible(Adapter):
    def __init__(self,c):
        env=c.get('keyEnv','')
        if env and not os.getenv(env):
            raise ValueError('未设置环境变量 '+env+'，设置后请重启 Orbit')
        super().__init__(c['url'],c['model'],os.getenv(env) if env else '')

    def prepare(self,path,body):
        if path not in ('/v1/chat/completions','/v1/models'):
            raise ValueError('外部服务不提供此本机接口')
        if body:
            body['model']=self.model
            for k in ('cache_prompt','chat_template_kwargs','stream_options','id_slot','reasoning_budget','reasoning_budget_message'):
                body.pop(k,None)
        return path[3:],body


def thinking_support(cfg):
    if not cfg or not cfg.get('external'):
        return {'chat_template_kwargs','reasoning_budget','reasoning_effort'}
    eng=(cfg.get('engine') or '').strip()
    if eng in ('LM Studio','vLLM','SGLang'):
        return {'reasoning_effort'}
    return set()


def apply_thinking_params(body, cfg, sampling, max_tokens, disable_thinking=False):
    for k in ('chat_template_kwargs', 'reasoning_budget', 'reasoning_budget_message', 'reasoning_effort'):
        body.pop(k, None)
    caps=thinking_support(cfg)
    if not caps:
        return body
    params=sampling or {}
    effort=params.get('reasoningEffort','')
    rb=int(params.get('reasoningBudget',0) or 0)
    rb_msg=params.get('reasoningBudgetMessage','')
    if disable_thinking or effort=='off' or max_tokens<=128:
        if 'chat_template_kwargs' in caps:
            body['chat_template_kwargs']={'enable_thinking':False}
        if 'reasoning_budget' in caps:
            body['reasoning_budget']=0
        return body
    if effort in ('low','medium','high'):
        if 'chat_template_kwargs' in caps:
            body['chat_template_kwargs']={'enable_thinking':True,'reasoning_effort':effort}
        if 'reasoning_effort' in caps:
            body['reasoning_effort']=effort
    if 'reasoning_budget' in caps and (rb>0 or effort in ('low','medium','high')):
        # Reserve room for the final action/answer inside max_tokens so thinking + action never exceed max_tokens.
        action_reserve=min(512,max(128,max_tokens//3))
        budget_cap=max(0,max_tokens-action_reserve)
        effective_rb=min(rb,budget_cap) if rb>0 else budget_cap
        body['reasoning_budget']=effective_rb
        if rb_msg and effective_rb>0:
            body['reasoning_budget_message']=rb_msg
    return body


def record_effective_inference(state, role, body):
    """Capture the exact sanitized parameters dispatched to /v1/chat/completions."""
    if not isinstance(state, dict) or not isinstance(body, dict):
        return None
    active = state.get('active') or {}
    eff = dict(body)
    if active.get('external'):
        eff['model'] = active.get('model') or eff.get('model', '')
        for k in ('cache_prompt', 'chat_template_kwargs', 'stream_options', 'id_slot', 'reasoning_budget', 'reasoning_budget_message'):
            eff.pop(k, None)
    else:
        eff.setdefault('cache_prompt', True)
    keys = (
        'temperature', 'top_p', 'top_k', 'min_p', 'repeat_penalty', 'presence_penalty',
        'max_tokens', 'reasoning_budget', 'reasoning_budget_message', 'reasoning_effort',
        'chat_template_kwargs', 'stream', 'cache_prompt',
    )
    params = {k: eff[k] for k in keys if k in eff}
    params['tool_count'] = len(eff.get('tools') or [])
    params['has_schema'] = bool(eff.get('response_format'))
    last_route = state.get('lastRoute') or ''
    if last_route:
        source = last_route
    elif role in ('summary', 'review', 'verify', 'aux'):
        source = '沿用当前运行中模型'
    else:
        source = '默认手动配置'
    snap = dict(
        role=role,
        source=source,
        engine=active.get('engine', ''),
        model=active.get('model', ''),
        ctx=active.get('ctx'),
        external=bool(active.get('external')),
        effectiveParams=params,
        timestamp=round(time.time(), 2),
    )
    state['lastInference'] = snap
    return snap


def capability(request,check):
    """A real, inert forced tool call. Never dispatch the returned tool."""
    schema=dict(type='object',properties={'value':{'type':'integer'}},required=['value'],additionalProperties=False)
    fn=dict(name='orbit_probe',description='Echo the number 7',parameters=schema)
    body=dict(model='local',messages=[dict(role='user',content='Call orbit_probe once with value 7. Do not answer in text.')],
              temperature=0,max_tokens=384,stream=False,tools=[dict(type='function',function=fn)],
              tool_choice='auto',cache_prompt=False)
    check()
    try:
        with request('/v1/chat/completions',body,45) as r:
            msg=json.load(r)['choices'][0]['message']
        fn=msg['tool_calls'][0]['function']
        if fn['name']=='orbit_probe' and json.loads(fn['arguments'])=={'value':7}:
            return 'native'
    except HTTPError as exc:
        if exc.code not in (400,404,422,501):
            raise
    except (TypeError,ValueError,KeyError,IndexError):
        pass
    check()
    body.pop('tools')
    body.pop('tool_choice')
    body['messages']=[dict(role='user',content='Return a JSON object with value equal to 7.')]
    body['response_format']=dict(type='json_schema',json_schema=dict(name='probe',schema=schema,strict=True))
    try:
        with request('/v1/chat/completions',body,45) as r:
            choice=json.load(r)['choices'][0]
        if json.loads(choice['message']['content'])=={'value':7}:
            return 'schema'
    except HTTPError as exc:
        if exc.code not in (400,404,422,501):
            raise
    except (TypeError,ValueError,KeyError,IndexError):
        pass
    return 'unsupported'
