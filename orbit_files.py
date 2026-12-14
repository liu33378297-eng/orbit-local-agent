"""Project-scoped UTF-8 edits with optimistic concurrency and a durable undo journal."""
import difflib
import json
import secrets
import time
import hashlib
import os
from pathlib import Path
import re
import subprocess
import shutil
import tempfile

LIMIT=4*1024*1024
NAMES=('read_file','write_file','replace_text','apply_patch','search_files','list_dir','git_status','git_diff')
_IGNORED_DIRS={'.git','node_modules','__pycache__','.venv','.pytest_cache','.mypy_cache'}

def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else 'missing'

def patch(source,body):
    lines=source.splitlines(True)
    result=[]
    i=0
    chunks=body.replace('\r\n','\n').splitlines(True)
    if chunks and chunks[0].startswith('--- ') and len(chunks)>1 and chunks[1].startswith('+++ '):
        chunks=chunks[2:]
    if not chunks:
        raise ValueError('补丁为空')
    while chunks:
        m=re.fullmatch(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*',chunks.pop(0).rstrip('\n'))
        if not m:
            raise ValueError('需要单文件 unified diff，含 @@ 行号 @@')
        a,b,c,d=[int(x or 1) for x in m.groups()]
        pos=a-int(b>0)
        if not i<=pos<=len(lines) or c-int(d>0)!=len(result)+pos-i:
            raise ValueError('补丁行号冲突')
        result.extend(lines[i:pos])
        i=pos
        while chunks and not chunks[0].startswith('@@ '):
            row=chunks.pop(0)
            if row[0] not in ' +-':
                raise ValueError('补丁格式错误')
            text=row[1:]
            if chunks and chunks[0].startswith('\\ No newline'):
                chunks.pop(0)
                text=text.rstrip('\n')
            if row[0]!='+':
                if i>=len(lines) or lines[i]!=text:
                    raise ValueError('补丁上下文不匹配')
                i+=1
                b-=1
            if row[0]!='-':
                result.append(text)
                d-=1
        if b or d:
            raise ValueError('补丁长度不匹配')
    return ''.join(result+lines[i:])

class Files:
    def __init__(self,root,policy,journal,save):
        self.root=Path(root).resolve()
        self.policy,self.journal,self.save=policy,journal,save

    def path(self,name):
        p=Path(name)
        if not p.parts or p.anchor or any(x in ('..','.') or x.lower()=='.git' or
                (os.path.isreserved(x) if hasattr(os.path,'isreserved') else Path(x).is_reserved() or ':' in x or x.endswith((' ','.'))) or '~' in x for x in p.parts):
            raise ValueError('请使用项目内的普通相对路径')
        dest=self.root
        for part in p.parts:
            dest=dest/part
            if dest.is_symlink() or dest.is_junction():
                raise ValueError('禁止链接和联接点')
        if not dest.resolve().is_relative_to(self.root) or (dest.exists() and
                (not dest.is_file() or dest.stat().st_nlink!=1)):
            raise ValueError('只支持项目内普通文件')
        return dest

    def dir_path(self,name=''):
        raw=(name or '').strip()
        if not raw or raw in ('.','./','.\\'):
            return self.root
        p=Path(raw)
        if not p.parts or p.anchor or any(x in ('..','.') or x.lower()=='.git' or
                (os.path.isreserved(x) if hasattr(os.path,'isreserved') else Path(x).is_reserved() or ':' in x or x.endswith((' ','.'))) or '~' in x for x in p.parts):
            raise ValueError('请使用项目内的普通相对目录路径')
        dest=self.root
        for part in p.parts:
            dest=dest/part
            if dest.is_symlink() or (hasattr(dest,'is_junction') and dest.is_junction()):
                raise ValueError('禁止链接和联接点')
        if not dest.resolve().is_relative_to(self.root) or not dest.exists() or not dest.is_dir():
            raise ValueError('目录不存在或不是普通目录')
        return dest

    def list_dir(self,path='',depth=2,limit=200):
        if self.policy.get('files')=='off':
            raise PermissionError('项目文件访问已关闭')
        if type(depth) is not int or not 1<=depth<=3:
            raise ValueError('list_dir.depth 必须在 1 到 3 之间')
        target=self.dir_path(path)
        items=[]
        truncated=False
        def walk(cur,cur_depth):
            nonlocal truncated
            try:
                children=sorted(cur.iterdir(),key=lambda p:(not p.is_dir(),p.name.casefold()))
            except OSError:
                return
            for child in children:
                if child.name.lower() in _IGNORED_DIRS:
                    continue
                if child.is_symlink() or (hasattr(child,'is_junction') and child.is_junction()):
                    continue
                try:
                    if not child.resolve().is_relative_to(self.root):
                        continue
                    rel=child.relative_to(self.root).as_posix()
                    is_dir=child.is_dir()
                    if not is_dir and not child.is_file():
                        continue
                except OSError:
                    continue
                if len(items)>=limit:
                    truncated=True
                    return
                if is_dir:
                    items.append(rel+'/')
                    if cur_depth<depth:
                        walk(child,cur_depth+1)
                        if truncated:
                            return
                else:
                    try:
                        size=child.stat().st_size
                    except OSError:
                        size=0
                    items.append(f'{rel} ({size} B)')
        walk(target,1)
        if not items:
            return '(空目录)'
        if truncated:
            items.append(f'… 仅展示前 {limit} 项，请指定子目录 path 缩小范围')
        return '\n'.join(items)

    def raw(self,name):
        p=self.path(name)
        if not p.exists():
            return None
        if p.stat().st_size>LIMIT:
            raise ValueError('编辑和搜索仅支持 4 MiB 内的文件')
        data=p.read_bytes()
        if b'\0' in data:
            raise ValueError('不支持二进制文件')
        data.decode('utf-8-sig')
        return data

    def fingerprint(self,name):
        if self.policy.get('files')=='off':
            raise PermissionError('项目文件访问已关闭')
        dest=self.path(name)
        raw=self.raw(name)
        if raw is None:
            return None
        return dict(path=dest.relative_to(self.root).as_posix(),version=digest(raw))

    def search(self,name='',query=''):
        hits=[]
        scanned=0
        for folder,dirs,files in os.walk(self.root):
            dirs[:]=sorted(x for x in dirs if x.lower() not in ('.git','node_modules','__pycache__','.venv')
                           and not (Path(folder)/x).is_junction() and not (Path(folder)/x).is_symlink())
            for f in sorted(files):
                rel=(Path(folder)/f).relative_to(self.root).as_posix()
                if name.casefold() not in rel.casefold():
                    continue
                scanned+=1
                if scanned>5000 or len(hits)>=200:
                    return hits+['… 请缩小搜索范围']
                try:
                    self.path(rel)
                    if not query:
                        hits.append(rel)
                        continue
                    for i,line in enumerate(self.raw(rel).decode('utf-8-sig').splitlines(),1):
                        if query.casefold() in line.casefold():
                            hits.append(f'{rel}:{i}: {line[:180]}')
                            if len(hits)>=200:
                                break
                except (ValueError,OSError):
                    continue
        return hits

    def history(self,name):
        key=self.path(name)
        return [dict(id=x.get('id',str(i)),task=x['task'],time=x.get('time'),created=x['before'] is None)
                for i,x in reversed(list(enumerate(self.journal))) if self.path(x['path'])==key]

    def verify(self,task):
        seen=set()
        proof=[]
        for x in reversed(self.journal):
            if x['task']!=task:
                continue
            key=self.path(x['path'])
            if key in seen:
                continue
            seen.add(key)
            raw=self.raw(x['path'])
            if raw is None:
                proof.append(x['path']+' (已删除)')
                continue
            modified=digest(raw)!=x['after']
            try:
                if key.suffix.lower()=='.py':
                    compile(raw,str(key),'exec',dont_inherit=True)
                if key.suffix.lower()=='.json':
                    json.loads(raw)
            except (ValueError,SyntaxError) as exc:
                raise ValueError('语法检查失败 '+x['path']+' '+str(exc)) from exc
            proof.append(x['path']+' (写入后外部已变更)' if modified else x['path'])
        return proof

    def git(self,op,args=None,approve=None):
        if not (self.root/'.git').exists():
            raise ValueError('请在 Git 仓库根目录使用')
        def run(*args):
            p=subprocess.run([shutil.which('git.exe') or 'git','--no-optional-locks','-c','core.fsmonitor=false','-c','core.hooksPath=NUL',
                *args],cwd=self.root,creationflags=subprocess.CREATE_NO_WINDOW,timeout=12,
                stdin=subprocess.DEVNULL,capture_output=True)
            if p.returncode:
                raise ValueError(p.stderr.decode('utf8','replace')[:500])
            return p.stdout.decode('utf8','replace')[:32000]
        if op in ('stage','unstage','commit','branch','new_branch','switch_branch'):
            if self.policy['files']!='confirm' or not self.policy['git']:
                raise PermissionError('请开启写入确认并信任此仓库')
            if op=='branch':
                return run('branch','--list')
            if op in ('new_branch','switch_branch'):
                name=args['branch'].strip()
                if not re.fullmatch(r'[\w][\w./-]{0,120}',name):
                    raise ValueError('请输入有效本地分支名')
                run('check-ref-format','--branch',name)
                if run('status','--porcelain'):
                    raise ValueError('请先处理未提交的更改')
                head=run('rev-parse','HEAD')
                if not approve(('新建并切换至 ' if op=='new_branch' else '切换至本地分支 ')+name):
                    return None
                if run('status','--porcelain') or head!=run('rev-parse','HEAD'):
                    raise ValueError('工作区已变化')
                run('switch','--no-guess',*(['-c'] if op=='new_branch' else []),name)
                return run('branch','--list')
            if op=='commit':
                msg=args['message'].strip()
                if not msg or len(msg)>3000:
                    raise ValueError('提交说明须为 1–3000 字')
                tree=run('write-tree').strip()
                diff=run('diff','--cached','--no-ext-diff','--no-textconv')
                if not diff.strip() or len(diff)>=32000:
                    raise ValueError('暂存区为空或差异过长，请分批提交')
                if not approve('本地提交 '+msg+'\n'+diff):
                    return None
                if tree!=run('write-tree').strip():
                    raise ValueError('暂存区已变化，请重新确认')
                return run('commit','-m',msg)
            path=args['path']
            self.path(path)
            spec=':(literal)'+Path(path).as_posix()
            old=digest(self.raw(path))
            tree=run('write-tree')
            if not approve(('暂存 ' if op=='stage' else '取消暂存 ')+path+'\n'+run('status','--short','--',spec)):
                return None
            if old!=digest(self.raw(path)) or tree!=run('write-tree'):
                raise ValueError('文件或暂存区已变化')
            if op=='stage':
                run('add','--',spec)
            else:
                run('reset','--quiet','--',spec)
            return '已更新暂存区 '+path
        if op=='git_status':
            return run('status','--short','--branch')
        return '\n'.join(title+'\n'+run('diff','--no-ext-diff','--no-textconv',*flags)
                         for title,flags in [('未暂存',[]),('已暂存',['--cached'])])

    def write(self,name,data,expected):
        path=self.path(name)
        path.parent.mkdir(parents=True,exist_ok=True)
        if digest(self.raw(name))!=expected:
            raise ValueError('文件已变化，请重新读取后再操作')
        if data is None:
            path.unlink()
            return
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
            tmp.write(data)
        try:
            if digest(self.raw(name))!=expected:
                raise ValueError('写入冲突')
            os.replace(tmp.name,path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def run(self,op,args,approve,task,read_limit=12000):
        if self.policy['files']=='off':
            raise PermissionError('项目文件访问已关闭')
        if op=='search_files':
            return '\n'.join(self.search(args.get('name',''),args.get('query','')))
        if op=='list_dir':
            return self.list_dir(args.get('path',''),args.get('depth',2))
        if op.startswith('git_'):
            if not self.policy['git']:
                raise PermissionError('请先在权限中信任此仓库并启用 Git')
            return self.git(op)
        if op=='read_file':
            from orbit_tools import local_file
            self.path(args['path'])
            return local_file(args['path'],start=args.get('start',1),lines=args.get('lines',160),char_limit=read_limit)
        if self.policy['files'] not in ('confirm','review'):
            raise PermissionError('项目文件为只读')
        if op in ('stage','unstage','commit','new_branch','switch_branch'):
            return self.git(op,args,approve)
        if op=='restore':
            key=self.path(args['path'])
            items=[]
            for i,x in reversed(list(enumerate(self.journal))):
                if self.path(x['path'])!=key:
                    continue
                items.append(x)
                if x.get('id',str(i))==args['id']:
                    return self.undo(None,approve,items[::-1])
            raise ValueError('版本已变化，请刷新历史')
        if op in ('undo','rollback'):
            return self.undo(task if op=='rollback' else None,approve)
        name=args['path']
        old=self.raw(name)
        if args.get('version',digest(old))!=digest(old):
            raise ValueError('版本冲突，请重新打开')
        text=(old or b'').decode('utf-8-sig').replace('\r\n','\n')
        if op=='apply_patch':
            new=patch(text,args['patch'])
        elif op=='replace_text':
            if not args['old'] or text.count(args['old'])!=1:
                raise ValueError('替换目标须唯一，请增加上下文')
            new=text.replace(args['old'],args['new'])
        elif op=='write_file':
            new=args['content'].replace('\r\n','\n')
        else:
            raise ValueError('未知编辑方式')
        data=new.replace('\n','\r\n' if old and b'\r\n' in old else '\n').encode(
            'utf-8-sig' if old and old.startswith(b'\xef\xbb\xbf') else 'utf8')
        if len(data)>LIMIT or b'\0' in data:
            raise ValueError('仅支持 4 MiB 内的 UTF-8 文本')
        if old==data:
            return '内容未变化'
        diff=''.join(x if x.endswith('\n') else x+'\n\\ No newline at end of file\n'
                     for x in difflib.unified_diff(text.splitlines(True),new.splitlines(True),
                        name if old is not None else '/dev/null',name))
        if not approve(diff or '新建空文件或调整换行符 '+name):
            return None
        entry=dict(id=secrets.token_hex(10),time=time.time(),path=name,task=task,before=None if old is None else old.decode('utf8'),after=digest(data))
        self.journal.append(entry)
        self.save()
        try:
            self.write(name,data,digest(old))
        except Exception:
            self.journal.pop()
            self.save()
            raise
        return f'已写入 {name} · {len(data)} 字节'

    def undo(self,task,approve,items=None):
        if items is None:
            items=[x for x in self.journal if x['task']==task] if task else self.journal[-1:]
        if not items:
            raise ValueError('没有可撤销的编辑')
        changes={}
        for x in reversed(items):
            name=x['path']
            key=self.path(name)
            if key not in changes:
                changes[key]=[name,self.raw(name),self.raw(name)]
            row=changes[key]
            if digest(row[2])!=x['after']:
                raise ValueError('文件已被其他操作修改，停止回滚 '+name)
            row[2]=None if x['before'] is None else x['before'].encode('utf8')
        diff=[]
        for name,old,new in changes.values():
            diff.append(('删除 ' if new is None else '还原 ')+name)
            diff.extend(difflib.unified_diff((old or b'').decode().splitlines(),(new or b'').decode().splitlines(),name,name,lineterm=''))
        if not approve('\n'.join(diff)):
            return None
        done=[]
        try:
            for name,old,new in changes.values():
                self.write(name,new,digest(old))
                done.append((name,old,new))
        except Exception:
            for name,old,new in reversed(done):
                self.write(name,old,digest(new))
            raise
        for item in items:
            self.journal.pop(next(i for i,x in enumerate(self.journal) if x is item))
        self.save()
        return f'已撤销 {len(items)} 次编辑'

