"""Orbit project library. IDs are opaque, the only disk destination is the library file."""
from pathlib import Path
from copy import deepcopy
import secrets
import time
import json
import orbit_memory
import orbit_plugins
import orbit_skills
import orbit_tools

def uid():
    return secrets.token_hex(10)

def title(value):
    value=value.strip()
    if not value or len(value)>100:
        raise ValueError('名称需为 1–100 个字符')
    return value

def thread(name='新对话',history=None):
    return dict(id=uid(),name=title(name),history=history or [],archived=False,
                summary='',through=0,exclude=[],memories=[],updated=time.time())

def project(name,folder):
    path=Path(folder.strip().strip('"')).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError('请输入已存在的工作目录绝对路径')
    t=thread()
    return dict(id=uid(),name=title(name),folder=str(path.resolve()),memory='',memory_migrated=True,memories=[],
                memoryCandidates=[],memoryConflicts=[],rejectedMemories=[],
                system='',agents=False,prefs={},presets={},routes={},current=t['id'],sessions={t['id']:t})

def validate_messages(rows):
    if not isinstance(rows,list) or len(rows)%2 or len(rows)>10000:
        raise ValueError('需要完整的用户与助手消息对')
    result=[]
    for i,row in enumerate(rows):
        role=('user','assistant')[i%2]
        if not isinstance(row,dict) or row.get('role')!=role or not isinstance(row.get('content'),str):
            raise ValueError('仅支持 user / assistant 文本对话')
        entry=dict(role=role,content=row['content'])
        if role=='assistant' and isinstance(row.get('reasoning'),str) and row['reasoning'].strip():
            entry['reasoning']=row['reasoning']
        if role=='assistant' and isinstance(row.get('taskTrace'),dict):
            entry['taskTrace']=deepcopy(row['taskTrace'])
        if role=='assistant' and isinstance(row.get('chatTrace'),dict):
            entry['chatTrace']=deepcopy(row['chatTrace'])
        result.append(entry)
    return result

def instructions(folder):
    root=Path(folder)
    p=root/'AGENTS.md'
    if not p.is_file() or p.resolve().parent!=root.resolve():
        return ''
    with p.open(encoding='utf-8-sig',errors='replace') as f:
        return f.read(12000)

class Library:
    def __init__(self,s,read,save):
        self.s,self.read,self.save=s,read,save
        self.db=read('library.json',None)
        created=self.db is None
        if created:
            p=project('默认项目',str(orbit_tools.BASE/'workspace'))
            p['memory']=s.get('memory','')
            p['memory_migrated']=False
            p['prefs']=s.get('prefs',{})
            t=p['sessions'][p['current']]
            t['history']=validate_messages(s['history'])
            if t['history']:
                t['name']='原有对话'
            self.db=dict(current=p['id'],memories=[],projects={p['id']:p})
        if self.migrate_memories() or created:
            self.flush()
        self.bind()

    def migrate_memories(self):
        changed='memories' not in self.db or not isinstance(self.db.get('memories'),list)
        self.db.setdefault('memories',[])
        self.db.setdefault('memoryExtract',False)
        self.db.setdefault('embedding',{'enabled':False,'url':'http://127.0.0.1:1234/v1','model':'nomic-embed-text-v1.5','keyEnv':'','dimensions':0})
        self.db.setdefault('skillDirs',[])
        for ukey in ('unassignedCandidates','unassignedConflicts','unassignedRejected'):
            if ukey not in self.db or not isinstance(self.db.get(ukey),list):
                self.db[ukey]=[]
                changed=True
        # Migrate legacy global candidate/conflict pools: matched projectId goes to project, unknown/missing stays in unassigned staging
        legacy_cands=self.db.pop('memoryCandidates',None)
        legacy_confs=self.db.pop('memoryConflicts',None)
        legacy_rej=self.db.pop('rejectedMemories',None)
        if legacy_cands is not None or legacy_confs is not None or legacy_rej is not None:
            changed=True
        for p in self.db['projects'].values():
            p.setdefault('skillDirs',[])
            p.setdefault('disabledSkills',[])
            p.setdefault('enabledPlugins',[])
            for key in ('memoryCandidates','memoryConflicts','rejectedMemories'):
                if key not in p or not isinstance(p.get(key),list):
                    p[key]=[]
                    changed=True
        def _append_unique(dst,item):
            iid=item.get('id')
            if iid and any(x.get('id')==iid for x in dst):
                return
            dst.append(item)
        for c in (legacy_cands or []):
            if not isinstance(c,dict):
                continue
            target=self.db['projects'].get(c.get('projectId'))
            _append_unique(target['memoryCandidates'] if target else self.db['unassignedCandidates'],c)
        for cf in (legacy_confs or []):
            if not isinstance(cf,dict):
                continue
            target=self.db['projects'].get(cf.get('projectId'))
            _append_unique(target['memoryConflicts'] if target else self.db['unassignedConflicts'],cf)
        for r in (legacy_rej or []):
            if isinstance(r,dict) and r.get('projectId') in self.db['projects']:
                key=r.get('key','')
                dst=self.db['projects'][r['projectId']]['rejectedMemories']
                if key and key not in dst:
                    dst.append(key)
            elif isinstance(r,str) and r and r not in self.db['unassignedRejected']:
                self.db['unassignedRejected'].append(r)
        for p in self.db['projects'].values():
            if not p.get('memory_migrated'):
                if orbit_memory.migrate_project_memory(p):
                    changed=True
            else:
                p.setdefault('memories',[])
            for t in p['sessions'].values():
                if 'memories' not in t or not isinstance(t.get('memories'),list):
                    t['memories']=[]
                    changed=True
        return changed

    @property
    def p(self):
        return self.db['projects'][self.db['current']]

    @property
    def t(self):
        return self.p['sessions'][self.p['current']]

    def flush(self):
        self.save('library.json',self.db)

    def bind(self):
        s,p,t=self.s,self.p,self.t
        orbit_tools.WORK=Path(p['folder'])
        s['history'][:]=deepcopy(t['history'])
        memories={'global':deepcopy(self.db.get('memories',[])),
                  'project':deepcopy(p.get('memories',[])),
                  'session':deepcopy(t.get('memories',[]))}
        scanned=orbit_skills.scan_skills(self.db.get('skillDirs',[]),p.get('skillDirs',[]),p.get('disabledSkills',[]))
        plug_scan=orbit_plugins.scan_plugins(orbit_tools.BASE/'plugins',p.get('enabledPlugins',[]))
        s.update(workspace=p['folder'],memory=orbit_memory.join_project_memory(p.get('memories',[])),
                 memories=memories,memoryTrace={},memoryExtract=bool(self.db.get('memoryExtract',False)),
                 memoryCandidates=deepcopy(p.get('memoryCandidates',[])),
                 memoryConflicts=deepcopy(p.get('memoryConflicts',[])),
                 unassignedCounts={'candidates':len(self.db.get('unassignedCandidates',[])),'conflicts':len(self.db.get('unassignedConflicts',[]))},
                 embedding=deepcopy(self.db.get('embedding',{})),
                 skillDirs={'global':list(self.db.get('skillDirs',[])),'project':list(p.get('skillDirs',[]))},
                 skills=scanned['skills'],skillsInvalid=scanned['invalid'],
                 disabledSkills=list(p.get('disabledSkills',[])),
                 manualSkills=list(t.get('manualSkills',[])),skillTrace=[],
                 plugins=plug_scan['plugins'],pluginsInvalid=plug_scan['invalid'],
                 enabledPlugins=list(p.get('enabledPlugins',[])),
                 system=p['system'],prefs=deepcopy(p['prefs']),
                 projectId=p['id'],sessionId=t['id'],sessionTitle=t['name'],useRules=p['agents'],
                 rules=instructions(p['folder']) if p['agents'] else '',events=[],compressed=t['through'],
                 summary=t['summary'],exclude=list(t['exclude']),presets=deepcopy(p['presets']),
                 routes=dict(p['routes']),contextView=[],usage={},lastRoute='',partial='',partialReasoning='',prompt='',taskProgress=None,chatProgress=None)
        self.index()

    def _session_task_meta(self,t,proj=None):
        proj=proj or self.p
        active_id=self.s.get('sessionId')
        task=self.s.get('task') if (t['id']==active_id and isinstance(self.s.get('task'),dict)) else self.read('task-'+t['id']+'.json',None)
        if not isinstance(task,dict) or task.get('status') not in ('执行中','已暂停','已取消','已完成'):
            return None
        if task.get('sessionId') and task.get('sessionId')!=t['id']:
            return None
        if task.get('root') and task.get('root')!=proj.get('folder'):
            return None
        return dict(taskStatus=task.get('status',''),taskRounds=int(task.get('rounds') or 0))

    def _session_summary(self,proj,t):
        item=dict(id=t['id'],name=t['name'],archived=t['archived'],
                  turns=len(t['history'])//2,updated=t['updated'])
        meta=self._session_task_meta(t,proj)
        if meta:
            item.update(meta)
        return item

    def _default_project_id(self):
        for pid,proj in self.db['projects'].items():
            if proj.get('name')=='默认项目':
                return pid
        return next(iter(self.db['projects']),None)

    def index(self):
        default_pid=self._default_project_id()
        proj_list=[]
        for p in self.db['projects'].values():
            p_sessions=[self._session_summary(p,t) for t in sorted(p['sessions'].values(),key=lambda x:-x['updated'])]
            proj_list.append(dict(id=p['id'],name=p['name'],folder=p['folder'],
                                  isDefault=(p['id']==default_pid),sessions=p_sessions))
        self.s['projects']=proj_list
        self.s['sessions']=[self._session_summary(self.p,t) for t in sorted(self.p['sessions'].values(),key=lambda x:-x['updated'])]

    def search(self,query):
        q=query.strip().casefold()
        return [t['id'] for p in self.db['projects'].values() for t in p['sessions'].values()
                if q in t['name'].casefold() or any(q in m['content'].casefold() for m in t['history'])]

    def search_memories(self,query='',scope=None):
        q=query.strip().casefold()
        buckets={'global':self.db.get('memories',[]),'project':self.p.get('memories',[]),'session':self.t.get('memories',[])}
        scopes=[orbit_memory.normalize_scope(scope)] if scope else list(orbit_memory.SCOPES)
        results=[]
        for sc in scopes:
            for item in buckets[sc]:
                if not q or q in item.get('content','').casefold() or q in item.get('source','').casefold():
                    results.append(deepcopy(item))
        return results

    def _extract_into_project(self,p,t,messages):
        all_existing=self.db['memories']+p['memories']+t['memories']+p['memoryCandidates']
        cands=orbit_memory.extract_candidates(
            messages,
            enabled=bool(self.db.get('memoryExtract',False)),
            existing_items=all_existing,
            rejected=p['rejectedMemories'],
        )
        for c in cands:
            c['projectId']=p['id']
            c['sessionId']=t['id']
        p['memoryCandidates'].extend(cands)
        return cands

    def sync(self,name,value):
        if name=='history.json':
            p,t=self.p,self.t
            grew=len(value)>len(t['history'])
            if not t['history'] and value and t['name']=='新对话':
                t['name']=value[0]['content'].strip()[:32] or '新对话'
            t.update(history=deepcopy(value),updated=time.time())
            self.s['sessionTitle']=t['name']
            if grew and self.db.get('memoryExtract') and len(value)>=2 and value[-1].get('role')=='assistant':
                self._extract_into_project(p,t,value[-2:])
                self.s['memoryCandidates']=deepcopy(p['memoryCandidates'])
            self.index()
        elif name=='prefs.json':
            self.p['prefs']=deepcopy(value)
        elif name=='memory.json':
            text=(value or '').strip()
            self.p['memories']=[orbit_memory.make_item('project',text,source='手动保存')] if text else []
            self.p['memory']=text
            self.p['memory_migrated']=True
            self.s['memory']=text
            if isinstance(self.s.get('memories'),dict):
                self.s['memories']['project']=deepcopy(self.p['memories'])
        elif name=='summary':
            self.t.update(summary=value[0],through=value[1])
        else:
            return self.save(name,value)
        self.flush()

    def change(self,d):
        old=deepcopy(self.db)
        try:
            self.edit(d)
            self.flush()
        except Exception:
            self.db=old
            raise
        self.bind()

    def edit(self,d):
        op=d['op']
        projects=self.db['projects']
        p,t=self.p,self.t
        sessions=p['sessions']
        def use(row):
            sessions[row['id']]=row
            p['current']=row['id']
        def next_open():
            for row in sessions.values():
                if not row['archived']:
                    use(row)
                    return
            use(thread())
        if op=='createProject':
            new=project(d['name'],d['folder'])
            projects[new['id']]=new
            self.db['current']=new['id']
        elif op=='project':
            self.db['current']=projects[d['id']]['id']
        elif op=='settings':
            spec=project(d['name'],d['folder'])
            if len(d['system'])>12000:
                raise ValueError('系统提示词限 12000 字符')
            if spec['folder']!=p['folder']:
                p.pop('policy',None)
            p.update(name=spec['name'],folder=spec['folder'],system=d['system'],agents=d['agents'] is True)
        elif op=='new':
            if d.get('projectId') and d['projectId'] in projects:
                self.db['current']=projects[d['projectId']]['id']
                p=self.p
                sessions=p['sessions']
            use(thread())
        elif op=='import':
            item=d['item']
            if isinstance(item,list):
                item={'history':item}
            use(thread(item.get('name','导入的对话'),validate_messages(item['history'])))
        elif op=='open':
            if d.get('projectId') and d['projectId'] in projects:
                self.db['current']=projects[d['projectId']]['id']
                p=self.p
                sessions=p['sessions']
            row=sessions[d['id']]
            row['archived']=False
            use(row)
        elif op=='rename':
            sessions[d['id']]['name']=title(d['name'])
        elif op in ('archive','delete'):
            if d.get('projectId') and d['projectId'] in projects:
                self.db['current']=projects[d['projectId']]['id']
                p=self.p
                t=self.t
                sessions=p['sessions']
            row=sessions[d['id']]
            if op=='delete':
                del sessions[row['id']]
            else:
                row['archived']=True
            if row is t:
                next_open()
        elif op in ('branch','rollback','exclude','clear'):
            n=0 if op=='clear' else d['turn']
            if type(n)!=int or not 0<=n<=len(t['history'])//2:
                raise ValueError('对话轮次无效')
            if op=='branch':
                use(thread(t['name'][:90]+' · 分支',deepcopy(t['history'][:2*n])))
                self.t['exclude']=[i for i in t['exclude'] if i<n]
            else:
                if op=='exclude':
                    if n>=len(t['history'])//2:
                        raise ValueError('轮次无效')
                    t['exclude']=sorted(set(t['exclude'])^{n})
                else:
                    if op=='rollback' and t['history'][2*n:]:
                        copy=deepcopy(t)
                        copy.update(id=uid(),name=t['name'][:85]+' · 回滚前',archived=True)
                        sessions[copy['id']]=copy
                    t['history']=t['history'][:2*n]
                    t['exclude']=[i for i in t['exclude'] if i<n]
                t.update(summary='',through=0,updated=time.time())
        elif op=='resetSummary':
            t.update(summary='',through=0)
        elif op=='preset':
            name=title(d['name'])
            p['presets'][name]=d['value']
        elif op=='deletePreset':
            del p['presets'][d['name']]
            p['routes']={k:v for k,v in p['routes'].items() if v!=d['name']}
        elif op=='routes':
            routes=d['routes']
            if any(k not in ('chat','agent','summary','review','fallback') or v not in p['presets'] for k,v in routes.items()):
                raise ValueError('无效的路由预设')
            p['routes']=routes
        elif op in ('addMemory','editMemory','deleteMemory'):
            scope=orbit_memory.normalize_scope(d.get('scope'))
            buckets={'global':self.db['memories'],'project':p['memories'],'session':t['memories']}
            bucket=buckets[scope]
            if op=='addMemory':
                item=orbit_memory.make_item(scope,d.get('content',''),d.get('source','手动添加'))
                res=orbit_memory.add_or_merge_memory(buckets,item,p['memoryConflicts'])
                if res.get('status')=='conflict':
                    res['conflict']['projectId']=p['id']
                    res['conflict']['sessionId']=t['id']
            elif op=='editMemory':
                mid=d.get('id')
                item=next((x for x in bucket if x.get('id')==mid),None)
                if not item:
                    raise ValueError('未找到目标记忆')
                item['content']=orbit_memory.clean_content(d.get('content',''))
                item['updated']=time.time()
                if 'source' in d and isinstance(d['source'],str) and d['source'].strip():
                    item['source']=d['source'].strip()[:80]
            else:
                mid=d.get('id')
                idx=next((i for i,x in enumerate(bucket) if x.get('id')==mid),None)
                if idx is None:
                    raise ValueError('未找到目标记忆')
                bucket.pop(idx)
                for proj in self.db['projects'].values():
                    proj['memoryConflicts']=[c for c in proj.get('memoryConflicts',[]) if c['old']['id']!=mid and c['new']['id']!=mid]
            p['memory']=orbit_memory.join_project_memory(p['memories'])
            p['memory_migrated']=True
        elif op=='toggleMemoryExtract':
            self.db['memoryExtract']=bool(d.get('enabled'))
        elif op=='extractMemories':
            self._extract_into_project(p,t,t['history'])
        elif op=='resolveCandidate':
            cid=d.get('id')
            idx=next((i for i,c in enumerate(p['memoryCandidates']) if c.get('id')==cid),None)
            if idx is None:
                raise ValueError('未找到候选记忆')
            cand=p['memoryCandidates'].pop(idx)
            action=d.get('action')
            if action=='accept':
                scope=orbit_memory.normalize_scope(d.get('scope') or cand.get('scope','project'))
                content=d.get('content') if d.get('content') is not None else cand['content']
                item=orbit_memory.make_item(scope,content,source=cand.get('source','对话提取'))
                buckets={'global':self.db['memories'],'project':p['memories'],'session':t['memories']}
                res=orbit_memory.add_or_merge_memory(buckets,item,p['memoryConflicts'])
                if res.get('status')=='conflict':
                    res['conflict']['projectId']=p['id']
                    res['conflict']['sessionId']=t['id']
                p['memory']=orbit_memory.join_project_memory(p['memories'])
                p['memory_migrated']=True
                if cand.get('quote') and orbit_memory.normalize_key(cand['quote'])!=orbit_memory.normalize_key(content):
                    p['rejectedMemories'].append(orbit_memory.normalize_key(cand['quote']))
            elif action=='reject':
                p['rejectedMemories'].append(orbit_memory.normalize_key(cand['content']))
            else:
                raise ValueError('无效候选操作')
        elif op=='resolveConflict':
            cid=d.get('id')
            idx=next((i for i,c in enumerate(p['memoryConflicts']) if c.get('id')==cid),None)
            if idx is None:
                raise ValueError('未找到冲突记录')
            conf=p['memoryConflicts'].pop(idx)
            res=d.get('resolution')
            buckets={'global':self.db['memories'],'project':p['memories'],'session':t['memories']}
            if res=='replace':
                old_b=buckets[conf['old']['scope']]
                for i,x in enumerate(old_b):
                    if x.get('id')==conf['old']['id']:
                        old_b[i]=conf['new']
                        break
            elif res=='keep':
                pass
            elif res=='scope':
                target_scope=orbit_memory.normalize_scope(d.get('scope','session'))
                item=dict(conf['new'],scope=target_scope)
                buckets[target_scope].append(item)
            else:
                raise ValueError('无效冲突处理方式')
            p['memory']=orbit_memory.join_project_memory(p['memories'])
            p['memory_migrated']=True
        elif op=='setEmbedding':
            cur=dict(self.db.get('embedding',{}))
            cur.update(
                enabled=bool(d.get('enabled',cur.get('enabled',False))),
                url=str(d.get('url',cur.get('url','http://127.0.0.1:1234/v1'))).strip(),
                model=str(d.get('model',cur.get('model','nomic-embed-text-v1.5'))).strip(),
                keyEnv=str(d.get('keyEnv',cur.get('keyEnv',''))).strip(),
                dimensions=int(d.get('dimensions',cur.get('dimensions',0)) or 0),
            )
            self.db['embedding']=cur
        elif op=='setSkillDirs':
            if 'global' in d and isinstance(d['global'],list):
                self.db['skillDirs']=[str(x).strip() for x in d['global'] if str(x).strip()]
            if 'project' in d and isinstance(d['project'],list):
                p['skillDirs']=[str(x).strip() for x in d['project'] if str(x).strip()]
        elif op=='scanSkills':
            pass
        elif op=='toggleSkill':
            sid=str(d.get('id',''))
            disabled=set(p.get('disabledSkills',[]))
            if d.get('enabled',True):
                disabled.discard(sid)
            else:
                disabled.add(sid)
            p['disabledSkills']=sorted(disabled)
        elif op=='setManualSkills':
            t['manualSkills']=[str(x) for x in d.get('ids',[]) if str(x)]
        elif op=='scanPlugins':
            pass
        elif op=='togglePlugin':
            pname=str(d.get('name',''))
            enabled=set(p.get('enabledPlugins',[]))
            if d.get('enabled',False):
                enabled.add(pname)
            else:
                enabled.discard(pname)
            p['enabledPlugins']=sorted(enabled)
        elif op in ('claimUnassignedCandidate','discardUnassignedCandidate'):
            cid=d.get('id')
            pool=self.db['unassignedCandidates']
            idx=next((i for i,c in enumerate(pool) if c.get('id')==cid),None)
            if idx is None:
                raise ValueError('未找到待归属候选记忆')
            cand=pool.pop(idx)
            if op=='claimUnassignedCandidate':
                cand['projectId']=p['id']
                cand['sessionId']=t['id']
                p['memoryCandidates'].append(cand)
        elif op in ('claimUnassignedConflict','discardUnassignedConflict'):
            cid=d.get('id')
            pool=self.db['unassignedConflicts']
            idx=next((i for i,c in enumerate(pool) if c.get('id')==cid),None)
            if idx is None:
                raise ValueError('未找到待归属冲突记录')
            conf=pool.pop(idx)
            if op=='claimUnassignedConflict':
                conf['projectId']=p['id']
                conf['sessionId']=t['id']
                p['memoryConflicts'].append(conf)
        else:
            raise ValueError('无效项目操作')
