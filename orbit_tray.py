"""Pure-stdlib Windows system tray icon for Orbit (ctypes Win32 API)."""
import ctypes as c
from ctypes import wintypes as w
import threading

WM_USER = 0x0400
WM_TRAY = WM_USER + 20
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTALIGN = 0x0008
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100
IDI_APPLICATION = 32512

CMD_OPEN = 1001
CMD_UNLOAD = 1002
CMD_EXIT = 1003

LRESULT = c.c_ssize_t
WNDPROC = c.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class WNDCLASSEXW(c.Structure):
    _fields_ = [
        ('cbSize', w.UINT),
        ('style', w.UINT),
        ('lpfnWndProc', WNDPROC),
        ('cbClsExtra', c.c_int),
        ('cbWndExtra', c.c_int),
        ('hInstance', w.HINSTANCE),
        ('hIcon', w.HICON),
        ('hCursor', w.HANDLE),
        ('hbrBackground', w.HBRUSH),
        ('lpszMenuName', w.LPCWSTR),
        ('lpszClassName', w.LPCWSTR),
        ('hIconSm', w.HICON),
    ]


class NOTIFYICONDATAW(c.Structure):
    _fields_ = [
        ('cbSize', w.DWORD),
        ('hWnd', w.HWND),
        ('uID', w.UINT),
        ('uFlags', w.UINT),
        ('uCallbackMessage', w.UINT),
        ('hIcon', w.HICON),
        ('szTip', w.WCHAR * 128),
        ('dwState', w.DWORD),
        ('dwStateMask', w.DWORD),
        ('szInfo', w.WCHAR * 256),
        ('uVersion', w.UINT),
        ('szInfoTitle', w.WCHAR * 64),
        ('dwInfoFlags', w.DWORD),
        ('guidItem', c.c_byte * 16),
        ('hBalloonIcon', w.HICON),
    ]


class ICONINFO(c.Structure):
    _fields_ = [
        ('fIcon', w.BOOL),
        ('xHotspot', w.DWORD),
        ('yHotspot', w.DWORD),
        ('hbmMask', w.HBITMAP),
        ('hbmColor', w.HBITMAP),
    ]


def _make_orbit_icon(user32, gdi32):
    """Create a 32x32 ARGB Orbit tray icon in memory; falls back to default icon on failure."""
    try:
        size = 32
        pixels = bytearray(size * size * 4)
        cx = cy = (size - 1) / 2.0
        for y in range(size):
            for x in range(size):
                dx, dy = x - cx, y - cy
                dist = (dx * dx + dy * dy) ** 0.5
                idx = (y * size + x) * 4
                # Teal circle (#087b60) with crisp white orbit ring and center dot
                if dist <= 14.5:
                    if 8.2 <= dist <= 10.6 or dist <= 3.6:
                        b, g, r, a = 255, 255, 255, 255
                    else:
                        b, g, r, a = 96, 123, 8, 255
                else:
                    b, g, r, a = 0, 0, 0, 0
                pixels[idx:idx + 4] = bytes((b, g, r, a))
        buf = (c.c_ubyte * len(pixels)).from_buffer(pixels)
        gdi32.CreateBitmap.argtypes = [c.c_int, c.c_int, w.UINT, w.UINT, c.c_void_p]
        gdi32.CreateBitmap.restype = w.HBITMAP
        gdi32.DeleteObject.argtypes = [w.HGDIOBJ]
        hbm_color = gdi32.CreateBitmap(size, size, 1, 32, buf)
        mask = (c.c_ubyte * (size * size // 8))()
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, mask)
        info = ICONINFO(True, 0, 0, hbm_mask, hbm_color)
        user32.CreateIconIndirect.argtypes = [c.POINTER(ICONINFO)]
        user32.CreateIconIndirect.restype = w.HICON
        hicon = user32.CreateIconIndirect(c.byref(info))
        gdi32.DeleteObject(hbm_color)
        gdi32.DeleteObject(hbm_mask)
        if hicon:
            return hicon, True
    except Exception:
        pass
    user32.LoadIconW.argtypes = [w.HINSTANCE, w.LPCWSTR]
    user32.LoadIconW.restype = w.HICON
    return user32.LoadIconW(None, c.cast(IDI_APPLICATION, w.LPCWSTR)), False


class TrayIcon:
    """Windows notification area icon with Open / Unload / Exit menu."""

    def __init__(self, on_open, on_unload, on_exit, tip='Orbit 本地推理台 (127.0.0.1:8765)'):
        self.on_open = on_open
        self.on_unload = on_unload
        self.on_exit = on_exit
        self.tip = tip[:127]
        self.hwnd = None
        self._thread = None
        self._ready = threading.Event()
        self._user32 = c.WinDLL('user32', use_last_error=True)
        self._shell32 = c.WinDLL('shell32', use_last_error=True)
        self._gdi32 = c.WinDLL('gdi32', use_last_error=True)
        self._kernel32 = c.WinDLL('kernel32', use_last_error=True)
        self._user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self._user32.DefWindowProcW.restype = LRESULT
        self._user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self._user32.DestroyWindow.argtypes = [w.HWND]
        self._user32.DestroyIcon.argtypes = [w.HICON]
        self._user32.CreatePopupMenu.restype = w.HMENU
        self._user32.DestroyMenu.argtypes = [w.HMENU]
        self._user32.AppendMenuW.argtypes = [w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR]
        self._user32.SetForegroundWindow.argtypes = [w.HWND]
        self._user32.TrackPopupMenu.argtypes = [w.HMENU, w.UINT, c.c_int, c.c_int, c.c_int, w.HWND, c.c_void_p]
        self._user32.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p]
        self._user32.CreateWindowExW.restype = w.HWND
        self._user32.UnregisterClassW.argtypes = [w.LPCWSTR, w.HINSTANCE]
        self._shell32.Shell_NotifyIconW.argtypes = [w.DWORD, c.POINTER(NOTIFYICONDATAW)]

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self):
        hwnd = self.hwnd
        if hwnd:
            self._user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _show_menu(self, hwnd):
        u32 = self._user32
        u32.CreatePopupMenu.restype = w.HMENU
        menu = u32.CreatePopupMenu()
        if not menu:
            return
        try:
            u32.AppendMenuW(menu, MF_STRING, CMD_OPEN, '打开 Orbit (127.0.0.1:8765)')
            u32.AppendMenuW(menu, MF_STRING, CMD_UNLOAD, '卸载当前模型')
            u32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(menu, MF_STRING, CMD_EXIT, '退出 Orbit')
            pt = w.POINT()
            u32.GetCursorPos(c.byref(pt))
            u32.SetForegroundWindow(hwnd)
            cmd = u32.TrackPopupMenu(menu, TPM_RIGHTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None)
            u32.PostMessageW(hwnd, 0, 0, 0)
            if cmd == CMD_OPEN and self.on_open:
                threading.Thread(target=self.on_open, daemon=True).start()
            elif cmd == CMD_UNLOAD and self.on_unload:
                threading.Thread(target=self.on_unload, daemon=True).start()
            elif cmd == CMD_EXIT and self.on_exit:
                threading.Thread(target=self.on_exit, daemon=True).start()
        finally:
            u32.DestroyMenu(menu)

    def _run(self):
        u32, s32, k32 = self._user32, self._shell32, self._kernel32
        k32.GetModuleHandleW.restype = w.HMODULE
        hinst = k32.GetModuleHandleW(None)
        hicon, owned_icon = _make_orbit_icon(u32, self._gdi32)
        cls_name = f'OrbitTrayClass_{id(self)}'

        def wndproc(hwnd, msg, wp, lp):
            if msg == WM_TRAY:
                if lp in (WM_RBUTTONUP, WM_LBUTTONUP):
                    self._show_menu(hwnd)
                return 0
            if msg == WM_CLOSE:
                u32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                u32.PostQuitMessage(0)
                return 0
            return u32.DefWindowProcW(hwnd, msg, wp, lp)

        proc_cb = WNDPROC(wndproc)
        wc = WNDCLASSEXW()
        wc.cbSize = c.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = proc_cb
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        atom = u32.RegisterClassExW(c.byref(wc))
        if not atom:
            self._ready.set()
            return

        u32.CreateWindowExW.restype = w.HWND
        hwnd = u32.CreateWindowExW(0, cls_name, 'OrbitTray', 0, 0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            u32.UnregisterClassW(cls_name, hinst)
            self._ready.set()
            return
        self.hwnd = hwnd

        nid = NOTIFYICONDATAW()
        nid.cbSize = c.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = hicon
        nid.szTip = self.tip
        s32.Shell_NotifyIconW(NIM_ADD, c.byref(nid))
        self._ready.set()

        msg = w.MSG()
        try:
            while u32.GetMessageW(c.byref(msg), None, 0, 0) > 0:
                u32.TranslateMessage(c.byref(msg))
                u32.DispatchMessageW(c.byref(msg))
        finally:
            s32.Shell_NotifyIconW(NIM_DELETE, c.byref(nid))
            if owned_icon and hicon:
                u32.DestroyIcon(hicon)
            self.hwnd = None
            u32.UnregisterClassW(cls_name, hinst)
