"""Read-only AMD ADL PMLog, run in a helper process to isolate native drivers."""
import ctypes as c
import json
import time
import os

class Log(c.Structure):
    _fields_=[('size',c.c_int),('sensors',(c.c_int*2)*256)]

def samples():
    api=c.WinDLL(os.path.join(os.environ['SystemRoot'],'System32','atiadlxx.dll'))
    alloc=c.CDLL('msvcrt').malloc
    alloc.restype=c.c_void_p
    alloc.argtypes=[c.c_size_t]
    callback=c.WINFUNCTYPE(c.c_void_p,c.c_int)(alloc)
    handle=c.c_void_p()
    if api.ADL2_Main_Control_Create(callback,1,c.byref(handle)):
        return
    try:
        count=c.c_int()
        api.ADL2_Adapter_NumberOfAdapters_Get(handle,c.byref(count))
        while True:
            for i in range(count.value):
                data=Log(c.sizeof(Log))
                if api.ADL2_New_QueryPMLogData_Get(handle,i,c.byref(data)):
                    continue
                def sensor(n, upper):
                    supported,value=data.sensors[n]
                    return value if supported and 0<=value<=upper else None
                temp=sensor(8,150)
                if not temp:
                    continue
                board=sensor(73,1000)
                yield dict(temp=temp,util=sensor(19,100),power=board or sensor(23,1000),
                           source='板卡' if board else '芯片')
                break
            else:
                return
            time.sleep(.75)
    finally:
        api.ADL2_Main_Control_Destroy(handle)

if __name__=='__main__':
    for sample in samples():
        print(json.dumps(sample),flush=True)
