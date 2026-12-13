"""Windows PowerShell host. Isolate descendants with a job and optionally AppContainer."""
import ctypes as c
from ctypes import wintypes as w
import msvcrt
import os
from pathlib import Path
import subprocess
import threading
import secrets

K=c.WinDLL('kernel32',use_last_error=True)
U=c.WinDLL('userenv',use_last_error=True)
A=c.WinDLL('advapi32',use_last_error=True)
H=w.HANDLE
D=w.DWORD
P=c.c_void_p
N=c.c_size_t
K.CreateJobObjectW.restype=H
K.InitializeProcThreadAttributeList.argtypes=[P,D,D,c.POINTER(N)]
K.UpdateProcThreadAttribute.argtypes=[P,D,N,P,N,P,P]
K.DeleteProcThreadAttributeList.argtypes=[P]
A.FreeSid.argtypes=[P]
ROOT=Path(os.environ['SystemRoot'])
POWERSHELL=ROOT/'System32/WindowsPowerShell/v1.0/powershell.exe'

class Startup(c.Structure):
    _fields_=[('size',D),('reserved',P),('desktop',P),('title',P),
              ('pad',D*7),('flags',D),('show',w.WORD),('bytes',w.WORD),('reserved2',P),
              ('stdin',H),('stdout',H),('stderr',H),('attrs',P)]

class Info(c.Structure):
    _fields_=[('process',H),('thread',H),('pid',D),('tid',D)]

class Caps(c.Structure):
    _fields_=[('sid',P),('caps',P),('count',D),('reserved',D)]

def ok(success):
    if not success:
        raise c.WinError(c.get_last_error())

def environment():
    env={name:os.environ[name] for name in ('SystemRoot','WINDIR','ComSpec','PROCESSOR_ARCHITECTURE',
        'ProgramFiles','ProgramData','NUMBER_OF_PROCESSORS','OS','TEMP','TMP','USERPROFILE','LOCALAPPDATA','APPDATA','PUBLIC') if name in os.environ}
    env['PATH']=str(ROOT/'System32')+';'+str(POWERSHELL.parent)+';'+str(ROOT)
    return c.create_unicode_buffer('\0'.join(k+'='+v for k,v in sorted(env.items()))+'\0\0')


class Process:
    def __init__(self,folder,isolated=True,snapshot=None):
        self.profile=None
        self.snapshot_root=None
        self.job=H(K.CreateJobObjectW(None,None))
        self.handle=None
        self.lock=threading.Lock()
        ok(self.job)
        limits=c.create_string_buffer(144)
        D.from_buffer(limits,16).value=0x2000
        ok(K.SetInformationJobObject(self.job,9,limits,144))
        r1,w1=os.pipe()
        r2,w2=os.pipe()
        self.input=os.fdopen(w1,'wb',buffering=0)
        self.output=os.fdopen(r2,'rb',buffering=0)
        handles=(H*2)(msvcrt.get_osfhandle(r1),msvcrt.get_osfhandle(w2))
        si=Startup()
        si.size=c.sizeof(si)
        si.flags=0x100
        si.stdin,si.stdout,si.stderr=handles[0],handles[1],handles[1]
        pi=Info()
        sid=P()
        size=N()
        count=2 if isolated else 1
        K.InitializeProcThreadAttributeList(None,count,0,c.byref(size))
        attrs=c.create_string_buffer(size.value)
        initialized=False
        try:
            ok(K.InitializeProcThreadAttributeList(attrs,count,0,c.byref(size)))
            initialized=True
            si.attrs=c.addressof(attrs)
            for h in handles:
                os.set_handle_inheritable(h,True)
            ok(K.UpdateProcThreadAttribute(attrs,0,0x20002,handles,c.sizeof(handles),None,None))
            if isolated:
                name='Orbit.Shell.'+secrets.token_hex(12)
                hr=U.CreateAppContainerProfile(name,name,name,None,0,c.byref(sid))
                if not hr:
                    self.profile=name
                if hr:
                    raise OSError('无法创建 AppContainer SID '+str(hr))
                # Populate only the new, private profile before the child can run.
                folder=Path(os.environ['LOCALAPPDATA'])/'Packages'/name/'AC'/'project'
                self.snapshot_root=folder
                folder.mkdir(parents=True,exist_ok=False)
                for relative,raw in (snapshot or {}).items():
                    dest=(folder/relative).resolve()
                    if not dest.is_relative_to(folder.resolve()):
                        raise ValueError('快照路径越界')
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    dest.write_bytes(raw)
                caps=Caps(sid,None,0,0)
                ok(K.UpdateProcThreadAttribute(attrs,0,0x20009,c.byref(caps),c.sizeof(caps),None,None))
            args=[str(POWERSHELL),'-NoLogo','-NoProfile','-NonInteractive','-Command',BOOT.replace('#SETCWD',"$env:ORBIT_PROJECT=$env:LOCALAPPDATA+'\\project'; $null=New-PSDrive -Name work -PSProvider FileSystem -Root $env:ORBIT_PROJECT; Set-Location work:" if isolated else '')]
            cmd=c.create_unicode_buffer(subprocess.list2cmdline(args))
            ok(K.CreateProcessW(str(POWERSHELL),cmd,None,None,True,0x08080404,
                                environment() if isolated else None,str(folder),c.byref(si),c.byref(pi)))
            self.handle=H(pi.process)
            self.pid=pi.pid
            ok(K.AssignProcessToJobObject(self.job,self.handle))
            if isolated:
                token=H()
                ok(A.OpenProcessToken(self.handle,8,c.byref(token)))
                try:
                    flag=D()
                    length=D()
                    ok(A.GetTokenInformation(token,29,c.byref(flag),4,c.byref(length)))
                    if not flag.value:
                        raise RuntimeError('AppContainer 未生效')
                finally:
                    K.CloseHandle(token)
            if K.ResumeThread(H(pi.thread))==-1:
                raise c.WinError(c.get_last_error())
        except Exception:
            if self.handle:
                K.TerminateProcess(self.handle,1)
            self.close()
            raise
        finally:
            if pi.thread:
                K.CloseHandle(H(pi.thread))
            if sid:
                A.FreeSid(sid)
            if initialized:
                K.DeleteProcThreadAttributeList(attrs)
            os.close(r1)
            os.close(w2)

    def poll(self):
        with self.lock:
            if not self.handle:
                return -1
            code=D()
            ok(K.GetExitCodeProcess(self.handle,c.byref(code)))
            return None if code.value==259 else code.value

    def close(self):
        with self.lock:
            if self.job:
                K.CloseHandle(self.job)
                self.job=None
            if self.handle:
                K.WaitForSingleObject(self.handle,1500)
                K.CloseHandle(self.handle)
                self.handle=None
            self.input.close()
            self.output.close()
            if self.profile:
                U.DeleteAppContainerProfile(self.profile)
                self.profile=None


BOOT=r"""
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$ErrorActionPreference='Continue'
$PSDefaultParameterValues['*:ErrorAction']='Stop'
$ProgressPreference='SilentlyContinue'
#SETCWD
while ($null -ne ($orbitLine=[Console]::ReadLine())) {
    $orbitRequest=ConvertFrom-Json -InputObject $orbitLine
    $orbitMarker=$orbitRequest.marker
    $global:LASTEXITCODE=0
    $orbitCode=0
    try {
        # Redirect PowerShell streams 3-6 without *>&1 so native stderr stays on the shared OS pipe,
        # and scope Stop to cmdlets via PSDefaultParameterValues so explicit `2>&1` on native commands
        # does not abort on the first NativeCommandError line under PowerShell 5.1.
        . ([ScriptBlock]::Create($orbitRequest.command)) 3>&1 4>&1 5>&1 6>&1 | Out-String -Stream -Width 300 | ForEach-Object { [Console]::WriteLine($_) }
        $orbitCode=$global:LASTEXITCODE
    } catch {
        [Console]::WriteLine($_.Exception.Message)
        $orbitCode=1
    }
    [Console]::WriteLine()
    [Console]::WriteLine($orbitMarker+':'+[string]$orbitCode+'|'+[string]$PWD)
}
"""
