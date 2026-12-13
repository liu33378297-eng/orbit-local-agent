"""Windows dedicated GPU memory, summed over adapters."""
import ctypes as c
from contextlib import closing
from ctypes import wintypes as w
from datetime import datetime, timezone
from queue import Empty, SimpleQueue
from threading import Lock, Thread
import time
import winreg


def adapter():
    cards = [(0, 'GPU')]
    path = r'SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
    for i in range(16):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path + f'\\{i:04d}') as k:
                cards.append((winreg.QueryValueEx(k, 'HardwareInformation.qwMemorySize')[0],
                              winreg.QueryValueEx(k, 'DriverDesc')[0]))
        except OSError:
            pass
    return max(cards)


class Item(c.Structure):
    _fields_ = [('name', w.LPWSTR), ('status', w.DWORD), ('value', c.c_longlong)]


def memory():
    pdh = c.WinDLL('pdh')
    query, counter = w.HANDLE(), w.HANDLE()
    if pdh.PdhOpenQueryW(None, 0, c.byref(query)):
        raise OSError('PDH open failed')
    try:
        if pdh.PdhAddEnglishCounterW(query, r'\GPU Adapter Memory(*)\Dedicated Usage', 0, c.byref(counter)):
            raise OSError('GPU counter unavailable')
        while True:
            size, count = w.DWORD(), w.DWORD()
            pdh.PdhCollectQueryData(query)
            read = pdh.PdhGetFormattedCounterArrayW
            read(counter, 0x400, c.byref(size), c.byref(count), None)
            buf = c.create_string_buffer(size.value)
            if read(counter, 0x400, c.byref(size), c.byref(count), buf):
                yield None
                continue
            items = c.cast(buf, c.POINTER(Item))[:count.value]
            vals = [x.value for x in items if x.status in (0, 1)]
            yield sum(vals) if vals else None
    finally:
        pdh.PdhCloseQuery(query)


_sample_slot = Lock()


def sample_memory(timeout=.75):
    """Return one recent dedicated-memory reading within a bounded wait."""
    def sample(value, reason=''):
        return dict(bytes=value,time=datetime.now(timezone.utc).isoformat(),reason=reason)

    if not _sample_slot.acquire(blocking=False):
        return sample(None,'上次显存计数器采样仍未返回')
    result=SimpleQueue()

    def read():
        try:
            with closing(memory()) as values:
                for _ in range(3):
                    value=next(values,None)
                    if value is not None:
                        break
                    time.sleep(.1)
            reading=sample(value,'显存计数器没有返回有效数据' if value is None else '')
        except Exception as exc:
            reading=sample(None,str(exc) or '显存计数器读取失败')
        finally:
            _sample_slot.release()
        result.put(reading)

    try:
        Thread(target=read,daemon=True).start()
    except RuntimeError as exc:
        _sample_slot.release()
        return sample(None,str(exc))
    try:
        return result.get(timeout=timeout)
    except Empty:
        return sample(None,'显存采样超时')


def child_guard():
    """Keep child servers from surviving abrupt closure of the console."""
    kernel = c.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    job = w.HANDLE(kernel.CreateJobObjectW(None, None))
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on Win64
    info = c.create_string_buffer(144)
    w.DWORD.from_buffer(info, 16).value = 0x2000
    if not (job and kernel.SetInformationJobObject(job, 9, info, len(info))
            and kernel.AssignProcessToJobObject(job, w.HANDLE(-1))):
        raise c.WinError(c.get_last_error())
    return job
