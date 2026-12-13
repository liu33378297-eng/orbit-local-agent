import manager as m
import threading
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

testdir = TemporaryDirectory()
m.DATA = Path(testdir.name)
m.history.clear()
m.state['memory']=''

guard = m.gpu.child_guard()
m.scan()
threading.Thread(target=m.monitor, daemon=True).start()
cfg = dict(model=str(m.DEFAULT), engine='Vulkan 2.86.1', ctx=4096, layers=99, fa='auto')
data = dict(config=cfg, other='ROCm 2.86.1')
def run(action):
    m.work(action, data)
    print(action, m.state['phase'], m.state['error'], m.state['speed'],m.state['used'], flush=True)
    assert not m.state['error']
try:
    run('bench')
    print(m.state['results'][:2],flush=True)
    code = secrets.token_hex(4)
    data['text'] = f'Remember this code {code}. Reply only OK.'
    run('send')
    cfg['engine'],data['other'] = data['other'],cfg['engine']
    data['text'] = 'Repeat the code only.'
    run('send')
    print(m.history)
    assert code in m.history[-1]['content']
finally:
    m.stop()
