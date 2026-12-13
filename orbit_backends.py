"""Trusted local registry for compatible endpoints and optional supervised servers."""
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError

import providers

class Registry:
    def __init__(self,base):
        self.base=base
        self.entries={}
        self.child=None
        self.name=None

    def scan(self):
        file=self.base/'backends.json'
        entries={}
        for item in json.loads(file.read_text('utf-8-sig') if file.exists() else '[]'):
            name=item['name'].strip()
            if not name or name in entries or name in (*providers.KINDS,'local','__proto__','constructor'):
                raise ValueError('后端名称重复或保留 '+name)
            cfg=providers.normalize(dict(engine='OpenAI Compatible',url=item['url'],model=item['model'],
                ctx=item['ctx'],keyEnv=item.get('keyEnv','')))
            args=item.get('launch')
            if args is not None:
                url=urlsplit(cfg['url'])
                if (not isinstance(args,list) or not args or not all(type(a)==str for a in args)
                    or url.hostname!='127.0.0.1' or not url.port or not Path(args[0]).is_absolute()
                    or Path(args[0]).suffix.lower()!='.exe'):
                    raise ValueError('托管后端必须使用本机回环、固定端口及绝对 exe 路径')
            entries[name]=dict(config=dict(cfg,engine=name),launch=args)
        if self.child and self.entries.get(self.name)!=entries.get(self.name):
            raise ValueError('请先卸载已启动的托管后端，再更新其配置')
        self.entries=entries
        providers.REGISTERED={name:x['config'] for name,x in entries.items()}
        return {k:dict(**v['config'],managed=bool(v['launch'])) for k,v in entries.items()}

    def stop(self):
        p=self.child
        self.child=self.name=None
        if p and p.poll() is None:
            subprocess.run([str(Path(os.environ['SystemRoot'])/'System32/taskkill.exe'),'/T','/F','/PID',str(p.pid)],
                capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW,timeout=8)
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)

    def ensure(self,cfg,client,check):
        name=cfg['engine']
        entry=self.entries.get(name)
        if not entry or not entry['launch']:
            return
        def ready():
            try:
                with client.request('/v1/models',timeout=2) as r:
                    ids=[x['id'] for x in json.load(r)['data']]
                if cfg['model'] not in ids:
                    raise ValueError('服务已运行但没有目标模型 '+cfg['model'])
                return True
            except HTTPError as exc:
                if exc.code!=503:
                    raise
            except OSError:
                pass
            return False
        if ready():
            return
        if self.child and self.child.poll() is None:
            self.stop()
        with (self.base/'data'/'backend.log').open('wb') as f:
            self.child=subprocess.Popen(entry['launch'],cwd=self.base,stdout=f,stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
        self.name=name
        end=time.monotonic()+180
        try:
            while time.monotonic()<end:
                check()
                if self.child.poll() is not None:
                    raise RuntimeError('后端意外退出，请检查 data/backend.log')
                if ready():
                    return
                time.sleep(.4)
            raise TimeoutError('后端启动超时')
        except Exception:
            self.stop()
            raise

