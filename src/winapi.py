"""Minimal ctypes bindings for the documented Win32 APIs RDP Nexus relies on.

Only user32 / kernel32 / dwmapi / gdi32 functions are used, every one of them with
explicit argtypes/restype so 64-bit handles are never truncated.  gdi32 is only
used to read the RDP window's pixels (PrintWindow) for remote lock-screen detection.  Keyboard input
goes only through SendInput (the documented, foreground-routed input path), and
only while the RDP window is the active window.  The only window messages posted
to another process are the remote-pointer mouse moves of background mode, and
only to the selected RDP window's input window (see background_input.py).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t
HHOOK = wintypes.HANDLE
HMONITOR = wintypes.HANDLE
HDESK = wintypes.HANDLE

# --- constants ---------------------------------------------------------------
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

WH_MOUSE_LL = 14
HC_ACTION = 0
LLMHF_INJECTED = 0x00000001

WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
PM_NOREMOVE = 0x0000

GA_ROOT = 2
GW_OWNER = 4

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

MONITOR_DEFAULTTONULL = 0
MONITOR_DEFAULTTONEAREST = 2
WS_CAPTION = 0x00C00000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14
SPI_GETSCREENSAVERRUNNING = 0x0072
UOI_NAME = 2
DESKTOP_READOBJECTS = 0x0001

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_MINIMIZEBOX = 0x00020000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SW_MINIMIZE = 6
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_MBUTTON = 0x04
VK_XBUTTON1 = 0x05
VK_XBUTTON2 = 0x06
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_CAPITAL = 0x14
VK_LWIN = 0x5B
VK_RWIN = 0x5C

MAPVK_VK_TO_VSC_EX = 4
PW_RENDERFULLCONTENT = 0x00000002  # PrintWindow: capture DirectX/DWM-composed content too
DIB_RGB_COLORS = 0
BI_RGB = 0


# --- structures --------------------------------------------------------------
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


def _bind(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = list(argtypes)
    return fn


# --- user32 --------------------------------------------------------------------
GetForegroundWindow = _bind(user32, "GetForegroundWindow", wintypes.HWND)
GetAncestor = _bind(user32, "GetAncestor", wintypes.HWND, wintypes.HWND, wintypes.UINT)
GetWindow = _bind(user32, "GetWindow", wintypes.HWND, wintypes.HWND, wintypes.UINT)
IsWindow = _bind(user32, "IsWindow", wintypes.BOOL, wintypes.HWND)
IsWindowVisible = _bind(user32, "IsWindowVisible", wintypes.BOOL, wintypes.HWND)
IsWindowEnabled = _bind(user32, "IsWindowEnabled", wintypes.BOOL, wintypes.HWND)
IsIconic = _bind(user32, "IsIconic", wintypes.BOOL, wintypes.HWND)
IsHungAppWindow = _bind(user32, "IsHungAppWindow", wintypes.BOOL, wintypes.HWND)
GetWindowThreadProcessId = _bind(
    user32, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
)
GetClassNameW = _bind(user32, "GetClassNameW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
GetWindowTextW = _bind(user32, "GetWindowTextW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
GetWindowTextLengthW = _bind(user32, "GetWindowTextLengthW", ctypes.c_int, wintypes.HWND)
EnumWindows = _bind(user32, "EnumWindows", wintypes.BOOL, WNDENUMPROC, wintypes.LPARAM)
EnumChildWindows = _bind(user32, "EnumChildWindows", wintypes.BOOL, wintypes.HWND, WNDENUMPROC, wintypes.LPARAM)
GetClientRect = _bind(user32, "GetClientRect", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
GetWindowRect = _bind(user32, "GetWindowRect", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
ClientToScreen = _bind(user32, "ClientToScreen", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.POINT))
WindowFromPoint = _bind(user32, "WindowFromPoint", wintypes.HWND, wintypes.POINT)
MonitorFromPoint = _bind(user32, "MonitorFromPoint", HMONITOR, wintypes.POINT, wintypes.DWORD)
MonitorFromWindow = _bind(user32, "MonitorFromWindow", HMONITOR, wintypes.HWND, wintypes.DWORD)
GetMonitorInfoW = _bind(user32, "GetMonitorInfoW", wintypes.BOOL, HMONITOR, ctypes.POINTER(MONITORINFO))
GetCursorPos = _bind(user32, "GetCursorPos", wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
GetSystemMetrics = _bind(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
GetAsyncKeyState = _bind(user32, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
GetLastInputInfo = _bind(user32, "GetLastInputInfo", wintypes.BOOL, ctypes.POINTER(LASTINPUTINFO))
SendInput = _bind(user32, "SendInput", wintypes.UINT, wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
SetWindowsHookExW = _bind(
    user32, "SetWindowsHookExW", HHOOK, ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD
)
CallNextHookEx = _bind(user32, "CallNextHookEx", LRESULT, HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
UnhookWindowsHookEx = _bind(user32, "UnhookWindowsHookEx", wintypes.BOOL, HHOOK)
GetMessageW = _bind(user32, "GetMessageW", wintypes.BOOL, ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                    wintypes.UINT, wintypes.UINT)
PeekMessageW = _bind(user32, "PeekMessageW", wintypes.BOOL, ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                     wintypes.UINT, wintypes.UINT, wintypes.UINT)
PostThreadMessageW = _bind(user32, "PostThreadMessageW", wintypes.BOOL, wintypes.DWORD, wintypes.UINT,
                           wintypes.WPARAM, wintypes.LPARAM)
PostMessageW = _bind(user32, "PostMessageW", wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                     wintypes.LPARAM)
OpenInputDesktop = _bind(user32, "OpenInputDesktop", HDESK, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
CloseDesktop = _bind(user32, "CloseDesktop", wintypes.BOOL, HDESK)
GetUserObjectInformationW = _bind(user32, "GetUserObjectInformationW", wintypes.BOOL, wintypes.HANDLE,
                                  ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
SystemParametersInfoW = _bind(user32, "SystemParametersInfoW", wintypes.BOOL, wintypes.UINT, wintypes.UINT,
                              wintypes.LPVOID, wintypes.UINT)
AttachThreadInput = _bind(user32, "AttachThreadInput", wintypes.BOOL, wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
SetForegroundWindow = _bind(user32, "SetForegroundWindow", wintypes.BOOL, wintypes.HWND)
BringWindowToTop = _bind(user32, "BringWindowToTop", wintypes.BOOL, wintypes.HWND)
GetParent = _bind(user32, "GetParent", wintypes.HWND, wintypes.HWND)
ShowWindow = _bind(user32, "ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)
MessageBoxW = _bind(user32, "MessageBoxW", ctypes.c_int, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                    wintypes.UINT)
GetKeyState = _bind(user32, "GetKeyState", ctypes.c_short, ctypes.c_int)
GetKeyboardLayout = _bind(user32, "GetKeyboardLayout", wintypes.HKL, wintypes.DWORD)
VkKeyScanExW = _bind(user32, "VkKeyScanExW", ctypes.c_short, wintypes.WCHAR, wintypes.HKL)
MapVirtualKeyExW = _bind(user32, "MapVirtualKeyExW", wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.HKL)
GetWindowDC = _bind(user32, "GetWindowDC", wintypes.HDC, wintypes.HWND)
ReleaseDC = _bind(user32, "ReleaseDC", ctypes.c_int, wintypes.HWND, wintypes.HDC)
PrintWindow = _bind(user32, "PrintWindow", wintypes.BOOL, wintypes.HWND, wintypes.HDC, wintypes.UINT)
if hasattr(user32, "GetWindowLongPtrW"):
    GetWindowLongPtrW = _bind(user32, "GetWindowLongPtrW", ctypes.c_ssize_t, wintypes.HWND, ctypes.c_int)
    SetWindowLongPtrW = _bind(user32, "SetWindowLongPtrW", ctypes.c_ssize_t, wintypes.HWND, ctypes.c_int,
                              ctypes.c_ssize_t)
else:  # 32-bit Python
    GetWindowLongPtrW = _bind(user32, "GetWindowLongW", ctypes.c_long, wintypes.HWND, ctypes.c_int)
    SetWindowLongPtrW = _bind(user32, "SetWindowLongW", ctypes.c_long, wintypes.HWND, ctypes.c_int, ctypes.c_long)

# --- kernel32 ------------------------------------------------------------------
GetTickCount = _bind(kernel32, "GetTickCount", wintypes.DWORD)
GetCurrentThreadId = _bind(kernel32, "GetCurrentThreadId", wintypes.DWORD)
GetModuleHandleW = _bind(kernel32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)
OpenProcess = _bind(kernel32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
CloseHandle = _bind(kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
QueryFullProcessImageNameW = _bind(kernel32, "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE,
                                   wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
CreateMutexW = _bind(kernel32, "CreateMutexW", wintypes.HANDLE, wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)

# --- dwmapi --------------------------------------------------------------------
DwmGetWindowAttribute = _bind(dwmapi, "DwmGetWindowAttribute", ctypes.c_long, wintypes.HWND, wintypes.DWORD,
                              wintypes.LPVOID, wintypes.DWORD)
DwmSetWindowAttribute = _bind(dwmapi, "DwmSetWindowAttribute", ctypes.c_long, wintypes.HWND, wintypes.DWORD,
                              wintypes.LPCVOID, wintypes.DWORD)

# --- gdi32 (PrintWindow capture of the RDP window while it is behind other windows) ---------
CreateCompatibleDC = _bind(gdi32, "CreateCompatibleDC", wintypes.HDC, wintypes.HDC)
CreateCompatibleBitmap = _bind(gdi32, "CreateCompatibleBitmap", wintypes.HBITMAP, wintypes.HDC, ctypes.c_int,
                               ctypes.c_int)
SelectObject = _bind(gdi32, "SelectObject", wintypes.HGDIOBJ, wintypes.HDC, wintypes.HGDIOBJ)
DeleteObject = _bind(gdi32, "DeleteObject", wintypes.BOOL, wintypes.HGDIOBJ)
DeleteDC = _bind(gdi32, "DeleteDC", wintypes.BOOL, wintypes.HDC)
GetDIBits = _bind(gdi32, "GetDIBits", ctypes.c_int, wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                  wintypes.LPVOID, ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT)


# --- small helpers -------------------------------------------------------------
def hwnd_int(value) -> int:
    """Normalise a ctypes HWND (None for NULL) to a plain int."""
    return int(value or 0)


def tick_count() -> int:
    return int(GetTickCount())


def tick_delta(later: int, earlier: int) -> int:
    """Signed difference of two 32-bit GetTickCount values (handles wrap-around)."""
    delta = (later - earlier) & 0xFFFFFFFF
    return delta - 0x100000000 if delta >= 0x80000000 else delta


def last_input_tick() -> int:
    info = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    if not GetLastInputInfo(ctypes.byref(info)):
        return tick_count()
    return int(info.dwTime)


def cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    if not GetCursorPos(ctypes.byref(pt)):
        raise ctypes.WinError(ctypes.get_last_error())
    return pt.x, pt.y


def key_is_down(vk: int) -> bool:
    return bool(GetAsyncKeyState(vk) & 0x8000)


def caps_lock_on() -> bool:
    return bool(GetKeyState(VK_CAPITAL) & 1)


def keyboard_layout_of(hwnd: int) -> int:
    """The keyboard layout (HKL) of the thread that owns `hwnd`, as an int (0 = this thread's)."""
    thread = int(GetWindowThreadProcessId(hwnd, None)) if hwnd else 0
    return int(GetKeyboardLayout(thread) or 0)


def print_window_bgra(hwnd: int) -> tuple[int, int, int, int, bytes] | None:
    """(left, top, width, height, BGRA pixels) of a whole window rendered by PrintWindow, or None.

    Works while the window is covered by other windows (DWM keeps its contents); a minimized
    window has nothing to render.  Read-only: the window's state and focus are not touched.
    """
    r = wintypes.RECT()
    if not GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    width, height = r.right - r.left, r.bottom - r.top
    if width <= 0 or height <= 0 or width * height > 64_000_000:
        return None
    wdc = GetWindowDC(hwnd)
    if not wdc:
        return None
    mdc = bmp = old = None
    try:
        mdc = CreateCompatibleDC(wdc)
        bmp = CreateCompatibleBitmap(wdc, width, height)
        if not mdc or not bmp:
            return None
        old = SelectObject(mdc, bmp)
        if not PrintWindow(hwnd, mdc, PW_RENDERFULLCONTENT):
            return None
        info = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), width, -height, 1, 32, BI_RGB, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(width * height * 4)
        if GetDIBits(mdc, bmp, 0, height, buf, ctypes.byref(info), DIB_RGB_COLORS) != height:
            return None
        return r.left, r.top, width, height, buf.raw
    finally:
        if old:
            SelectObject(mdc, old)
        if bmp:
            DeleteObject(bmp)
        if mdc:
            DeleteDC(mdc)
        ReleaseDC(hwnd, wdc)


def virtual_screen() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the whole virtual desktop in physical pixels."""
    return (
        GetSystemMetrics(SM_XVIRTUALSCREEN),
        GetSystemMetrics(SM_YVIRTUALSCREEN),
        GetSystemMetrics(SM_CXVIRTUALSCREEN),
        GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
    """PostMessage with an lParam built as an unsigned 32-bit value (works on 32- and 64-bit Python)."""
    return bool(PostMessageW(hwnd, msg, wparam & 0xFFFFFFFF, ctypes.c_ssize_t(lparam & 0xFFFFFFFF).value))


def send_inputs(inputs: list[INPUT]) -> int:
    """Insert all events with ONE SendInput call so they cannot be interleaved."""
    if not inputs:
        return 0
    array = (INPUT * len(inputs))(*inputs)
    return int(SendInput(len(inputs), array, ctypes.sizeof(INPUT)))


def enable_dpi_awareness() -> None:
    """Per-monitor DPI awareness so every coordinate we read or send is a physical pixel.

    CustomTkinter requests the same mode (PROCESS_PER_MONITOR_DPI_AWARE); doing it
    first guarantees the worker threads see physical coordinates from the start.
    """
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except (OSError, AttributeError):
        try:
            user32.SetProcessDPIAware()
        except (OSError, AttributeError):
            pass
