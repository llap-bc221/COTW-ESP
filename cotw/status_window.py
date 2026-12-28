"""可置顶、可移动和锁定的抗锯齿状态条。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import os
import tkinter as tk
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .theme import (
    ACCENT,
    BORDER,
    MUTED,
    PANEL,
    RAINBOW_COLORS,
    TEXT,
)
from .trophy import GRADE_COLORS

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
ULW_ALPHA = 2
AC_SRC_OVER = 0
AC_SRC_ALPHA = 1
DIB_RGB_COLORS = 0
# 内容变化时合并重绘，彩虹动画仅用于珍禽异兽。
STATUS_REDRAW_INTERVAL_MS = 1000


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", ctypes.c_void_p),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wt.DWORD * 3),
    ]


def _grade_hex(name: str) -> str:
    red, green, blue = GRADE_COLORS[name]
    return f"#{red:02X}{green:02X}{blue:02X}"


class StatusWindow:
    def __init__(
        self,
        parent,
        *,
        connection_var: tk.StringVar,
        read_state_var: tk.StringVar,
        count_var: tk.StringVar,
        grade_vars: dict[str, tk.StringVar],
        great_one_var: tk.StringVar,
    ) -> None:
        self._root = parent
        self._connection_var = connection_var
        self._read_state_var = read_state_var
        self._count_var = count_var
        self._grade_vars = grade_vars
        self._great_one_var = great_one_var
        self._locked = False
        self._drag_anchor: tuple[int, int] | None = None
        self._left_down = False
        self._lock_rect = (0, 0, 0, 0)
        self._rainbow_phase = 0
        self._rainbow_job: str | None = None
        self._width = 0
        self._height = 0
        self._x: int | None = None
        self._y: int | None = None
        self._right_edge: int | None = None
        self._redraw_job: str | None = None
        self._last_signature: tuple | None = None
        self._poll_job: str | None = None
        self._visible = False
        self._traces: list[tuple[tk.StringVar, str]] = []
        self._hwnd = None
        self._class_name = f"COTWESPStatus_{os.getpid()}"
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self._ensure_api()
        self._dpi = self._get_dpi()
        self._scale = max(1.0, self._dpi / 96.0)
        self._fonts: dict[tuple[bool, int], ImageFont.FreeTypeFont] = {}
        self._hwnd = self._create_window()
        for string_var in (
            connection_var,
            read_state_var,
            count_var,
            *grade_vars.values(),
            great_one_var,
        ):
            trace_id = string_var.trace_add("write", self._schedule_redraw)
            self._traces.append((string_var, trace_id))
        self._redraw()
        self._poll_job = self._root.after(16, self._poll_pointer)

    def _ensure_api(self) -> None:
        user32 = self._user32
        gdi32 = self._gdi32
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wt.WORD
        user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, wt.HINSTANCE]
        user32.UnregisterClassW.restype = wt.BOOL
        user32.CreateWindowExW.argtypes = [
            wt.DWORD,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            wt.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.HWND,
            ctypes.c_void_p,
            wt.HINSTANCE,
            ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = wt.HWND
        user32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.LoadCursorW.restype = ctypes.c_void_p
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.UpdateLayeredWindow.argtypes = [
            wt.HWND,
            ctypes.c_void_p,
            ctypes.POINTER(wt.POINT),
            ctypes.POINTER(wt.SIZE),
            ctypes.c_void_p,
            ctypes.POINTER(wt.POINT),
            wt.DWORD,
            ctypes.POINTER(BLENDFUNCTION),
            wt.DWORD,
        ]
        user32.UpdateLayeredWindow.restype = wt.BOOL
        user32.GetDC.argtypes = [wt.HWND]
        user32.GetDC.restype = ctypes.c_void_p
        user32.ReleaseDC.argtypes = [wt.HWND, ctypes.c_void_p]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        user32.GetCursorPos.restype = wt.BOOL
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.ScreenToClient.argtypes = [
            wt.HWND,
            ctypes.POINTER(wt.POINT),
        ]
        user32.ScreenToClient.restype = wt.BOOL
        user32.SetWindowPos.argtypes = [
            wt.HWND,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.UINT,
        ]
        user32.SetWindowPos.restype = wt.BOOL
        user32.DestroyWindow.argtypes = [wt.HWND]
        user32.DestroyWindow.restype = wt.BOOL
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = wt.HMODULE
        self._kernel32 = kernel32
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.CreateDIBSection.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(BITMAPINFO),
            wt.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            wt.DWORD,
        ]
        gdi32.CreateDIBSection.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = wt.BOOL
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = wt.BOOL

    def _get_dpi(self) -> int:
        try:
            self._user32.GetDpiForSystem.restype = wt.UINT
            return int(self._user32.GetDpiForSystem()) or 96
        except (AttributeError, OSError):
            return 96

    def _create_window(self):
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = ctypes.cast(
            self._user32.DefWindowProcW, ctypes.c_void_p
        )
        wc.hInstance = self._kernel32.GetModuleHandleW(None)
        wc.hCursor = self._user32.LoadCursorW(None, ctypes.c_void_p(32512))
        wc.lpszClassName = self._class_name
        if not self._user32.RegisterClassExW(ctypes.byref(wc)):
            raise OSError(
                f"注册状态窗失败：{ctypes.get_last_error()}"
            )
        ex_style = (
            WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_LAYERED
            | WS_EX_NOACTIVATE
        )
        hwnd = self._user32.CreateWindowExW(
            ex_style,
            self._class_name,
            "COTW-ESP 实时雷达",
            WS_POPUP,
            0,
            0,
            1,
            1,
            None,
            None,
            wc.hInstance,
            None,
        )
        if not hwnd:
            raise OSError(f"创建状态窗失败：{ctypes.get_last_error()}")
        self._user32.ShowWindow(hwnd, SW_HIDE)
        return hwnd

    def _font(self, bold: bool, size: int) -> ImageFont.FreeTypeFont:
        key = (bold, size)
        font = self._fonts.get(key)
        if font is not None:
            return font
        windir = os.environ.get("WINDIR", r"C:\Windows")
        filenames = (
            "msyhbd.ttc" if bold else "msyh.ttc",
            "msyh.ttc",
        )
        for filename in filenames:
            path = Path(windir) / "Fonts" / filename
            try:
                font = ImageFont.truetype(str(path), size)
                break
            except OSError:
                continue
        else:
            font = ImageFont.load_default()
        self._fonts[key] = font
        return font

    def _redraw(self) -> None:
        if self._hwnd is None:
            return
        signature = (
            self._connection_var.get(),
            self._read_state_var.get(),
            self._count_var.get(),
            tuple(self._grade_vars[grade].get() for grade in ("无", "铜", "银", "金", "钻")),
            self._great_one_var.get(),
            self._locked,
            self._visible,
            self._rainbow_phase,
        )
        if signature == self._last_signature:
            return
        self._last_signature = signature
        scale = self._scale
        regular = self._font(False, max(9, round(12 * scale)))
        bold = self._font(True, max(9, round(12 * scale)))
        count_font = self._font(True, max(10, round(13.3 * scale)))
        left_items: list[tuple[str, ImageFont.FreeTypeFont, str]] = [
            (self._connection_var.get(), bold, TEXT),
            (self._read_state_var.get(), regular, MUTED),
            (self._count_var.get(), count_font, TEXT),
        ]
        great_one_present = not self._great_one_var.get().endswith(" 0")
        for grade in ("无", "铜", "银", "金", "钻"):
            color = _grade_hex(grade)
            if grade == "无" and great_one_present:
                color = RAINBOW_COLORS[
                    self._rainbow_phase % len(RAINBOW_COLORS)
                ]
            left_items.append(
                (self._grade_vars[grade].get(), regular, color)
            )

        gap = round(10 * scale)
        pad = round(14 * scale)
        height = round(40 * scale)
        lock_size = round(22 * scale)
        widths = [math.ceil(font.getlength(text)) for text, font, _ in left_items]
        widths[3] = max(
            widths[3],
            math.ceil(regular.getlength("奇珍 0")),
        )
        width = (
            pad * 2
            + sum(widths)
            + gap * max(0, len(left_items) - 1)
            + gap
            + lock_size
        )
        supersample = 3
        background = Image.new(
            "RGBA",
            (width * supersample, height * supersample),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(background)
        draw.rounded_rectangle(
            (0, 0, width * supersample - 1, height * supersample - 1),
            radius=height * supersample // 2,
            fill=PANEL,
            outline=BORDER,
            width=supersample,
        )
        image = background.resize(
            (width, height), Image.Resampling.LANCZOS
        )
        draw = ImageDraw.Draw(image)
        x = pad
        for (text, font, color), text_width in zip(left_items, widths):
            draw.text(
                (x, height / 2),
                text,
                font=font,
                fill=color,
                anchor="lm",
            )
            x += text_width + gap
        lock_x = width - pad - lock_size
        lock_y = (height - lock_size) // 2
        lock_color = ACCENT if self._locked else MUTED
        image.alpha_composite(
            self._make_lock_icon(lock_size, lock_color),
            (round(lock_x), round(lock_y)),
        )
        self._lock_rect = (
            round(lock_x) - 4,
            round(lock_y) - 4,
            round(lock_x + lock_size) + 4,
            round(lock_y + lock_size) + 4,
        )
        self._width = width
        self._height = height
        self._update_layered(image, width, height)
        self._sync_rainbow_animation(great_one_present and self._visible)

    def _sync_rainbow_animation(self, active: bool) -> None:
        if active:
            if self._rainbow_job is None:
                self._rainbow_job = self._root.after(
                    STATUS_REDRAW_INTERVAL_MS, self._animate_rainbow
                )
            return
        if self._rainbow_job is not None:
            self._root.after_cancel(self._rainbow_job)
            self._rainbow_job = None
        self._rainbow_phase = 0

    def _animate_rainbow(self) -> None:
        self._rainbow_job = None
        if self._hwnd is None:
            return
        self._rainbow_phase = (
            self._rainbow_phase + 1
        ) % len(RAINBOW_COLORS)
        self._schedule_redraw()

    def _make_lock_icon(self, size: int, color: str) -> Image.Image:
        supersample = 4
        canvas = size * supersample
        image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)

        def s(value: float) -> int:
            return round(value * canvas)

        draw.rounded_rectangle(
            (s(0.22), s(0.45), s(0.78), s(0.90)),
            radius=s(0.10),
            fill=color,
        )
        draw.arc(
            (s(0.30), s(0.15), s(0.70), s(0.63)),
            180,
            360,
            fill=color,
            width=max(1, s(0.10)),
        )
        draw.line(
            (s(0.30), s(0.39), s(0.30), s(0.48)),
            fill=color,
            width=max(1, s(0.10)),
        )
        draw.line(
            (s(0.70), s(0.39), s(0.70), s(0.48)),
            fill=color,
            width=max(1, s(0.10)),
        )
        return image.resize((size, size), Image.Resampling.LANCZOS)

    def _update_layered(self, image: Image.Image, width: int, height: int) -> None:
        screen_width = self._user32.GetSystemMetrics(0)
        if self._x is None:
            self._x = max(0, screen_width - width - 24)
            self._y = 24
        elif self._right_edge is not None:
            self._x = max(0, self._right_edge - width)
        if self._x + width > screen_width - 4:
            self._x = max(0, screen_width - width - 24)
        assert self._y is not None
        self._right_edge = self._x + width
        red, green, blue, alpha = image.split()
        rgb = Image.merge("RGB", (red, green, blue))
        alpha_rgb = Image.merge("RGB", (alpha, alpha, alpha))
        premultiplied = ImageChops.multiply(rgb, alpha_rgb)
        prem_r, prem_g, prem_b = premultiplied.split()
        data = Image.merge(
            "RGBA", (prem_r, prem_g, prem_b, alpha)
        ).tobytes("raw", "BGRA")

        hdc_screen = self._user32.GetDC(None)
        hdc = self._gdi32.CreateCompatibleDC(hdc_screen)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        bitmap = self._gdi32.CreateDIBSection(
            hdc,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits),
            None,
            0,
        )
        if not bitmap or not bits.value:
            self._gdi32.DeleteDC(hdc)
            self._user32.ReleaseDC(None, hdc_screen)
            raise OSError("创建状态窗位图失败")
        ctypes.memmove(bits, data, len(data))
        old = self._gdi32.SelectObject(hdc, bitmap)
        destination = wt.POINT(self._x, self._y)
        source = wt.POINT(0, 0)
        size = wt.SIZE(width, height)
        blend = BLENDFUNCTION(
            AC_SRC_OVER, 0, 255, AC_SRC_ALPHA
        )
        self._user32.UpdateLayeredWindow(
            self._hwnd,
            None,
            ctypes.byref(destination),
            ctypes.byref(size),
            hdc,
            ctypes.byref(source),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )
        self._gdi32.SelectObject(hdc, old)
        self._gdi32.DeleteObject(bitmap)
        self._gdi32.DeleteDC(hdc)
        self._user32.ReleaseDC(None, hdc_screen)

    def _schedule_redraw(self, *_args) -> None:
        if self._redraw_job is None:
            try:
                self._redraw_job = self._root.after_idle(self._do_redraw)
            except tk.TclError:
                self._redraw_job = None

    def _do_redraw(self) -> None:
        self._redraw_job = None
        self._redraw()

    def _poll_pointer(self) -> None:
        self._poll_job = None
        if self._hwnd is None:
            return
        down = bool(self._user32.GetAsyncKeyState(0x01) & 0x8000)
        if self._visible and self._x is not None and self._y is not None:
            point = wt.POINT()
            self._user32.GetCursorPos(ctypes.byref(point))
            inside = (
                self._x <= point.x < self._x + self._width
                and self._y <= point.y < self._y + self._height
            )
            if down and not self._left_down and inside:
                client = wt.POINT(point.x, point.y)
                self._user32.ScreenToClient(
                    self._hwnd, ctypes.byref(client)
                )
                left, top, right, bottom = self._lock_rect
                if left <= client.x <= right and top <= client.y <= bottom:
                    self._locked = not self._locked
                    self._drag_anchor = None
                    self._redraw()
                elif not self._locked:
                    self._drag_anchor = (
                        point.x - self._x,
                        point.y - self._y,
                    )
            elif (
                down
                and self._drag_anchor is not None
                and not self._locked
            ):
                self._x = point.x - self._drag_anchor[0]
                self._y = point.y - self._drag_anchor[1]
                self._right_edge = self._x + self._width
                self._user32.SetWindowPos(
                    self._hwnd,
                    None,
                    self._x,
                    self._y,
                    0,
                    0,
                    SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
                )
        if not down:
            self._drag_anchor = None
        self._left_down = down
        try:
            self._poll_job = self._root.after(16, self._poll_pointer)
        except tk.TclError:
            self._poll_job = None

    def set_visible(self, visible: bool) -> None:
        if self._hwnd is None:
            return
        self._visible = bool(visible)
        if visible:
            self._user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
        else:
            self._user32.ShowWindow(self._hwnd, SW_HIDE)
        self._schedule_redraw()

    def close(self) -> None:
        if self._poll_job is not None:
            try:
                self._root.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        if self._redraw_job is not None:
            try:
                self._root.after_cancel(self._redraw_job)
            except tk.TclError:
                pass
            self._redraw_job = None
        if self._rainbow_job is not None:
            try:
                self._root.after_cancel(self._rainbow_job)
            except tk.TclError:
                pass
            self._rainbow_job = None
        for string_var, trace_id in self._traces:
            try:
                string_var.trace_remove("write", trace_id)
            except tk.TclError:
                pass
        self._traces.clear()
        if self._hwnd is not None:
            self._user32.DestroyWindow(self._hwnd)
            self._hwnd = None
            self._user32.UnregisterClassW(
                self._class_name,
                self._kernel32.GetModuleHandleW(None),
            )
