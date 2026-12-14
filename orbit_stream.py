"""Accumulate one SSE decision. Only a complete, validated response can dispatch a tool."""
import json
import time


class InferenceError(ValueError):
    def __init__(self, message, kind='stream', partial_result=None):
        super().__init__(message)
        self.kind = kind
        self.partial_result = partial_result or {}


class TruncatedOutputError(InferenceError):
    pass


class StreamInterruptedError(InferenceError):
    pass


class EmptyOutputError(InferenceError):
    pass


def collect(response,check,publish,publish_reasoning=None,on_metrics=None,started=None,on_progress=None):
    if 'application/json' in (getattr(response,'headers',None) or {}).get('Content-Type',''):
        return json.load(response)
    tool_calls_map={}
    message={'content':''}
    reasoning=''
    usage={}
    timings={}
    finish=None
    last=0
    t0=started if started is not None else time.monotonic()
    first=None
    chunks=0
    def _build_calls():
        calls=[]
        for idx in sorted(tool_calls_map):
            tc=tool_calls_map[idx]
            item={'type':'function','function':dict(tc['function'])}
            if tc.get('id'):
                item['id']=tc['id']
            calls.append(item)
        return calls
    def _latest_fn():
        if not tool_calls_map:
            return {'name':'','arguments':''}
        return tool_calls_map[max(tool_calls_map)]['function']
    try:
        for line in response:
            check()
            if not line.startswith(b'data:'):
                continue
            if line[5:].strip()==b'[DONE]':
                break
            event=json.loads(line[5:])
            if 'error' in event:
                raise ValueError(str(event['error'])[:300])
            usage=event.get('usage') or usage
            timings=event.get('timings') or timings
            if not event.get('choices'):
                continue
            choice=event['choices'][0]
            finish=choice.get('finish_reason') or finish
            delta=choice.get('delta') or {}
            part=delta.get('content') or ''
            thought=delta.get('reasoning_content') or delta.get('reasoning') or ''
            tool_deltas=delta.get('tool_calls') or []
            has_tool_delta=any(
                isinstance(p,dict) and ((p.get('function') or {}).get('name') or (p.get('function') or {}).get('arguments'))
                for p in tool_deltas
            )
            message['content']+=part
            if isinstance(thought,str) and thought:
                reasoning+=thought
            for part_tc in tool_deltas:
                idx=part_tc.get('index',0)
                if type(idx) is not int or idx<0 or idx>=32:
                    raise ValueError('工具调用索引越界')
                entry=tool_calls_map.setdefault(idx,{'id':'','function':{'name':'','arguments':''}})
                if part_tc.get('id') and not entry['id']:
                    entry['id']=str(part_tc['id'])
                fn_delta=part_tc.get('function') or {}
                for key in ('name','arguments'):
                    entry['function'][key]+=fn_delta.get(key) or ''
            fn=_latest_fn()
            total_arg_chars=sum(len(tc['function']['arguments']) for tc in tool_calls_map.values())
            if part or (isinstance(thought,str) and thought) or has_tool_delta:
                now=time.monotonic()
                if first is None:
                    first=now
                    if on_metrics:
                        on_metrics(max(0,round((now-t0)*1000)),None)
                chunks+=1
                if on_progress:
                    kind='tool_args' if (has_tool_delta or fn['name'].strip()) else ('content' if (part or message['content']) else 'reasoning')
                    on_progress(dict(
                        kind=kind,
                        reasoning_chars=len(reasoning),
                        reasoning_summary_chars=min(len(reasoning),5000),
                        output_chars=len(message['content'])+total_arg_chars,
                        tool_name=fn['name'].strip(),
                        tool_arg_chars=total_arg_chars,
                        stream_deltas=chunks,
                        now=now,
                    ))
            now_pub=time.monotonic()
            if now_pub-last>.08:
                publish((fn['name']+' '+fn['arguments'] if fn['name'] else message['content'])[-5000:])
                if publish_reasoning and reasoning:
                    publish_reasoning(reasoning[-5000:])
                if on_metrics and first is not None and chunks>1 and now_pub-first>.15:
                    arg_chars=''.join(tc['function']['arguments'] or '' for tc in tool_calls_map.values())
                    gen_bytes=len((reasoning+message['content']+arg_chars).encode('utf8','ignore'))
                    est_tokens=max(chunks-1,round(gen_bytes/3.2))
                    on_metrics(None,round(est_tokens/(now_pub-first),1))
                last=now_pub
    except (json.JSONDecodeError,OSError) as exc:
        if reasoning:
            message['reasoning_content']=reasoning
        if tool_calls_map:
            message['tool_calls']=_build_calls()
        partial=dict(choices=[dict(message=message,finish_reason=finish)],usage=usage)
        if timings:
            partial['timings']=timings
        raise StreamInterruptedError('流式响应中断，未执行',kind='stream',partial_result=partial) from exc
    if reasoning:
        message['reasoning_content']=reasoning
        if publish_reasoning:
            publish_reasoning(reasoning[-5000:])
    if tool_calls_map:
        message['tool_calls']=_build_calls()
    partial=dict(choices=[dict(message=message,finish_reason=finish)],usage=usage)
    if timings:
        partial['timings']=timings
    if on_metrics and first is not None:
        end=time.monotonic()
        tokens=usage.get('completion_tokens')
        pred_rate=timings.get('predicted_per_second')
        speed=pred_rate if isinstance(pred_rate,(int,float)) and pred_rate>0 else None
        if not speed and isinstance(tokens,(int,float)) and tokens>1:
            speed=(tokens-1)/max(.001,end-first)
        if not speed and chunks>1:
            speed=(chunks-1)/max(.001,end-first)
        on_metrics(None,round(speed,1) if speed else None)
    if finish=='length':
        raise TruncatedOutputError('输出达到长度上限，未执行',kind='length',partial_result=partial)
    if finish not in ('stop','tool_calls'):
        raise StreamInterruptedError('工具流不完整，未执行',kind='stream',partial_result=partial)
    if any(tc['function']['arguments'] and not tc['function']['name'].strip() for tc in tool_calls_map.values()):
        raise StreamInterruptedError('工具调用缺少名称，未执行',kind='stream',partial_result=partial)
    return partial

