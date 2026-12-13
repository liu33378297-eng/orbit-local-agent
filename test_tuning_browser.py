"""Exercise the tuning panel in Chrome against an isolated Orbit HTTP instance."""
import argparse
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
from unittest.mock import patch

import manager as m


CHECK = r"""
<script>
(async()=>{
 const evidence=document.body.appendChild(document.createElement('pre'))
 evidence.id='round2-check'
 const waitFor=async predicate=>{
  for(let i=0;i<100;i++){
   if(predicate())return
   await new Promise(resolve=>setTimeout(resolve,50))
  }
  throw Error('Timed out: '+predicate)
 }
 const change=(id,value)=>{
  $(id).value=value
  $(id).dispatchEvent(new Event('change'))
 }
 try{
  await waitFor(()=>$('estimate').textContent.includes('总权重 10.00 GiB'))
  $('runSettings').click()
  $('advanced').open=true
  $('presetDetails').open=true
  for(const id of ['preset','routeChat','routeAgent','routeSummary','routeReview','routeFallback']){
   const label=[...$(id).options].find(option=>option.value==='异常草稿')?.textContent
   if(!label?.includes('草稿模型缺少分片')||!label.includes('draft-00002-of-00002.gguf')){
    throw Error(id+' lacks the draft diagnostic: '+label)
   }
  }
  $('preset').value='全部权重'
  $('applyPreset').click()
  await waitFor(()=>$('estimate').textContent.includes('预计 GPU 权重 9.50 GiB'))
  const enabled=$('estimate').textContent
  if(!enabled.includes('总权重 12.50 GiB')||!enabled.includes('安全余量 2.00 GiB'))throw Error(enabled)
  const comparison=$('vramComparison').textContent
  if(!comparison.includes('系统显存增量 +12.00 GiB')||!comparison.includes('差额 +0.50 GiB'))throw Error(comparison)
  change('ctx','8192')
  await waitFor(()=>$('vramComparison').textContent.includes('尚未加载'))
  change('ctx','4096')
  Object.assign(s.vramComparison,{system_delta:null,difference:null,reason:'显存计数器采样超时'})
  tuningStatus()
  const unavailable=$('vramComparison').textContent
  if(!unavailable.includes('系统显存增量 不可用')||!unavailable.includes('采样超时'))throw Error(unavailable)
  change('vision','')
  change('spec','none')
  await waitFor(()=>$('estimate').textContent.includes('预计 GPU 权重 7.00 GiB'))
  change('spec','draft-simple')
  change('draftModel','invalid')
  await waitFor(()=>$('estimate').textContent.includes('草稿模型 分片异常'))
  const diagnostic=$('shardDiag').textContent
  if(!diagnostic.includes('期望 split.no=1')||!diagnostic.includes('实际 split.no=0')||
     !$('shardDiag').querySelector('button'))throw Error(diagnostic)
  change('backend','OpenAI Compatible')
  if(!$('estimate').hidden||!$('vramComparison').hidden)throw Error('External view exposes VRAM information')
  evidence.textContent='PASS | '+[enabled,comparison,unavailable,diagnostic].join(' | ')
 }catch(error){evidence.textContent='FAIL | '+error.message}
})()
</script>
"""


def run(browser):
    gib=m.tuning.GIB
    help_text='--override-tensor'
    models={
        'main':dict(name='Main',size=10*gib,limit=32768,key=40960,value=40960,mtp=True,status='complete',
                    embd=dict(per_layer=3*gib),aux={'vision':'vision'},auxInfo={'vision':dict(size=gib//2)}),
        'draft':dict(name='Draft',size=2*gib,status='complete',aux={}),
        'invalid':dict(name='Invalid draft',size=gib,status='invalid',statusReason='第二片编号错误',aux={},
                       shardCheck=dict(status='invalid',files=[dict(file='draft-00002-of-00002.gguf',
                                                                     expected_idx=1,split_no=0)])),
    }
    with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
        root=Path(folder)
        base=m.BASE
        page=(base/'index.html').read_text(encoding='utf8').replace('</html>',CHECK+'</html>')
        (root/'index.html').write_text(page,encoding='utf8')
        for script in ('ui.js','workspace.js','studio.js','settings.js'):
            shutil.copyfile(base/script,root/script)
        origin=f'http://127.0.0.1:{server.server_port}'
        engines={'ROCm simulated':root/'llama-server.exe'}
        next(iter(engines.values())).touch()
        cfg=m.tuning.normalize(dict(model='main',engine='ROCm simulated',ctx=4096,layers=99,fa='auto',
                                    vision='vision',spec='draft-simple',draft='draft',embdOffload='per_layer_cpu'),
                               models,engines)
        state=dict(m.state,models=models,engines=list(engines),default='main',prefs={},active=cfg,used=0,
                   engineCaps={'ROCm simulated':m.tuning.engine_caps(help_text)},history=[],results=[],profiles={},winners={},
                   vramComparison=dict(config=cfg,requested=cfg,expected_weights=11*gib,expected_kv=gib//2,
                                       expected_total=11*gib+gib//2,system_delta=12*gib,difference=gib//2))
        state['stalePresets']=[dict(preset='异常草稿',reason='草稿模型缺少分片 draft-00002-of-00002.gguf')]
        with patch.multiple(m,BASE=root,DATA=root,ORIGIN=origin,state=state,models=models,engines=engines), \
             patch.object(m.tuning,'capabilities',return_value=help_text):
            library=m.projects.Library(state,m.read,m.save)
            library.change(dict(op='preset',name='全部权重',value=dict(config=cfg,sampling={})))
            library.change(dict(op='preset',name='异常草稿',value=dict(config=dict(cfg,draft='invalid'),sampling={})))
            worker=Thread(target=server.serve_forever,daemon=True)
            worker.start()
            try:
                result=subprocess.run([str(browser),'--headless','--disable-background-networking',
                                       '--no-first-run',f'--user-data-dir={root/"chrome"}',
                                       '--virtual-time-budget=9000','--dump-dom',origin],
                                      capture_output=True,encoding='utf8',errors='replace',timeout=35,check=True)
                line=next((line for line in result.stdout.splitlines() if '<pre id="round2-check">' in line),'')
                if '<pre id="round2-check">PASS |' not in line:
                    raise AssertionError(line or 'Browser did not reach the interaction checks')
                print(line[line.index('<pre id="round2-check">'):].split('</pre>',1)[0])
            finally:
                server.shutdown()
                worker.join()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--browser',type=Path,default=Path(os.environ['ProgramFiles'])/'Google/Chrome/Application/chrome.exe')
    run(parser.parse_args().browser)
