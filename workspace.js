let activeProject='',activeThread='',archived=false,filterIds=null,searchSerial=0
 let projectKey='',sessionsKey='',presetKey='',previewKey='',adding=false,modelListKey='',memoryKey='',skillKey='',mcpKey='',pluginKey=''
const SCOPE_NAMES={global:'全局',project:'项目',session:'会话'}
function renderSkills(){
 if(!$('skillList'))return
 const dirs=s.skillDirs||{global:[],project:[]},skills=s.skills||[],invalid=s.skillsInvalid||[],manual=s.manualSkills||[]
 if(!$('skillGlobalDirs').matches(':focus'))$('skillGlobalDirs').value=(dirs.global||[]).join('\n')
 if(!$('skillProjectDirs').matches(':focus'))$('skillProjectDirs').value=(dirs.project||[]).join('\n')
 const key=JSON.stringify([skills,invalid,manual])
 if(key===skillKey)return
 skillKey=key
 $('skillStatus').textContent=`已发现 ${skills.length} 个技能 · 无效/冲突 ${invalid.length} 个`
 const box=$('skillList')
 box.replaceChildren()
 for(const sk of skills){
  const card=el('div','','mem-item')
  const meta=el('div','','mem-meta')
  meta.append(el('span',sk.scope==='project'?'项目':'全局','mem-badge'),el('b',sk.name),el('span',sk.path,'push'))
  const row=el('div','','row')
  const enLab=el('label');const en=el('input');en.type='checkbox';en.checked=sk.enabled!==false
  en.onchange=()=>libraryAction('toggleSkill',{id:sk.id,enabled:en.checked})
  enLab.append(en,' 启用')
  const manLab=el('label');const man=el('input');man.type='checkbox';man.checked=manual.includes(sk.id)
  man.onchange=()=>{
   const next=man.checked?[...new Set([...manual,sk.id])]:manual.filter(x=>x!==sk.id)
   libraryAction('setManualSkills',{ids:next})
  }
  manLab.append(man,' 手动指定')
  row.append(enLab,manLab)
  card.append(meta,el('div',sk.description,'mem-text'),row)
  box.append(card)
 }
 for(const bad of invalid){
  const card=el('div','','mem-item mem-omitted')
  card.append(el('div',`[无效 · ${bad.scope}] ${bad.reason}`,'mem-meta'),el('div',bad.path,'mem-text'))
  box.append(card)
 }
}

let mcpEditing=null, mcpImport=null, mcpPreviewGeneration=0
const MCP_TRUST_LABELS={confirm:'人工确认',allowReadOnly:'只读放行',review:'模型审核',allow:'信任放行'}

function mcpTransportFields(){
 const http=$('mcpTransport').value==='http'
 $('mcpStdioFields').hidden=http
 $('mcpHttpFields').hidden=!http
 $('mcpCmdLabel').textContent=http?'HTTP MCP URL':'stdio 命令（.exe 绝对路径）'
}

function mcpEnvRow(name='',mode='value',value=''){
 const row=el('div','','row')
 const nameInput=el('input'),kind=el('select'),data=el('input')
 nameInput.value=name;nameInput.placeholder='变量名';nameInput.setAttribute('aria-label','变量名')
 kind.setAttribute('aria-label','值类型')
 data.value=value;data.setAttribute('aria-label','变量值或引用名')
 if(mode==='keep')kind.add(new Option('保持已保存值','keep'))
 kind.add(new Option('普通字符串','value'))
 kind.add(new Option('系统变量引用','ref'))
 kind.value=mode
 const update=()=>{
  nameInput.readOnly=kind.value==='keep'
  data.disabled=kind.value==='keep'
  data.placeholder={keep:'已保存',value:'文字值（允许为空）',ref:'如 ORBIT_EXA_KEY'}[kind.value]
 }
 kind.onchange=()=>{data.value='';update()}
 update()
 row.append(nameInput,kind,data,control('移除',()=>row.remove()))
 $('mcpEnvRows').append(row)
}

function editMcp(row=null){
 mcpEditing=row
 const tr=row?.transport||'stdio'
 $('mcpEditor').open=true
 $('mcpAlias').readOnly=!!row
 $('mcpAlias').value=row?.alias||''
 $('mcpTransport').value=tr
 $('mcpCmd').value=(tr==='http'?row?.url:row?.command)||''
 $('mcpCwd').value=row?.cwd||''
 $('mcpArgs').value=JSON.stringify(row?.args||[])
 $('mcpKeyEnv').value=row?.keyEnv||''
 $('mcpTimeout').value=row?.timeout??''
 $('mcpTrust').value=row?.trust||'confirm'
 $('mcpEnabled').checked=row?.enabled??true
 $('mcpEnvRows').replaceChildren()
 for(const name of row?.envNames||[])mcpEnvRow(name,'keep')
 for(const [name,value] of Object.entries(row?.envRefs||{}))mcpEnvRow(name,'ref',value)
 mcpTransportFields()
 $('mcpAlias').focus()
}

$('mcpTransport').onchange=mcpTransportFields
$('addMcpEnv').onclick=()=>mcpEnvRow()
$('newMcpServer').onclick=()=>editMcp()
$('saveMcpServer').onclick=()=>{
 const alias=$('mcpAlias').value.trim(),transport=$('mcpTransport').value
 if(!alias){notice('请填写 MCP 服务名');return}
 const trust=$('mcpTrust').value||'confirm'
 const changes={transport,enabled:$('mcpEnabled').checked,timeout:$('mcpTimeout').value?+$('mcpTimeout').value:null}
 if(mcpEditing||trust!=='confirm')changes.trust=trust
 const target=$('mcpCmd').value.trim()
 if(transport==='http')Object.assign(changes,{url:target,keyEnv:$('mcpKeyEnv').value.trim()})
 else{
  let args
  try{args=JSON.parse($('mcpArgs').value||'[]')}catch(_){notice('MCP 启动参数需要 JSON 字符串数组');return}
  if(!Array.isArray(args)||args.some(item=>typeof item!=='string')){notice('MCP 启动参数需要 JSON 字符串数组');return}
  Object.assign(changes,{command:target,cwd:$('mcpCwd').value.trim(),args})
 }
 if(mcpEditing)for(const [key,value] of Object.entries(changes)){
  if(JSON.stringify(mcpEditing[key])===JSON.stringify(value))delete changes[key]
 }
 const payload={op:'update',alias,changes}
 if(transport==='stdio')payload.envRows=[...$('mcpEnvRows').children].map(row=>{
  const [name,mode,value]=row.children
  return {name:name.value,mode:mode.value,value:value.value}
 })
 act('mcp',payload)
}

function clearMcpImport(){
 ++mcpPreviewGeneration
 mcpImport=null
 $('confirmMcpImport').disabled=true
 $('mcpImportPreview').replaceChildren()
}
$('mcpImportSource').oninput=clearMcpImport
$('previewMcpImport').onclick=async()=>{
 clearMcpImport()
 const source=$('mcpImportSource').value,session=s?.sessionId,generation=mcpPreviewGeneration
 if(!session)return
 const box=$('mcpImportPreview')
 try{
  const response=await fetch('/mcp',{method:'POST',headers:{'Content-Type':'application/json','X-Local':localToken},
                                   body:JSON.stringify({op:'previewImport',session,source})})
  if(!response.ok)throw Error('无法验证 MCP 配置，请在当前任务空闲时重试')
  const result=await response.json()
  if(generation!==mcpPreviewGeneration||session!==s?.sessionId)return
  if(result.error)throw Error(result.error)
  for(const row of result.services){
   const env=[...row.envNames,...Object.entries(row.envRefs).map(([name,source])=>name+' ← '+source)]
   const text=[row.operation+' '+row.alias,row.transport==='http'?row.url:row.command,row.cwd,
               row.enabled?'启用':'停用',row.trust&&row.trust!=='confirm'?MCP_TRUST_LABELS[row.trust]||row.trust:'',
               env.length?'环境变量 '+env.join('、'):''].filter(Boolean).join(' · ')
   box.append(el('div',text,'mem-text'))
  }
  box.append(el('small','确认导入会保存列出的服务。需要连接时，请再使用「测试/重连」。'))
  mcpImport={source,session,revision:result.revision}
  $('confirmMcpImport').disabled=false
 }catch(e){if(generation===mcpPreviewGeneration)box.textContent=e.message}
}
$('confirmMcpImport').onclick=()=>{
 if(!mcpImport||mcpImport.session!==s?.sessionId||mcpImport.source!==$('mcpImportSource').value||waiting||s.busy)return
 const {source,revision}=mcpImport
 clearMcpImport()
 act('mcp',{op:'import',source,revision})
}

function renderMCP(){
 const box=$('mcpServers')
 if(!box)return
 const rows=s.mcpServers||[]
 const key=JSON.stringify(rows)
 if(key===mcpKey)return
 mcpKey=key
 box.replaceChildren()
 for(const r of rows){
  const card=el('div','','mem-item')
  const meta=el('div','','mem-meta')
  meta.append(el('span',r.transport.toUpperCase(),'mem-badge'),el('span',MCP_TRUST_LABELS[r.trust]||'人工确认','mem-badge'),el('b',r.alias),el('span',`${r.status}${r.pid?' · PID '+r.pid:''} · 调用 ${r.callCount||0} 次`,'push'))
  card.append(meta)
  if(r.lastError)card.append(el('div','最近错误：'+r.lastError,'mem-text'))
  const actions=el('div','','row')
  const connect=control('测试/重连',()=>{
   if(confirm('连接会启动或访问 MCP 服务 '+r.alias+'。继续？'))act('mcp',{op:'reconnect',alias:r.alias})
  })
  connect.disabled=!r.enabled
  actions.append(control('编辑',()=>editMcp(r)),connect,
   control(r.enabled?'停用':'启用',()=>act('mcp',{op:'setEnabled',alias:r.alias,enabled:!r.enabled})))
  card.append(actions)
  if(r.tools&&r.tools.length){
   const tbox=el('div','','mem-meta')
   for(const t of r.tools){
    const lab=el('label');const cb=el('input');cb.type='checkbox';cb.checked=t.enabled
    cb.onchange=()=>act('mcp',{op:'toggleTool',alias:r.alias,tool:t.name,enabled:cb.checked})
    if(t.readOnly)lab.title='工具声明 readOnlyHint=true'
    lab.append(cb,' '+t.name+(t.readOnly?' (只读)':''))
    tbox.append(lab)
   }
   card.append(tbox)
  }
  box.append(card)
 }
}

function renderPlugins(){
 const box=$('pluginList')
 if(!box)return
 const rows=s.plugins||[],bad=s.pluginsInvalid||[]
 const key=JSON.stringify([rows,bad])
 if(key===pluginKey)return
 pluginKey=key
 box.replaceChildren()
 for(const p of rows){
  const card=el('div','','mem-item')
  const meta=el('div','','mem-meta')
  meta.append(el('span','Python','mem-badge'),el('b',p.name),el('span',`超时 ${p.timeout}s`,'push'))
  const row=el('div','','row')
  const lab=el('label');const cb=el('input');cb.type='checkbox';cb.checked=!!p.enabled
  cb.onchange=()=>libraryAction('togglePlugin',{name:p.name,enabled:cb.checked})
  lab.append(cb,' 启用（当前项目）')
  row.append(lab)
  card.append(meta,el('div',p.description,'mem-text'),row)
  box.append(card)
 }
 for(const b of bad){
  const card=el('div','','mem-item mem-omitted')
  card.append(el('div','[无效插件] '+b.reason,'mem-meta'),el('div',b.dir,'mem-text'))
  box.append(card)
 }
 if(!rows.length&&!bad.length)box.append(el('small','未发现插件'))
}

function renderMemories(force=false){
 renderSkills();renderMCP();renderPlugins()
 const data=s.memories||{global:[],project:[],session:[]}
 const cands=s.memoryCandidates||[],conflicts=s.memoryConflicts||[],emb=s.embedding||{}
 if($('memoryExtract'))$('memoryExtract').checked=!!s.memoryExtract
 if($('embEnabled')&&!$('embUrl').matches(':focus')&&!$('embModel').matches(':focus')&&!$('embKeyEnv').matches(':focus')){
  $('embEnabled').checked=!!emb.enabled
  $('embUrl').value=emb.url||'http://127.0.0.1:1234/v1'
  $('embModel').value=emb.model||'nomic-embed-text-v1.5'
  $('embKeyEnv').value=emb.keyEnv||''
  $('embInfo').textContent=(emb.model||'未选模型')+(emb.dimensions?' · '+emb.dimensions+' 维':' · 未测维度')
 }
 const filter=$('memoryFilter')?$('memoryFilter').value:'all'
 const q=($('memorySearch')?$('memorySearch').value:'').trim().toLowerCase()
 const key=JSON.stringify([data,cands,conflicts,filter,q])
 if(!force&&key===memoryKey)return
 memoryKey=key
 const candBox=$('memoryCandidates')
 if(candBox){
  candBox.replaceChildren()
  if(cands.length){
   candBox.append(el('h3',`待确认候选 (${cands.length})`))
   for(const c of cands){
    const card=el('div','','mem-item')
    card.append(el('div',`[候选 · ${SCOPE_NAMES[c.scope]||c.scope}] 出处：${c.quote||'—'}`,'mem-meta'))
    const ed=el('textarea');ed.rows=2;ed.maxLength=2000;ed.value=c.content
    const scSel=el('select');for(const [k,v] of Object.entries(SCOPE_NAMES))scSel.append(new Option(v,k))
    scSel.value=c.scope||'project'
    const okBtn=control('接受',()=>libraryAction('resolveCandidate',{id:c.id,action:'accept',scope:scSel.value,content:ed.value}))
    okBtn.className='primary'
    const noBtn=control('拒绝',()=>libraryAction('resolveCandidate',{id:c.id,action:'reject'}))
    card.append(ed,el('div','','row'))
    card.lastChild.append(scSel,okBtn,noBtn)
    candBox.append(card)
   }
  }
 }
 const confBox=$('memoryConflicts')
 if(confBox){
  confBox.replaceChildren()
  if(conflicts.length){
   confBox.append(el('h3',`记忆冲突 (${conflicts.length})`))
   for(const cf of conflicts){
    const card=el('div','','mem-item')
    card.append(el('div',`[冲突 · ${SCOPE_NAMES[cf.scope]||cf.scope}]`,'mem-meta'))
    card.append(el('div',`旧（${cf.old.source||'—'}）：${cf.old.content}`,'mem-text'))
    card.append(el('div',`新（${cf.new.source||'—'}）：${cf.new.content}`,'mem-text'))
    const row=el('div','','row')
    row.append(
     control('用新值替换',()=>libraryAction('resolveConflict',{id:cf.id,resolution:'replace'})),
     control('保留旧值',()=>libraryAction('resolveConflict',{id:cf.id,resolution:'keep'})),
     control('新值限定为会话例外',()=>libraryAction('resolveConflict',{id:cf.id,resolution:'scope',scope:'session'}))
    )
    card.append(row)
    confBox.append(card)
   }
  }
 }
 const all=['global','project','session'].flatMap(sc=>(data[sc]||[]).map(m=>({...m,scope:sc})))
 const shown=all.filter(m=>(filter==='all'||m.scope===filter)&&(!q||m.content.toLowerCase().includes(q)||(m.source||'').toLowerCase().includes(q)))
 $('memoryStatus').textContent=`共 ${all.length} 条（全局 ${(data.global||[]).length} · 项目 ${(data.project||[]).length} · 会话 ${(data.session||[]).length}）`
 const box=$('memoryList')
 box.replaceChildren()
 if(!shown.length){box.append(el('small',all.length?'没有匹配的记忆':'暂无记忆'));return}
 for(const m of shown){
  const card=el('div','','mem-item')
  const meta=el('div','','mem-meta')
  const ts=m.updated?new Date(m.updated*1000).toLocaleString():''
  meta.append(el('span',SCOPE_NAMES[m.scope]||m.scope,'mem-badge'),el('span','来源：'+(m.source||'未知')),el('span',ts,'push'))
  const body=el('div',m.content,'mem-text')
  const actions=el('div','','row')
  const editBtn=control('编辑',()=>{
   const editor=el('textarea')
   editor.rows=3;editor.maxLength=2000;editor.value=m.content
   const saveBtn=control('保存',()=>{
    const val=editor.value.trim()
    if(val)libraryAction('editMemory',{scope:m.scope,id:m.id,content:val})
   })
   saveBtn.className='primary'
   const cancelBtn=control('取消',()=>renderMemories(true))
   body.replaceWith(editor)
   actions.replaceChildren(saveBtn,cancelBtn)
  })
  const delBtn=control('删除',()=>{if(confirm('删除这条记忆？不会影响原始对话。'))libraryAction('deleteMemory',{scope:m.scope,id:m.id})})
  actions.append(editBtn,delBtn)
  card.append(meta,body,actions)
  box.append(card)
 }
}
function control(text,handler,id){
 const b=el('button',text,'plain')
 b.onclick=handler
 if(id)b.id=id
 return b
}
const libraryAction=(op,d={})=>{
 if(['project','createProject','new','open','archive','delete','import'].includes(op)){
  if(typeof removePhoto==='function')removePhoto()
  if(typeof removeTextAttachment==='function')removeTextAttachment()
 }
 return act('library',{op,...d})
}
const EFFORT_LEVELS=['','off','low','medium','high']
const EFFORT_NAMES={'':'自动','off':'关闭','low':'低','medium':'中','high':'高'}
function syncEffortLabel(){
 const el=$('reasoningEffort'),lab=$('reasoningEffortLabel')
 if(el&&lab)lab.textContent=EFFORT_NAMES[EFFORT_LEVELS[+el.value]||'']||'自动'
}
if($('reasoningEffort'))$('reasoningEffort').oninput=syncEffortLabel
if($('limitMaxOutput'))$('limitMaxOutput').onchange=()=>{ $('maxOutput').disabled=!$('limitMaxOutput').checked }
if($('limitReasoningBudget'))$('limitReasoningBudget').onchange=()=>{
 const on=$('limitReasoningBudget').checked
 $('reasoningBudget').disabled=!on
 if($('reasoningMsgWrap'))$('reasoningMsgWrap').hidden=!on
}
const sampleConfig=()=>({
 temperature:+$('temperature').value,
 topP:+$('topP').value,
 topK:+$('topK').value,
 minP:+$('minP').value,
 repeatPenalty:+$('repeatPenalty').value,
 presencePenalty:+$('presencePenalty').value,
 maxOutput:$('limitMaxOutput').checked?+$('maxOutput').value:0,
 reasoningBudget:$('limitReasoningBudget').checked?+$('reasoningBudget').value:0,
 reasoningBudgetMessage:$('reasoningBudgetMessage')?$('reasoningBudgetMessage').value.trim():'',
 reasoningEffort:EFFORT_LEVELS[+($('reasoningEffort')?.value||0)]||''
})
const isExternal=()=>$('backend').value!=='local'
function chosen(){
 return isExternal()?{external:true,engine:$('backend').value,url:$('apiUrl').value.trim(),keyEnv:$('keyEnv').value.trim(),
   model:$('apiModel').value.trim(),ctx:+$('apiCtx').value}:config()
}
function setBackend(){
 $('localConfig').hidden=isExternal()
 $('external').hidden=!isExternal()
 if(s){details();tuningStatus()}
}
function applyChoice(item){
 let c=item?.config
 $('backend').value=c?.external?c.engine:'local'
 if(c?.external){
  $('apiUrl').value=c.url;$('apiModel').value=c.model;$('keyEnv').value=c.keyEnv;$('apiCtx').value=c.ctx
 }else applyConfig(c||{model:s.default,engine:s.engines[0]})
 let params={temperature:.2,topP:1,topK:40,minP:.05,repeatPenalty:1.0,presencePenalty:0.0,maxOutput:1536,reasoningBudget:0,reasoningBudgetMessage:'',reasoningEffort:'',...item?.sampling}
 for(let k of ['temperature','topP','topK','minP','repeatPenalty','presencePenalty'])$(k).value=params[k]
 const hasLimit=params.maxOutput>0
 $('limitMaxOutput').checked=hasLimit
 $('maxOutput').disabled=!hasLimit
 $('maxOutput').value=hasLimit?params.maxOutput:1536
 const hasRb=params.reasoningBudget>0
 $('limitReasoningBudget').checked=hasRb
 $('reasoningBudget').disabled=!hasRb
 $('reasoningBudget').value=hasRb?params.reasoningBudget:8192
 if($('reasoningMsgWrap'))$('reasoningMsgWrap').hidden=!hasRb
 if($('reasoningBudgetMessage'))$('reasoningBudgetMessage').value=params.reasoningBudgetMessage||''
 if($('reasoningEffort')){
  const idx=EFFORT_LEVELS.indexOf(params.reasoningEffort||'')
  $('reasoningEffort').value=idx>=0?idx:0
  syncEffortLabel()
 }
 setBackend()
}
function openPanel(id){
 if(id==='runPanel'){
  if(typeof openSettingsView==='function')openSettingsView('model')
  return
 }
 if(id==='library'){
  if(window.innerWidth<=860){
   $('chatView')?.classList.remove('sidebar-collapsed')
   $(id).classList.toggle('expanded')
  }else{
   $(id).classList.remove('expanded')
   $('chatView')?.classList.toggle('sidebar-collapsed')
  }
  return
 }
 $(id).classList.toggle('expanded')
 if($(id).classList.contains('expanded'))$(id).scrollIntoView({block:'start'})
}
if($('sessionsToggle'))$('sessionsToggle').onclick=()=>openPanel('library')
if($('collapseSidebarBtn'))$('collapseSidebarBtn').onclick=()=>openPanel('library')
if($('runSettings'))$('runSettings').onclick=()=>openPanel('runPanel')
$('backend').onchange=()=>{
 const registered=s.backends?.[$('backend').value]
 if(registered){applyChoice({config:registered,sampling:sampleConfig()});return}
 const port={'LM Studio':1234,vLLM:8000,SGLang:30000}[$('backend').value]
 if(port)$('apiUrl').value='http://127.0.0.1:'+port+'/v1'
 $('apiModel').value='';$('keyEnv').value='';$('apiList').replaceChildren();$('apiCount').textContent=''
 modelListKey='';setBackend()
}
$('listModels').onclick=()=>act('listModels')
$('probe').onclick=()=>act('probe')
$('savePreset').onclick=()=>{
 const name=prompt('预设名称，同名将覆盖')
 if(name?.trim())libraryAction('preset',{name:name.trim(),config:chosen(),sampling:sampleConfig()})
}
$('applyPreset').onclick=()=>applyChoice(s.presets[$('preset').value])
$('removePreset').onclick=()=>confirm('删除预设，并清除引用它的任务路由？')&&libraryAction('deletePreset',{name:$('preset').value})
$('saveRoutes').onclick=()=>{
 const routes={}
 for(let k of ['Chat','Agent','Summary','Review','Fallback'])if($('route'+k).value)routes[k.toLowerCase()]=$('route'+k).value
 if(routes.fallback&&!confirm('确认在服务故障时，将对话或 Agent 请求（可能含项目文件与工具结果）发送至备用预设 '+routes.fallback+'？'))return
 libraryAction('routes',{routes})
}
function projectForm(create){
 adding=create
 const p=s.projects.find(x=>x.id===s.projectId)
 $('projectHeading').textContent=create?'新建项目':'项目设置'
 $('projectTitle').value=create?'':p.name
 $('projectFolder').value=create?'':p.folder
 $('editFields').hidden=create
 $('system').value=s.system
 $('readRules').checked=s.useRules
 $('rules').textContent=s.rules||'未启用或未找到根目录 AGENTS.md。保存设置时重新读取。'
 $('projectDialog').showModal()
}
$('editProject').onclick=()=>projectForm(false)
$('newProject').onclick=()=>projectForm(true)
$('closeProject').onclick=()=>$('projectDialog').close()
$('commitProject').onclick=()=>{
 const name=$('projectTitle').value.trim(),folder=$('projectFolder').value.trim()
 if(!name||!folder)return alert('请填写名称和目录')
 $('projectDialog').close()
 libraryAction(adding?'createProject':'settings',{name,folder,system:$('system').value,agents:$('readRules').checked})
}
$('project').onchange=()=>libraryAction('project',{id:$('project').value})
$('newThread').onclick=()=>libraryAction('new')
$('archives').onclick=()=>{archived=!archived;sessionsKey='';renderLibrary()}
$('rename').onclick=()=>{
 const name=prompt('重命名当前对话',s.sessionTitle)
 if(name?.trim())libraryAction('rename',{id:s.sessionId,name})
}
$('archive').onclick=()=>libraryAction('archive',{id:s.sessionId})
$('deleteThread').onclick=()=>confirm('永久删除「'+s.sessionTitle+'」的本地对话记录？')&&libraryAction('delete',{id:s.sessionId})
$('export').onclick=()=>{
 const a=document.createElement('a')
 a.href=URL.createObjectURL(new Blob([JSON.stringify({name:s.sessionTitle,history:s.history},null,2)],{type:'application/json'}))
 a.download='Orbit-'+s.sessionId+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),3000)
}
$('import').onclick=()=>$('threadFile').click()
$('threadFile').onchange=async()=>{
 try{
  const f=$('threadFile').files[0]
  if(!f)return
  if(f.size>5*1024**2)throw Error('导入上限 5 MiB')
  const item=JSON.parse(await f.text())
  libraryAction('import',{item})
 }catch(e){alert(e.message)}finally{$('threadFile').value=''}
}
$('findThread').oninput=async()=>{
 const id=++searchSerial,q=$('findThread').value
 const matches=q?await (await fetch('/search?q='+encodeURIComponent(q))).json():null
 if(id===searchSerial){filterIds=matches;sessionsKey='';renderLibrary()}
}
function renderLibrary(){
 const activeTaskMeta=(s.task&&(!s.task.sessionId||s.task.sessionId===s.sessionId))?[s.task.id,s.task.status,s.task.rounds]:null
 const key=JSON.stringify([s.sessions,s.sessionId,archived,filterIds,s.busy,activeTaskMeta])
 if(key===sessionsKey)return
 sessionsKey=key
 $('archives').textContent=archived?'返回会话':'归档'
 const rows=s.sessions.filter(r=>r.archived===archived&&(!filterIds||filterIds.includes(r.id)))
 $('threadCount').textContent=(archived?'归档':'会话')+' · '+rows.length
 const list=$('sessions')
 list.replaceChildren()
 for(const x of rows){
  const b=el('button','','session'+(x.id===s.sessionId?' current':''))
  b.title=x.name
  const isCurrent=x.id===s.sessionId&&s.task&&(!s.task.sessionId||s.task.sessionId===x.id)
  const tStatus=isCurrent?s.task.status:(x.taskStatus||'')
  const tRounds=isCurrent?(s.task.rounds||0):(x.taskRounds||0)
  let turnLabel=x.turns+' 轮'
  if(tStatus==='执行中'){
   turnLabel=x.turns?`${x.turns} 轮 · 执行中`:`执行中 · 第 ${tRounds||1} 轮`
  }else if(tStatus==='已暂停'){
   turnLabel=x.turns?`${x.turns} 轮 · 暂停中`:`暂停中 · ${tRounds} 轮`
  }else if(tStatus==='已取消'&&!x.turns){
   turnLabel=`已取消 · ${tRounds} 轮`
  }
  b.append(el('span',x.name),el('small',turnLabel+' · '+new Date(x.updated*1000).toLocaleDateString('zh-CN')+(archived?' · 恢复':'')))
  b.disabled=s.busy
  b.onclick=()=>{libraryAction('open',{id:x.id});$('library').classList.remove('expanded');showContext(false)}
  list.append(b)
  if(archived)list.append(control('删除归档',()=>confirm('永久删除这条归档？')&&libraryAction('delete',{id:x.id})))
 }
 if(!rows.length)list.append(el('small','暂无匹配会话'))
}
function turnButtons(i){
 const bar=el('div','','turn')
 bar.append(control('从这里分支',()=>libraryAction('branch',{turn:i+1})))
 if(i+1<s.history.length/2)bar.append(control('回滚到这里',()=>confirm('回滚后的消息将保存在归档副本中。继续？')&&libraryAction('rollback',{turn:i+1})))
 bar.append(control(s.exclude.includes(i)?'恢复到上下文':'从上下文排除',()=>libraryAction('exclude',{turn:i})))
 return bar
}
function showContext(on){
 hideStudio()
 if(typeof closeSettingsView==='function')closeSettingsView()
 $('contextPane').hidden=!on
 $('contextButton').textContent=on?'返回对话':contextBadge()
 if(on){
  for(let id of ['chat','terminal','tools'])$(id).hidden=true
 }else tab('Chat')
}
$('contextButton').onclick=()=>showContext($('contextPane').hidden)
$('backChat').onclick=()=>showContext(false)
$('compress').onclick=()=>act('compress')
$('resetSummary').onclick=()=>libraryAction('resetSummary')
$('preview').onclick=()=>act('preview')
const rough=t=>Math.ceil(new TextEncoder().encode(String(t||'')).length/3)
function computeContextStats(){
 const u=s.usage||{},ctx=Number(u.ctx||s.active?.ctx||chosen()?.ctx||4096)
 const agentOn=!!$('agent')?.checked
 const activeTask=(s.task&&(!s.task.sessionId||s.task.sessionId===s.sessionId))?s.task:null
 const hist=Array.isArray(s.history)?s.history:[]
 const lastHist=hist.length?hist[hist.length-1]:null
 const taskCommitted=!!(activeTask&&lastHist?.role==='assistant'&&lastHist.taskTrace?.taskId===activeTask.id)
 const isPausedTask=!!(activeTask&&!taskCommitted&&activeTask.status==='已暂停')
 const isLiveTask=!!(activeTask&&!taskCommitted&&activeTask.status==='执行中')
 const includeTools=agentOn||isPausedTask||isLiveTask
 const toolTokens=includeTools?(Number(s.agentToolTokens)>0?Number(s.agentToolTokens):(950+((s.mcp||[]).length)*120)):0
 const skillChars=(s.skillTrace||[]).reduce((acc,sk)=>acc+rough((sk.name||'')+' '+(sk.reason||''))+16,0)
 const memTokens=Math.max(rough(s.memory||''),Number(s.memoryTrace?.used||0))
 const sysTokens=rough((s.summary||'')+(s.system||'')+(s.rules||''))+memTokens+skillChars
 const retained=hist.filter((m,i)=>i>=(s.compressed||0)*2&&!s.exclude?.includes(Math.floor(i/2)))
 const histTokens=retained.reduce((a,m)=>a+rough(m.content||'')+8,0)
 const draftTokens=rough($('input')?.value||'')
 const idleEstimate=histTokens+sysTokens+toolTokens+draftTokens

 let taskTurnEstimate=0
 if(activeTask&&!taskCommitted){
  const startIdx=Number(activeTask.handoffSummary?.throughTurn||0)
  const activeTurns=(activeTask.turns||[]).slice(startIdx)
  const turnsTok=activeTurns.reduce((a,tr)=>a+rough(JSON.stringify(tr))+12,0)
  const handoffTok=activeTask.handoffSummary?.summary?rough(activeTask.handoffSummary.summary)+24:0
  const goalTok=rough([activeTask.prompt||'',...(activeTask.notes||[])].join('\n'))+24
  taskTurnEstimate=goalTok+handoffTok+turnsTok+sysTokens+toolTokens
 }
 const liveFinalIn=Number(activeTask?.liveProgress?.finalUsage?.input||0)
 const liveFinalOut=Number(activeTask?.liveProgress?.finalUsage?.output||0)
 const recentInput=Number((!u.preview&&u.input)?u.input:liveFinalIn)
 const recentOutput=Number((!u.preview&&u.output)?u.output:liveFinalOut)
 const pausedEstimate=isPausedTask?(Math.max(taskTurnEstimate,recentInput)+draftTokens):0

 let n=idleEstimate
 let label='下轮单次估算'
 if(s.busy||isLiveTask){
  n=u.input?(Number(u.input)+Number(u.output||0)):Math.max(idleEstimate,taskTurnEstimate)
  label='当前推理占用'
 }else if(isPausedTask){
  n=pausedEstimate
  label='恢复单次估算'
 }
 const taskTotalTokens=activeTask?Number(activeTask.tokens||0):0
 return {
  n,ctx,u,agentOn,includeTools,toolTokens,activeTask,taskCommitted,isPausedTask,isLiveTask,
  recentInput,recentOutput,taskTotalTokens,label,
 }
}
function contextBadge(stats){
 const st=stats||computeContextStats()
 const tip=[
  `${st.label}：约 ${st.n} / ${st.ctx} tokens（${st.includeTools?`含工具定义约 ${st.toolTokens} tokens`:'普通对话，不含工具定义'}）`,
  `最近单次实测：${st.recentInput?`${st.u.estimated?'约 ':''}${st.recentInput} 输入 / ${st.recentOutput} 输出`:'暂无'}`,
  st.activeTask?`当前任务多轮累计：${st.activeTask.estimated?'约 ':''}${st.taskTotalTokens} tokens（${st.activeTask.rounds||0} 轮）`:'',
 ].filter(Boolean).join('\n')
 const btn=$('contextButton')
 if(btn){
  btn.title=tip
  const ratio=st.ctx>0?(st.n/st.ctx):0
  btn.classList.toggle('ctx-over',ratio>=0.98)
  btn.classList.toggle('ctx-warn',ratio>=0.8&&ratio<0.98)
 }
 return '上下文 ≈ '+st.n+' / '+st.ctx
}
$('input').addEventListener('input',()=>{if(s)$('contextButton').textContent=contextBadge()})
function renderContext(){
 const st=computeContextStats(),u=st.u
 if($('contextPane').hidden)$('contextButton').textContent=contextBadge(st)
 const key=JSON.stringify([
  s.contextView,s.memoryTrace,s.skillTrace,s.summary,s.exclude,s.compressed,s.history.length,u,
  st.activeTask?.id||'',st.activeTask?.status||'',st.activeTask?.rounds||0,st.activeTask?.tokens||0,
  (st.activeTask?.turns||[]).length,st.activeTask?.handoffSummary?.throughTurn||0,
  st.agentOn,$('input')?.value||'',st.ctx,s.agentToolTokens||0,
 ])
 if(key===previewKey)return
 previewKey=key
 $('summaryText').hidden=!s.summary
 $('summaryText').textContent=s.summary
 const parts=[]
 parts.push((u.preview?'输入预览':st.label)+' ≈ '+st.n+' / '+st.ctx)
 if(st.recentInput||st.recentOutput){
  parts.push(`最近单次实测 ${u.estimated?'约 ':''}${st.recentInput} 输入 / ${st.recentOutput} 输出`+(u.cached!=null?` · 缓存命中 ${u.cached}`:''))
 }else{
  parts.push('最近推理实测：暂无')
 }
 if(st.activeTask){
  parts.push(`任务多轮累计：${st.activeTask.estimated?'约 ':''}${st.taskTotalTokens} tokens（${st.activeTask.rounds||0} 轮）`)
 }
 $('usageText').textContent=parts.join(' · ')
 $('ctxBar').style.width=Math.min(100,100*(st.n/(st.ctx||1)))+'%'
 $('usageHelp').textContent=`已压缩前 ${s.compressed} 轮，排除 ${s.exclude.length} 轮。右下角显示「下轮/恢复单次请求预计占用 / ctx 上限」（${st.includeTools?`含工具定义约 ${st.toolTokens} tokens`:'勾选 Agent 会额外计入工具定义'}），区别于任务多轮累计总消耗；实际精确值以「预览对话输入」或后端返回为准。`
 const mt=$('memoryTrace')
 mt.replaceChildren()
 const trace=s.memoryTrace
 if(trace&&trace.budget!=null){
  const wrap=el('details')
  wrap.open=true
  wrap.append(el('summary',`记忆注入明细 · 选中 ${(trace.selected||[]).length} 条 / 省略 ${(trace.omitted||[]).length} 条 · 已用 ${trace.used||0} / 预算 ${trace.budget} tokens`))
  for(const item of (trace.selected||[])){
   const row=el('div','','mem-item')
   row.append(el('div',`[选中 · ${item.scopeLabel||item.scope}] 来源：${item.source||'—'} · 相关度 ${item.score} · 约 ${item.tokens} tokens · ${item.reason}`,'mem-meta'),el('div',item.content,'mem-text'))
   wrap.append(row)
  }
  for(const item of (trace.omitted||[])){
   const row=el('div','','mem-item mem-omitted')
   row.append(el('div',`[省略 · ${item.scopeLabel||item.scope}] 来源：${item.source||'—'} · 约 ${item.tokens} tokens · 原因：${item.reason}`,'mem-meta'),el('div',item.content,'mem-text'))
   wrap.append(row)
  }
  mt.append(wrap)
 }
 if(s.skillTrace&&s.skillTrace.length){
  const sw=el('details');sw.open=true
  sw.append(el('summary',`已加载技能 · ${s.skillTrace.length} 个`))
  for(const sk of s.skillTrace)sw.append(el('div',`[${sk.scope}] ${sk.name} · ${sk.reason}`,'mem-item'))
  mt.append(sw)
 }
 const box=$('contextParts')
 box.replaceChildren()
 for(const m of s.contextView){
  const item=el('details')
  item.append(el('summary',m.role+' · 约 '+m.tokens+' tokens'),el('pre',m.content));box.append(item)
 }
 for(let i=0;i<s.history.length;i+=2){
  const item=el('details'),n=i/2
  item.append(el('summary','第 '+(n+1)+' 轮 · '+(s.exclude.includes(n)?'已排除':n<s.compressed?'已摘要':'保留')+' · '+s.history[i].content.slice(0,50)),el('pre',s.history[i].content+'\n\n'+s.history[i+1].content),turnButtons(n))
  box.append(item)
 }
}
let registryKey=''
function updateWorkspace(){
 if(!s.projectId)return
 const registry=JSON.stringify(s.backends||{})
 if(registry!==registryKey){
  registryKey=registry
  const old=$('backend').value
  const kinds=['LM Studio','vLLM','SGLang','OpenAI Compatible',...Object.keys(s.backends||{})]
  options('backend',[['local','本机 llama.cpp'],...kinds.map(k=>[k,k])],old)
  if(s.backends?.[old])applyChoice({config:s.backends[old],sampling:sampleConfig()})
 }
 let changed=activeProject!==s.projectId
 if(changed||activeThread!==s.sessionId){
  if(activeThread){$('input').value='';$('command').value='';if($('pauseGuidance'))$('pauseGuidance').value='';removePhoto();if(typeof removeTextAttachment==='function')removeTextAttachment();sendPending=false;draft='';draftAttach=null;clientNotice='';showContext(false)}
  archived=false;filterIds=null;++searchSerial;$('findThread').value=''
  activeThread=s.sessionId;activeProject=s.projectId
  previewKey='';transcript='';memoryKey=''
  if(changed){
   $('mode').value='human';$('agent').checked=false;policy()
   applyChoice(s.prefs)
   presetKey=''
  }
 }
 let key=JSON.stringify(s.projects)
 if(key!==projectKey){projectKey=key;options('project',s.projects.map(p=>[p.id,p.name]),s.projectId)}
 $('project').value=s.projectId
 $('sessionName').textContent=s.sessionTitle
 $('folderBadge').textContent=s.workspace
 renderLibrary()
 const preset=JSON.stringify([s.presets,s.routes,s.stalePresets||[]])
 if(preset!==presetKey){
  presetKey=preset
  const reasons=new Map((s.stalePresets||[]).map(({preset,reason})=>[preset,reason]))
  const items=Object.keys(s.presets).map(name=>[name,reasons.has(name)?`${name}（${reasons.get(name)}）`:name])
  options('preset',items,$('preset').value)
  for(let k of ['Chat','Agent','Summary','Review','Fallback'])options('route'+k,[['',k==='Fallback'?'不自动切换':'跟随当前配置'],...items],s.routes[k.toLowerCase()]||'')
 }
 const currentRoute=s.routes[$('agent').checked?'agent':'chat']
 $('msgRoute').textContent=currentRoute?'预设 · '+currentRoute:isExternal()?$('backend').value:''
 let list=JSON.stringify(s.available)
 if(list!==modelListKey){
  modelListKey=list
  $('apiList').replaceChildren(...(s.available||[]).map(x=>new Option(x,x)))
  $('apiCount').textContent=s.available?s.available.length+' 个模型':''
 }
 $('cap').textContent=({native:'原生函数调用',schema:'JSON Schema',unknown:'尚未检测',unsupported:'未通过探测'})[s.capability]+(s.restarts?' · 已恢复 '+s.restarts+' 次':'')
 for(const id of ['project','newProject','editProject','newThread','rename','archive','deleteThread','import','export','commitProject','probe','listModels','savePreset','applyPreset','removePreset','saveRoutes','compress','preview','resetSummary','backend','temperature','topP','maxOutput','apiUrl','apiModel','apiCtx','keyEnv'])$(id).disabled=s.busy||waiting
 for(const id of ['applyPreset','removePreset'])$(id).disabled||=!$('preset').value
 $('compress').disabled||=s.compressed>=s.history.length/2
 $('resetSummary').disabled||=!s.compressed
 if(isExternal()){
  const fixed=s.backends?.[$('backend').value]
  $('serviceKind').textContent=fixed?.managed?'本机托管 · 选择后按需启动':fixed?'已注册的兼容接口':'OpenAI 兼容接口'
  if(fixed)for(const id of ['apiUrl','apiModel','keyEnv','apiCtx'])$(id).disabled=true
  $('load').textContent=fixed?.managed?'启动 / 连接':'选择服务';$('run').disabled=$('batch').disabled=true
  $('attach').disabled=s.busy||$('agent').checked
  $('summary').textContent=$('backend').value+' · '+$('apiModel').value
 }
 if(s.active?.external){
  $('active').textContent='外部 · '+s.active.model+' · '+s.active.ctx+' ctx'
  $('stop').textContent='断开'
 }else $('stop').textContent='卸载'
 if(s.failover)$('msgRoute').textContent='已切换 · '+s.failover
 renderContext()
}
