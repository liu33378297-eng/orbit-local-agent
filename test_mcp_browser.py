"""Run the MCP settings UI against a temporary Orbit instance and disposable servers."""
import argparse
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from unittest.mock import patch

import manager as m
import orbit_mcp
import orbit_tools
from test_mcp import SERVER_SCRIPT, temporary_env


CHECK = r"""
<script>
(async()=>{
 const evidence=document.body.appendChild(document.createElement('pre'))
 evidence.id='mcp-check'
 const until=async predicate=>{
  for(let i=0;i<220;i++){
   if(predicate())return
   if(s?.error)throw Error(s.error)
   await new Promise(resolve=>setTimeout(resolve,80))
  }
  throw Error('Timed out: '+predicate)
 }
 const verify=(condition,message)=>{if(!condition)throw Error(message)}
 const server=alias=>s?.mcpServers?.find(row=>row.alias===alias)
 const card=alias=>[...$('mcpServers').children].find(row=>row.querySelector('b')?.textContent===alias)
 const button=(alias,label)=>[...card(alias).querySelectorAll('button')].find(node=>node.textContent===label)
 const row=name=>[...$('mcpEnvRows').children].find(node=>node.children[0].value===name)
 const changeImport=source=>{
  $('mcpImportSource').value=source
  $('mcpImportSource').dispatchEvent(new Event('input'))
 }
 try{
  await until(()=>card('one')&&card('two'))
  $('toSettings').click()
  const firstPid=server('one').pid,otherPid=server('two').pid
  verify(firstPid&&otherPid&&firstPid!==otherPid,'Two independent processes required')
  verify(!JSON.stringify(s.mcpServers).includes('FAKE_MCP_BROWSER'),'Credential in initial /state')
  button('one','编辑').click()
  verify($('mcpCwd').value.endsWith('working dir with spaces'),'Working directory did not round-trip')
  verify($('mcpTrust').value==='confirm','Default trust policy must be confirm')
  verify(JSON.parse($('mcpArgs').value).at(-1)==='arg with spaces','Argument boundaries changed')
  verify(row('LEGACY_TOKEN').children[1].value==='keep'&&!row('LEGACY_TOKEN').children[2].value,'Saved value must be kept without echo')
  verify(row('ORBIT_MCP_CHILD_SECRET').children[2].value==='ORBIT_MCP_BROWSER_SOURCE','Reference source was not filled')
  const ordinary=row('ORBIT_MCP_SHARED').children
  ordinary[1].value='value';ordinary[1].dispatchEvent(new Event('change'));ordinary[2].value='browser edit'
  row('ORBIT_MCP_EMPTY').children[3].click()
  $('addMcpEnv').click()
  const added=$('mcpEnvRows').lastElementChild.children
  added[0].value='ORBIT_MCP_NEW_EMPTY'
  $('saveMcpServer').click()
  await until(()=>!s.busy&&server('one')?.status==='待重连')
  verify(server('two').pid===otherPid,'Editing restarted the other service')
  button('one','停用').click()
  await until(()=>!s.busy&&!server('one').enabled)
  button('one','启用').click()
  await until(()=>!s.busy&&server('one').enabled)
  verify(!server('one').pid&&server('two').pid===otherPid,'Enable/disable unexpectedly started a process')
  const command=server('one').command, args=server('one').args,cwd=server('one').cwd
  $('mcpImportSource').closest('details').open=true
  changeImport('{')
  $('previewMcpImport').click()
  await until(()=>$('mcpImportPreview').textContent.includes('JSON 格式无效'))
  verify($('confirmMcpImport').disabled,'Invalid import was confirmable')
  const source=JSON.stringify({mcpServers:{imported:{transport:'stdio',enabled:true,command,args,cwd,
    env:{ORBIT_MCP_SHARED:'imported value'},envRefs:{ORBIT_MCP_CHILD_SECRET:'ORBIT_MCP_BROWSER_SOURCE'}}}})
  changeImport(source)
  $('previewMcpImport').click()
  await until(()=>!$('confirmMcpImport').disabled)
  verify(!server('imported')&&!$('mcpImportPreview').textContent.includes('imported value'),'Import preview wrote or echoed configuration')
  $('confirmMcpImport').click()
  await until(()=>!s.busy&&server('imported'))
  verify(!server('imported').pid&&server('two').pid===otherPid,'Import started a service')
  let confirmed=0
  window.confirm=()=>{confirmed++;return true}
  button('one','测试/重连').click()
  await until(()=>!s.busy&&server('one').status==='已连接')
  verify(confirmed===1&&server('one').pid!==firstPid&&server('two').pid===otherPid,'Reconnect must restart only the confirmed target')
  button('imported','编辑').click()
  $('mcpTrust').value='allowReadOnly'
  $('saveMcpServer').click()
  await until(()=>!s.busy&&server('imported')?.trust==='allowReadOnly')
  verify(card('imported').textContent.includes('只读放行'),'Trust badge did not update on card')
  button('http','编辑').click()
  verify($('mcpStdioFields').hidden&&!$('mcpHttpFields').hidden&&
         $('mcpKeyEnv').value==='ORBIT_API_MCP_BROWSER','HTTP keyEnv control did not round-trip')
  evidence.textContent='PASS | edit, env rows, whitespace, enable/disable, verified import, targeted reconnect, trust policy, HTTP keyEnv'
 }catch(error){evidence.textContent='FAIL | '+error.message}
})()
</script>
"""


def run(browser):
    with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
        root=Path(folder)
        base=m.BASE
        cwd=root/'working dir with spaces'
        cwd.mkdir()
        script=root/'MCP fixture.py'
        script.write_text(SERVER_SCRIPT,encoding='utf8')
        page=(base/'index.html').read_text(encoding='utf8').replace('</html>',CHECK+'</html>')
        (root/'index.html').write_text(page,encoding='utf8')
        for name in ('ui.js','workspace.js','studio.js','settings.js'):
            shutil.copyfile(base/name,root/name)
        origin=f'http://127.0.0.1:{server.server_port}'
        state=dict(m.state,active=None,history=[],prefs={},models={},engines=[],results=[],
                   events=[],profiles={},winners={},busy=False,error='')
        file=root/'mcp.json'
        fixture=dict(transport='stdio',enabled=True,command=sys.executable,cwd=str(cwd),
                     args=['-u',str(script),'arg with spaces'],timeout=4,disabledTools=['write_note'])
        one=dict(fixture,env={'ORBIT_MCP_SHARED':'initial','ORBIT_MCP_EMPTY':'','LEGACY_TOKEN':'FAKE_MCP_BROWSER_LEGACY'},
                 envRefs={'ORBIT_MCP_CHILD_SECRET':'ORBIT_MCP_BROWSER_SOURCE'})
        two=dict(fixture,env={'ORBIT_MCP_SHARED':'other'})
        http=dict(transport='http',enabled=False,url='http://127.0.0.1:8080/mcp',keyEnv='ORBIT_API_MCP_BROWSER')
        orbit_mcp.save_config(file,dict(one=one,two=two,http=http))
        with (patch.multiple(m,BASE=root,DATA=root,ORIGIN=origin,state=state,proc=None,runtime=None),
              temporary_env(ORBIT_MCP_BROWSER_SOURCE='FAKE_MCP_BROWSER_SOURCE_VALUE')):
            library=m.projects.Library(state,m.read,m.save)
            tools=orbit_tools.Tools(state,lambda:None,None,lambda _:True)
            tools.mcp_mgr=orbit_mcp.MCPManager(file,root)
            with patch.object(m.agent,'tools',tools), patch.object(m,'library',library):
                worker=Thread(target=server.serve_forever,daemon=True)
                try:
                    tools.discover()
                    worker.start()
                    result=subprocess.run([str(browser),'--headless','--disable-background-networking',
                                           '--no-first-run',f'--user-data-dir={root/"chrome"}',
                                           '--virtual-time-budget=27000','--dump-dom',origin],
                                          capture_output=True,encoding='utf8',errors='replace',timeout=50,check=True)
                    line=next((line for line in result.stdout.splitlines() if '<pre id="mcp-check">' in line),'')
                    if '<pre id="mcp-check">PASS |' not in line:
                        raise AssertionError(line or 'Browser did not reach the MCP interaction checks')
                    print(line[line.index('<pre id="mcp-check">'):].split('</pre>',1)[0])
                    edited=tools.mcp_mgr.servers()['one']
                    assert edited==dict(one,env={'ORBIT_MCP_SHARED':'browser edit','ORBIT_MCP_NEW_EMPTY':'',
                                                'LEGACY_TOKEN':'FAKE_MCP_BROWSER_LEGACY'})
                    assert tools.mcp_mgr.servers()['two']==two
                    assert tools.mcp_mgr.servers()['imported']['trust']=='allowReadOnly'
                    output=json.loads(tools.run('mcp.one.ping',{'environment':True},'human'))
                    assert output['value']=='browser edit' and output['secret']=='***'
                    assert next(row for row in state['mcpServers'] if row['alias']=='one')['callCount']==1
                finally:
                    if worker.is_alive():
                        server.shutdown()
                        worker.join()
                    tools.close_mcp()
            code="""
import json,sys
from pathlib import Path
from orbit_mcp import MCPManager
path=Path(sys.argv[1])
mgr=MCPManager(path,path.parent)
try:
    mgr.discover(lambda:None,'one')
    result=json.loads(mgr.call('mcp.one.ping',{'environment':True},lambda:None))
    assert result['value']=='browser edit' and result['secret']=='***'
    by_alias={row['alias']:row for row in mgr.status()}
    assert by_alias['one']['trust']=='confirm'
    assert by_alias['imported']['trust']=='allowReadOnly'
    assert next(t for t in by_alias['one']['tools'] if t['name']=='ping')['readOnly'] is True
finally:
    mgr.close_all()
"""
            subprocess.run([sys.executable,'-X','utf8','-c',code,str(file)],cwd=base,check=True,timeout=20)
            print('PASS | configuration reopened in a separate process and used by a new stdio child')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--browser',type=Path,default=Path(os.environ['ProgramFiles'])/'Google/Chrome/Application/chrome.exe')
    run(parser.parse_args().browser)
