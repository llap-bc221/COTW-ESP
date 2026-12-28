"""深色界面主题与自定义开关控件。"""
from __future__ import annotations

import ctypes
import os
import sys
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageDraw, ImageTk

BG = "#0E1116"
PANEL = "#151A22"
PANEL_ALT = "#1B222C"
BUTTON_BG = "#202A37"
BUTTON_HOVER = "#2A3748"
BUTTON_PRESSED = "#18212C"
DISABLED_BG = "#171C24"
BORDER = "#2B3644"
TEXT = "#E6EAF0"
SECONDARY = "#B7C2CF"
MUTED = "#98A2B3"
DISABLED_TEXT = "#687384"
DANGER = "#FF7A7A"
WARNING = "#FDB022"
ACCENT = "#4F8EF7"
ACCENT_HOVER = "#73A7FF"
OFF_TRACK = "#394655"
DISABLED_TRACK = "#2A3340"
KNOB = "#F8FAFC"
KNOB_DISABLED = "#788496"
LINK = "#7DB4FF"
RAINBOW_COLORS = (
    "#FF5A5F",
    "#FF9F1C",
    "#FFD60A",
    "#5CE65C",
    "#2EC4FF",
    "#4F8EF7",
    "#B06CFF",
    "#FF5CCF",
)
RAINBOW_INTERVAL_MS = 90


def apply_theme(root: tk.Tk) -> None:
    root.configure(bg=BG)
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError as exc:
        print(f"切换界面主题失败：{exc}", file=sys.stderr)
    style.configure(".", background=PANEL, foreground=TEXT)
    style.configure("TFrame", background=PANEL)
    style.configure("TLabel", background=PANEL, foreground=TEXT)
    style.configure(
        "TLabelframe",
        background=PANEL,
        foreground=TEXT,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        borderwidth=1,
        relief="solid",
    )
    style.configure(
        "TLabelframe.Label",
        background=PANEL,
        foreground=TEXT,
        font=("Microsoft YaHei UI", 9, "bold"),
    )
    style.configure(
        "TButton",
        background=BUTTON_BG,
        foreground=TEXT,
        bordercolor=BORDER,
        lightcolor=BUTTON_BG,
        darkcolor=BUTTON_BG,
        focuscolor=ACCENT,
        relief="flat",
        padding=(10, 6),
        font=("Microsoft YaHei UI", 9),
    )
    style.map(
        "TButton",
        background=[
            ("disabled", DISABLED_BG),
            ("pressed", BUTTON_PRESSED),
            ("active", BUTTON_HOVER),
        ],
        foreground=[("disabled", DISABLED_TEXT)],
    )
    style.configure(
        "TCheckbutton",
        background=PANEL,
        foreground=TEXT,
        font=("Microsoft YaHei UI", 9),
    )
    style.map(
        "TCheckbutton",
        background=[("active", PANEL)],
        foreground=[("disabled", DISABLED_TEXT)],
    )
    style.configure(
        "TCombobox",
        fieldbackground=PANEL_ALT,
        background=PANEL_ALT,
        foreground=TEXT,
        arrowcolor=MUTED,
        bordercolor=BORDER,
        lightcolor=PANEL_ALT,
        darkcolor=PANEL_ALT,
        selectbackground=PANEL_ALT,
        selectforeground=TEXT,
        padding=(6, 3),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", PANEL_ALT)],
        foreground=[("readonly", TEXT)],
        selectbackground=[("readonly", PANEL_ALT)],
        selectforeground=[("readonly", TEXT)],
    )
    style.configure(
        "TScale",
        background=ACCENT,
        troughcolor=BORDER,
        bordercolor=BORDER,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
        sliderrelief="flat",
    )
    style.map("TScale", background=[("active", ACCENT_HOVER)])
    style.configure(
        "TScrollbar",
        background=BUTTON_BG,
        troughcolor=BG,
        bordercolor=BG,
        lightcolor=BUTTON_BG,
        darkcolor=BUTTON_BG,
        arrowcolor=MUTED,
    )
    style.map(
        "TScrollbar",
        background=[("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
    )
    style.configure(
        "TProgressbar",
        background=ACCENT,
        troughcolor=PANEL_ALT,
        bordercolor=BORDER,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
    )
    style.configure("TSeparator", background=BORDER)
    root.option_add("*TCombobox*Listbox.background", PANEL_ALT)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")


def enable_dark_titlebar(root: tk.Tk) -> None:
    if os.name != "nt":
        return
    root.update_idletasks()
    try:
        user32 = ctypes.WinDLL("user32")
        dwmapi = ctypes.WinDLL("dwmapi")
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        for attribute in (20, 19):
            enabled = ctypes.c_int(1)
            result = dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(enabled), ctypes.sizeof(enabled)
            )
            if result == 0:
                return
    except (AttributeError, OSError) as exc:
        print(f"设置深色标题栏失败：{exc}", file=sys.stderr)


class ToggleSwitch(ttk.Frame):
    """带文字标签的深色开关，兼容 BooleanVar 与 command。"""

    def __init__(
        self,
        parent,
        *,
        variable: tk.BooleanVar,
        text: str,
        command=None,
        **kwargs,
    ) -> None:
        super().__init__(parent, **kwargs)
        self._variable = variable
        self._command = command
        self._enabled = True
        self._focused = False
        self._images: dict[tuple[bool, bool], ImageTk.PhotoImage] = {}
        self._current_image: ImageTk.PhotoImage | None = None
        self._scale = max(1.0, parent.winfo_fpixels("1i") / 96.0)
        width = round(38 * self._scale)
        height = round(22 * self._scale)
        self._canvas = tk.Canvas(
            self,
            width=width,
            height=height,
            background=PANEL,
            highlightthickness=0,
            bd=0,
            takefocus=1,
            cursor="hand2",
        )
        self._canvas.pack(side="left")
        self._label = ttk.Label(self, text=text)
        self._label.pack(side="left", padx=(8, 0))
        for widget in (self, self._canvas, self._label):
            widget.bind("<Button-1>", self._on_click)
        self._canvas.bind("<space>", self._on_key)
        self._canvas.bind("<Return>", self._on_key)
        self._canvas.bind("<FocusIn>", self._on_focus_in)
        self._canvas.bind("<FocusOut>", self._on_focus_out)
        self._trace_id = variable.trace_add("write", self._on_variable)
        self._draw()

    def _on_click(self, _event=None) -> None:
        self._canvas.focus_set()
        self._toggle()

    def _on_key(self, _event=None) -> str:
        self._toggle()
        return "break"

    def _on_focus_in(self, _event=None) -> None:
        self._focused = True
        self._update_label_color()

    def _on_focus_out(self, _event=None) -> None:
        self._focused = False
        self._update_label_color()

    def _toggle(self) -> None:
        if not self._enabled:
            return
        self._variable.set(not bool(self._variable.get()))
        if self._command is not None:
            self._command()

    def _on_variable(self, *_args) -> None:
        self._draw()

    def _update_label_color(self) -> None:
        if not self._enabled:
            color = DISABLED_TEXT
        elif self._focused:
            color = ACCENT
        else:
            color = TEXT
        self._label.configure(foreground=color)

    def _make_switch_image(self, checked: bool, enabled: bool) -> ImageTk.PhotoImage:
        scale = self._scale
        width = round(38 * scale)
        height = round(22 * scale)
        supersample = 4
        image = Image.new(
            "RGBA",
            (width * supersample, height * supersample),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(image)

        def s(value: float) -> int:
            return round(value * scale * supersample)

        if not enabled:
            track_color = DISABLED_TRACK
            knob_color = KNOB_DISABLED
        else:
            track_color = ACCENT if checked else OFF_TRACK
            knob_color = KNOB
        draw.rounded_rectangle(
            (s(2), s(3), s(36), s(19)),
            radius=s(8),
            fill=track_color,
        )
        knob_center = 28 if checked else 10
        draw.ellipse(
            (s(knob_center - 6), s(5), s(knob_center + 6), s(17)),
            fill=knob_color,
        )
        image = image.resize((width, height), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(image)

    def _draw(self) -> None:
        checked = bool(self._variable.get())
        key = (checked, self._enabled)
        photo = self._images.get(key)
        if photo is None:
            photo = self._make_switch_image(checked, self._enabled)
            self._images[key] = photo
        self._current_image = photo
        self._canvas.delete("all")
        self._canvas.create_image(0, 0, anchor="nw", image=photo)

    def state(self, states=None):
        if states is None:
            return () if self._enabled else ("disabled",)
        disabled = "disabled" in states
        self._enabled = not disabled
        self._update_label_color()
        self._canvas.configure(cursor="arrow" if disabled else "hand2")
        self._draw()
        return self

    def destroy(self) -> None:
        try:
            self._variable.trace_remove("write", self._trace_id)
        except tk.TclError:
            pass
        super().destroy()


class RoundedButton(tk.Canvas):
    """带抗锯齿圆角背景的深色按钮。"""

    def __init__(self, parent, *, text: str, command=None, **kwargs) -> None:
        self._text = text
        self._command = command
        self._disabled = False
        self._hover = False
        self._pressed = False
        self._focused = False
        self._images: dict[tuple[str, bool], ImageTk.PhotoImage] = {}
        self._last_size = (0, 0)
        self._current_image: ImageTk.PhotoImage | None = None
        self._render_job: str | None = None
        self._scale = max(1.0, parent.winfo_fpixels("1i") / 96.0)
        defaults = {
            "width": round(140 * self._scale),
            "height": round(34 * self._scale),
            "highlightthickness": 0,
            "bd": 0,
            "bg": PANEL,
            "takefocus": 1,
            "cursor": "hand2",
        }
        defaults.update(kwargs)
        super().__init__(parent, **defaults)
        self.bind("<Configure>", self._on_configure, add="+")
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self.bind("<FocusIn>", self._on_focus_in, add="+")
        self.bind("<FocusOut>", self._on_focus_out, add="+")
        self.bind("<space>", self._on_key, add="+")
        self.bind("<Return>", self._on_key, add="+")
        self._queue_render()

    def cget(self, key: str):
        if key == "text":
            return self._text
        return super().cget(key)

    def configure(self, cnf=None, **kw):
        if cnf is None and not kw:
            return super().configure()
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
        if "text" in kw:
            self._text = str(kw.pop("text"))
        result = super().configure(**kw) if kw else None
        self._queue_render()
        return result

    config = configure

    def state(self, states=None):
        if states is None:
            return ("disabled",) if self._disabled else ()
        self._disabled = "disabled" in states
        super().configure(cursor="arrow" if self._disabled else "hand2")
        self._queue_render()
        return self

    def invoke(self) -> None:
        if not self._disabled and self._command is not None:
            self._command()

    def _queue_render(self) -> None:
        if self._render_job is None:
            self._render_job = self.after_idle(self._render)

    def _on_configure(self, _event=None) -> None:
        self._queue_render()

    def _on_enter(self, _event=None) -> None:
        if not self._disabled:
            self._hover = True
            self._queue_render()

    def _on_leave(self, _event=None) -> None:
        self._hover = False
        self._pressed = False
        self._queue_render()

    def _on_press(self, _event=None) -> None:
        if not self._disabled:
            self.focus_set()
            self._pressed = True
            self._queue_render()

    def _on_release(self, event=None) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._queue_render()
        if (
            was_pressed
            and not self._disabled
            and event is not None
            and 0 <= event.x < self.winfo_width()
            and 0 <= event.y < self.winfo_height()
        ):
            self.invoke()

    def _on_key(self, _event=None) -> str:
        self.invoke()
        return "break"

    def _on_focus_in(self, _event=None) -> None:
        self._focused = True
        self._queue_render()

    def _on_focus_out(self, _event=None) -> None:
        self._focused = False
        self._queue_render()

    def _render(self) -> None:
        self._render_job = None
        width = self.winfo_width()
        height = self.winfo_height()
        if width < 2 or height < 2:
            return
        if (width, height) != self._last_size:
            self._images.clear()
            self._last_size = (width, height)
        if self._disabled:
            kind = "disabled"
        elif self._pressed:
            kind = "pressed"
        elif self._hover:
            kind = "hover"
        else:
            kind = "normal"
        key = (kind, self._focused)
        photo = self._images.get(key)
        if photo is None:
            photo = self._make_button_image(width, height, kind, self._focused)
            self._images[key] = photo
        self._current_image = photo
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=photo)
        self.create_text(
            width / 2,
            height / 2,
            text=self._text,
            fill=DISABLED_TEXT if self._disabled else TEXT,
            font=("Microsoft YaHei UI", 9),
            anchor="center",
        )

    def _make_button_image(
        self, width: int, height: int, kind: str, focused: bool
    ) -> ImageTk.PhotoImage:
        if kind == "disabled":
            fill = DISABLED_BG
        elif kind == "pressed":
            fill = BUTTON_PRESSED
        elif kind == "hover":
            fill = BUTTON_HOVER
        else:
            fill = BUTTON_BG
        outline = ACCENT if focused else BORDER
        supersample = 4
        image = Image.new(
            "RGBA",
            (width * supersample, height * supersample),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(image)
        radius = max(
            1,
            round(min(8 * self._scale, height / 2) * supersample),
        )
        draw.rounded_rectangle(
            (0, 0, width * supersample - 1, height * supersample - 1),
            radius=radius,
            fill=fill,
            outline=outline,
            width=supersample,
        )
        image = image.resize((width, height), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(image)


__all__ = [
    "ACCENT",
    "ACCENT_HOVER",
    "BG",
    "BORDER",
    "DANGER",
    "LINK",
    "MUTED",
    "PANEL",
    "SECONDARY",
    "TEXT",
    "RoundedButton",
    "ToggleSwitch",
    "WARNING",
    "apply_theme",
    "enable_dark_titlebar",
]
