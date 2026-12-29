"""Minimal Win32 helpers used by the overlay.

Only user32 / kernel32 are used.  The tool never injects a DLL and never
writes to the game process.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import struct
import sys
import time
from dataclasses import dataclass

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
winmm = ctypes.WinDLL("winmm")
winmm.timeBeginPeriod.argtypes = [wt.UINT]
winmm.timeBeginPeriod.restype = wt.UINT
winmm.timeEndPeriod.argtypes = [wt.UINT]
winmm.timeEndPeriod.restype = wt.UINT

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
PROCESS_VM_READ = 0x0010
MAX_PATH = 260
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_POPUP = 0x80000000
WS_MAXIMIZE = 0x01000000
MONITOR_DEFAULTTONEAREST = 2


def start_high_resolution_timers(period_ms: int = 1) -> bool:
    """Request 1 ms scheduler timing so 60/90/120 FPS pacing is reachable."""
    result = winmm.timeBeginPeriod(period_ms)
    if result != 0:
        print(f"启用高精度计时器失败：错误码 {result}", file=sys.stderr)
        return False
    return True


def end_high_resolution_timers(period_ms: int = 1) -> None:
    result = winmm.timeEndPeriod(period_ms)
    if result != 0:
        print(f"释放高精度计时器失败：错误码 {result}", file=sys.stderr)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * MAX_PATH),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("th32ModuleID", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("GlblcntUsage", wt.DWORD),
        ("ProccntUsage", wt.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wt.DWORD),
        ("hModule", wt.HMODULE),
        ("szModule", wt.WCHAR * 256),
        ("szExePath", wt.WCHAR * MAX_PATH),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wt.BOOL
kernel32.Process32NextW.restype = wt.BOOL
kernel32.Module32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
kernel32.Module32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
kernel32.Module32FirstW.restype = wt.BOOL
kernel32.Module32NextW.restype = wt.BOOL
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.ReadProcessMemory.argtypes = [
    wt.HANDLE,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t),
]
kernel32.ReadProcessMemory.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
shell32.IsUserAnAdmin.restype = wt.BOOL
shell32.ShellExecuteW.argtypes = [
    wt.HWND,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.LPCWSTR,
    ctypes.c_int,
]
shell32.ShellExecuteW.restype = wt.HINSTANCE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE,
    wt.DWORD,
    wt.LPWSTR,
    ctypes.POINTER(wt.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

user32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM), wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetClientRect.restype = wt.BOOL
user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
user32.ClientToScreen.restype = wt.BOOL
user32.GetForegroundWindow.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_void_p
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
user32.SetWindowLongPtrW.restype = ctypes.c_void_p
user32.SetWindowPos.argtypes = [
    wt.HWND,
    wt.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.UINT,
]
user32.SetWindowPos.restype = wt.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
user32.MonitorFromWindow.restype = wt.HANDLE
user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wt.BOOL


@dataclass(frozen=True)
class WindowRect:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class ModuleInfo:
    base: int
    size: int
    path: str


def enable_dpi_awareness() -> None:
    """Make GetClientRect/ClientToScreen return physical pixels."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def find_process(exe_name: str) -> int | None:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == exe_name.lower():
                return int(entry.th32ProcessID)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        return None
    finally:
        kernel32.CloseHandle(snap)


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    # WaitForSingleObject needs SYNCHRONIZE on the handle; QUERY_LIMITED alone
    # makes the wait fail with ERROR_ACCESS_DENIED for every process.
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid
    )
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def is_user_admin() -> bool:
    try:
        return bool(shell32.IsUserAnAdmin())
    except OSError:
        return False


def requires_admin_restart(exc: BaseException) -> bool:
    """判断异常是否属于可通过管理员重启解决的权限错误。"""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (5, 1314):
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "错误码 5",
            "错误码 1314",
            "access is denied",
            "access denied",
            "拒绝访问",
            "需要管理员",
            "以管理员身份",
        )
    )


def relaunch_as_admin(
    executable: str,
    parameters: str,
    working_directory: str,
) -> bool:
    """通过 Windows UAC 请求以管理员身份启动程序。"""
    result = shell32.ShellExecuteW(
        None,
        "runas",
        executable,
        parameters,
        working_directory,
        1,
    )
    return int(result) > 32


kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD


def find_game_window(pid: int) -> int | None:
    candidates: list[tuple[int, int]] = []
    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    @enum_proc
    def visit(hwnd, _lparam):
        owner = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        rect = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width >= 320 and height >= 200:
            candidates.append((width * height, int(hwnd)))
        return True

    user32.EnumWindows(visit, 0)
    if not candidates:
        return None
    return max(candidates)[1]


def window_belongs_to_process(hwnd: int | None, pid: int | None) -> bool:
    if not hwnd or not pid or not user32.IsWindow(hwnd):
        return False
    owner = wt.DWORD()
    if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner)):
        return False
    return owner.value == pid


def client_rect_screen(hwnd: int) -> WindowRect | None:
    rect = wt.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    point = wt.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(point)):
        return None
    return WindowRect(point.x, point.y, rect.right - rect.left, rect.bottom - rect.top)


def fullscreen_from_window_state(
    style: int,
    client: WindowRect | None,
    monitor: WindowRect | None,
) -> bool:
    if client is None or monitor is None:
        return False
    if not (style & WS_POPUP) or (style & WS_CAPTION):
        return False
    if style & WS_MAXIMIZE:
        # 最大化无边框窗口仍属于窗口模式，覆盖显示器并不等于独占全屏。
        return False
    return (
        client.x <= monitor.x
        and client.y <= monitor.y
        and client.x + client.width >= monitor.x + monitor.width
        and client.y + client.height >= monitor.y + monitor.height
    )


def is_fullscreen_window(hwnd: int) -> bool:
    style = int(user32.GetWindowLongPtrW(hwnd, GWL_STYLE) or 0)
    client = client_rect_screen(hwnd)
    if client is None:
        return False
    monitor_handle = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not monitor_handle:
        return False
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(monitor_handle, ctypes.byref(info)):
        return False
    bounds = info.rcMonitor
    monitor = WindowRect(
        bounds.left,
        bounds.top,
        bounds.right - bounds.left,
        bounds.bottom - bounds.top,
    )
    return fullscreen_from_window_state(style, client, monitor)


def foreground_pid() -> int:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def root_window(hwnd: int) -> int:
    """Return the top-level wrapper HWND for a Tk child window."""
    GA_ROOT = 2
    root = user32.GetAncestor(hwnd, GA_ROOT)
    return int(root or hwnd)


def make_click_through(hwnd: int) -> None:
    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    hwnd = root_window(hwnd)
    style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    style = int(style or 0)
    user32.SetWindowLongPtrW(
        hwnd,
        GWL_EXSTYLE,
        ctypes.c_void_p(
            style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        ),
    )


def place_topmost(hwnd: int, rect: WindowRect) -> None:
    HWND_TOPMOST = wt.HWND(-1)
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
    user32.SetWindowPos(
        hwnd,
        HWND_TOPMOST,
        rect.x,
        rect.y,
        rect.width,
        rect.height,
        SWP_NOACTIVATE | SWP_SHOWWINDOW,
    )


def key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


class ReadError(RuntimeError):
    pass


class ProcessMemory:
    """Read-only view of a 64-bit process."""

    def __init__(self, pid: int):
        self.pid = pid
        self._read_buffer = None
        # Deliberately no PROCESS_VM_WRITE / PROCESS_VM_OPERATION and no
        # PROCESS_CREATE_THREAD. This handle can only query and read.
        self.handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
        )
        if not self.handle:
            raise ReadError(
                f"OpenProcess 失败，错误码 {ctypes.get_last_error()}；请用管理员身份运行"
            )
        self.module = self._find_main_module()
        self._image_path = self._query_image_path()

    def _find_main_module(self) -> ModuleInfo:
        snap = kernel32.CreateToolhelp32Snapshot(
            TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, self.pid
        )
        if snap == INVALID_HANDLE_VALUE:
            raise ReadError(f"无法枚举模块，错误码 {ctypes.get_last_error()}")
        try:
            entry = MODULEENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = kernel32.Module32FirstW(snap, ctypes.byref(entry))
            best: ModuleInfo | None = None
            while ok:
                info = ModuleInfo(
                    int(entry.modBaseAddr or 0),
                    int(entry.modBaseSize),
                    entry.szExePath,
                )
                if entry.szModule.lower().endswith(".exe"):
                    if best is None or info.size > best.size:
                        best = info
                ok = kernel32.Module32NextW(snap, ctypes.byref(entry))
            if best is None:
                raise ReadError("没有找到主模块")
            return best
        finally:
            kernel32.CloseHandle(snap)

    def _query_image_path(self) -> str:
        buf = ctypes.create_unicode_buffer(32768)
        size = wt.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(
            self.handle, 0, buf, ctypes.byref(size)
        ):
            return os.path.basename(self.module.path)
        return buf.value

    @property
    def image_path(self) -> str:
        return self._image_path

    @property
    def base(self) -> int:
        return self.module.base

    @property
    def module_size(self) -> int:
        return self.module.size

    def read(self, address: int, size: int) -> bytes:
        if not (0x10000 <= address <= 0x7FFFFFFFFFFF) or not (0 < size <= 1 << 20):
            raise ReadError(f"非法读取范围 {address:#x} + {size:#x}")
        buffer = self._read_buffer
        if buffer is None or len(buffer) < size:
            buffer = ctypes.create_string_buffer(size)
            self._read_buffer = buffer
        got = ctypes.c_size_t(0)
        if not kernel32.ReadProcessMemory(
            self.handle,
            ctypes.c_void_p(address),
            buffer,
            size,
            ctypes.byref(got),
        ) or got.value != size:
            raise ReadError(
                f"ReadProcessMemory 失败 {address:#x} + {size:#x}，"
                f"错误码 {ctypes.get_last_error()}"
            )
        return buffer.raw[:size]

    def try_read(self, address: int, size: int) -> bytes | None:
        try:
            return self.read(address, size)
        except ReadError:
            return None

    def u64(self, address: int) -> int:
        return struct.unpack("<Q", self.read(address, 8))[0]

    def try_u64(self, address: int) -> int | None:
        raw = self.try_read(address, 8)
        return None if raw is None else struct.unpack("<Q", raw)[0]

    def f32(self, address: int, count: int = 1) -> tuple[float, ...]:
        raw = self.read(address, 4 * count)
        return struct.unpack(f"<{count}f", raw)

    def close(self) -> None:
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self) -> "ProcessMemory":
        return self

    def __exit__(self, *args) -> None:
        self.close()


def sha256_file(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def monotonic_ms() -> int:
    return int(time.monotonic() * 1000)
