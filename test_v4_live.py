"""Isolated end-to-end checks on the installed Granite engine."""
import tempfile,threading,json,os
from pathlib import Path
import manager as m
from unittest.mock import patch

def run():
    guard=m.gpu.child_guard()
    m.scan()
    d=tempfile.TemporaryDirectory()
    m.DATA=Path(d.name)
    m.state.update(prefs={},history=[],memory='')
    m.library=m.projects.Library(m.state,m.read,m.save)
    cfg=dict(model=str(m.DEFAULT),engine='ROCm 2.86.1',ctx=4096,layers=99,fa='auto')
    def work(action,**kw):
        m.state['error']=''
        m.work(action,dict(config=cfg,**kw))
        print(action,m.state['capability'],m.state['error'],flush=True)
        assert not m.state['error']
    try:
        work('probe')
        assert m.state['capability'] in ('native','schema')
        work('send',text='我喜欢青色。请只回复 OK。')
        print(m.state['history'][-1],m.state['usage'])
        m.agent.tools.confirm=lambda e:e['name']=='terminal' and e['args']=={'command':'Get-Location'}
        work('send',text='请调用 terminal 执行 Get-Location 后给出实际路径。',agent=True,mode='human')
        print(m.state['history'][-1],m.state['events'])
        assert m.state['events'] and 'workspace' in m.state['events'][-1]['output']
        work('compress')
        print('summary',m.state['summary'])
        assert m.state['compressed']==2
        work('preview',text='What color?')
        assert m.state['summary'] in m.state['contextView'][0]['content']
        m.proc.terminate()
        m.proc.wait()
        with m.request('/tokenize',dict(content='test')) as r:
            assert json.load(r)['tokens']
        assert m.state['restarts']==1
        print('recovered')
        a=m.adapter
        with patch.dict(os.environ,{'ORBIT_API_TEST':a.key}):
            cfg=dict(external=True,url=a.url+'/v1',model='local',engine='OpenAI Compatible',keyEnv='ORBIT_API_TEST',ctx=4096)
            test=m.providers.Compatible(m.providers.normalize(cfg))
            with test.request('/v1/models') as r:
                assert json.load(r)['data']
            print('OpenAI-compatible probe:',m.providers.capability(test.request,m.check))
            with test.request('/v1/chat/completions',dict(messages=[dict(role='user',content='Reply OK')],max_tokens=300,stream=False)) as r:
                print(json.load(r)['choices'][0]['message']['content'])
    finally:
        m.stop()
        d.cleanup()

if __name__=='__main__':
    run()
