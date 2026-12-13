"""Session-scoped shell pool and durable project policy, logs and edit history."""
import codecs
import json
import re
import secrets
import threading
import time
from orbit_files import Files,NAMES,digest
from orbit_tasks import Tasks
from win_shell import Process

DEFAULT=dict(files='confirm',shell='offline',git=False,prompt='',replacePrompt=False,domains='',snapshot='')

class Runtime:
    def __init__(self,agent,library,read,save):
        self.a,self.s,self.library,self.save,self.read=agent,agent.s,library,save,read
        self.tasks=Tasks(agent,read,save)
        agent.tools.runtime=self
        self.shells={}
        self.bind()

    def bind(self,keep=False):
        keep=keep and getattr(self,'project',None)==self.library.p['id']
        if not keep:
            self.close()
            self.s.update(first=None,speed=None,error='')
        self.project=self.library.p['id']
        self.tasks.bind()
        p=self.library.p
        self.key='edits-'+p['id']+'.json'
        self.logkey='events-'+self.s['sessionId']+'.json'
        policy={**DEFAULT,**p.get('policy',{})}
        self.sessionKey='shells-'+p['id']+'.json'
        prior=self.read(self.sessionKey,{})
        self.s['shellHistory']=prior.get('history',{}) if prior.get('root')==self.s['workspace'] else {}
        db=self.read(self.key,{})
        root=self.s['workspace']
        journal=db.setdefault(root,[])
        self.s.update(policy=policy,events=self.read(self.logkey,[]),terminals=self.s['terminals'] if keep else {},undoCount=len(journal))
        def persist():
            self.save(self.key,db)
            self.s['undoCount']=len(journal)
        self.files=Files(root,policy,journal,persist)

    def configure(self,d):
        if (d['files'] not in ('off','read','confirm') or d['shell'] not in ('off','offline','host')
                or type(d['git'])!=bool or len(d['prompt'])>3000):
            raise ValueError('权限设置无效')
        if d.get('replacePrompt') and not d['prompt'].strip():
            raise ValueError('自定义审核系统提示词不可为空')
        if len(d.get('domains',''))>3000 or len(d.get('snapshot',''))>8000:
            raise ValueError('域名或快照列表过长')
        self.library.p['policy']={k:d.get(k,v) for k,v in DEFAULT.items()}
        self.library.flush()
        self.bind()

    def start_dir(self,key,fresh):
        from pathlib import Path
        root=self.files.root
        if self.s['policy']['shell']=='offline':
            return 'work:/'
        history=self.s.get('shellHistory',{}).get(key,[])
        if not fresh and history:
            p=Path(history[-1].get('cwd',''))
            if p.is_absolute() and p.is_relative_to(root) and p.is_dir() and p.resolve().is_relative_to(root):
                return str(p.resolve())
        return str(root)

    def snapshot(self):
        p=self.s['policy']
        if p['files']=='off':
            return {}
        files={}
        for name in p['snapshot'].splitlines():
            if name.strip():
                raw=self.files.raw(name.strip())
                if raw is None:
                    raise ValueError('快照文件不存在 '+name)
                files[name.strip()]=raw
                if len(files)>100 or sum(map(len,files.values()))>16*1024**2:
                    raise ValueError('快照最多 100 个文件、16 MiB')
        return files

    def audit(self):
        with self.a.lock:
            self.save(self.logkey,self.s['events'])

    def inspect(self,d):
        f=self.files
        if f.policy['files']=='off':
            raise PermissionError('文件访问已关闭')
        op=d['op']
        if op=='branch':
            return dict(text=f.git(op))
        if op=='history':
            return dict(rows=f.history(d['path']))
        if op=='lines':
            return dict(text=f.run('read_file',d,None,None))
        if op=='open':
            raw=f.raw(d['path'])
            return dict(text=(raw or b'').decode('utf-8-sig'),version=digest(raw))
        if op=='search':
            return dict(rows=f.search(d.get('name',''),d.get('query','')))
        if op in ('git_diff','git_status'):
            return dict(text=f.run(op,{},None,None))
        raise ValueError('未知请求')

    def edit(self,name,args,event):
        def approve(diff):
            event.update(diff=diff,note='仅本次变更，确认后生效。')
            result=self.a.tools.confirm(event)
            self.a.check()
            return result
        task=self.tasks.t
        if name=='rollback' and not task:
            raise ValueError('没有本会话任务')
        group=task['id'] if self.tasks.live or name=='rollback' else 'manual'
        return self.files.run(name,args,approve,group)

    def close(self,key=None):
        for name in list(self.shells):
            if key is None or name==key:
                row=self.s['terminals'][name]
                if row['busy']:
                    for event in reversed(self.s['events']):
                        if event.get('terminal')==name and event.get('background') and event['status']=='执行中':
                            event.update(status='已关闭',output=row['output'])
                            self.audit()
                            break
                self.shells.pop(name).close()
                self.s['terminals'].pop(name,None)

    def execute(self,command,event):
        key=event['terminal']
        if not re.fullmatch(r'[\w-]{1,24}',key):
            raise ValueError('终端名称无效')
        isolated=self.s['policy']['shell']=='offline'
        with self.a.lock:
            if key in self.shells and self.s['terminals'][key]['busy']:
                raise ValueError('该终端正在运行')
            if key in self.shells and (event['fresh'] or self.shells[key].poll()!=None):
                self.close(key)
            if key not in self.shells:
                if len(self.shells)>=8:
                    raise ValueError('最多打开 8 个终端')
                p=self.shells[key]=Process(self.start_dir(key,event['fresh']),isolated,self.snapshot() if isolated else None)
                self.s['terminals'][key]=dict(pid=p.pid,output='',busy=False)
            p=self.shells[key]
            row=self.s['terminals'][key]
            row.update(busy=True,command=command,started=time.time(),status='运行中',output='')
        session=self.sessionKey
        origin=self.logkey
        event['runId']=secrets.token_hex(10)
        marker=secrets.token_hex(18)
        done=threading.Event()
        def collect():
            output=''
            decoder=codecs.getincrementaldecoder('utf8')('replace')
            try:
                p.input.write((json.dumps(dict(marker=marker,command=command),ensure_ascii=False)+'\n').encode())
                while data:=p.output.read(4096):
                    output=(output+decoder.decode(data))[-32768:]
                    m=re.search(marker+r':(-?\d+)\|([^\r\n]*)\r?\n',output)
                    if m:
                        row.update(output=output[:m.start()],cwd=m[2],status='退出码 '+m[1])
                        return
                    row['output']=output
                raise RuntimeError('进程已退出')
            except Exception as exc:
                row.update(status='已中止 '+str(exc))
            finally:
                done.set()
        threading.Thread(target=collect,daemon=True).start()
        background=event['background']
        def wait():
            try:
                deadline=time.monotonic()+(7200 if background else 120)
                while not done.wait(.1):
                    if not background:
                        self.a.check()
                    if time.monotonic()>deadline:
                        raise TimeoutError('终端超时')
                if not row['status'].startswith('退出码'):
                    raise RuntimeError(row['status'])
                return row['status']+'\n'+row['output']
            except Exception as exc:
                row['status']='已中止 '+str(exc)
                p.close()
                if not background:
                    raise
            finally:
                with self.a.lock:
                    row['busy']=False
                    if session==self.sessionKey and not event['fresh']:
                        hist=self.s['shellHistory']
                        hist[key]=[*hist.get(key,[])[-19:],dict(command=command,cwd=row.get('cwd',''),status=row['status'],output=row['output'][-4000:])]
                        self.save(session,dict(root=self.s['workspace'],history=hist))
                    if background and self.shells.get(key) is p:
                        event.update(status=row['status'],output=row['output'])
                        if origin==self.logkey:
                            for item in self.s['events']:
                                if item.get('runId')==event['runId']:
                                    item.update(event)
                            self.audit()
                        else:
                            rows=self.read(origin,[])
                            for item in rows:
                                if item.get('runId')==event['runId']:
                                    item.update(event)
                            self.save(origin,rows)
                    if event['fresh']:
                        p.close()
        if background:
            threading.Thread(target=wait,daemon=True).start()
            return '后台运行 · '+key
        return wait()

