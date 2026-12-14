"""Run explicitly on the local ROCm installation. Never approves shell commands."""
import tempfile
from pathlib import Path
import manager as m
from orbit_runtime import Runtime

def run():
    guard=m.gpu.child_guard()
    m.scan()
    with tempfile.TemporaryDirectory() as folder:
        m.DATA=Path(folder)
        m.state.update(prefs={},history=[],memory='')
        m.library=m.projects.Library(m.state,m.read,m.save)
        root=m.DATA/'sample'
        root.mkdir()
        (root/'demo.txt').write_text('orbit-9317',encoding='utf8')
        m.library.change(dict(op='settings',name='test',folder=str(root),system='',agents=False))
        m.runtime=Runtime(m.agent,m.library,m.read,m.save)
        m.agent.tools.confirm=lambda e:False
        cfg=dict(model=str(m.DEFAULT),engine='ROCm 2.86.1',ctx=4096,layers=99,fa='auto')
        try:
            m.work('send',dict(config=cfg,agent=True,text='用 read_file 读取 demo.txt，告诉我文件中的代码。只读，不要使用终端。',mode='human'))
            print(m.state['error'],m.state['task'],m.state['history'][-1:],flush=True)
            assert m.state['task']['status']=='已完成'
            assert 'orbit-9317' in m.state['history'][-1]['content']
        finally:
            m.runtime.close()
            m.stop()

if __name__=='__main__':
    run()

