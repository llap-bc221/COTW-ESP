from __future__ import annotations

import math
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import asdict
from datetime import datetime
from tkinter import ttk

REPOSITORY_URL = "https://github.com/llap-bc221/COTW-ESP"

from cotw.calibration_cache import (
    CalibrationCache,
    CalibrationCacheError,
    load_calibration_cache,
    save_calibration_cache,
)
from cotw.config import (
    ALPHA_STEP,
    APP_AUTHOR,
    APP_NAME,
    APP_VERSION,
    BUILTIN_GAME_VERSION,
    BUILTIN_ARCHIVES_VERSION,
    CALIBRATION_PATH,
    FRAME_RATE_OPTIONS,
    GAME_EXE,
    LABEL_MERGE_DISTANCE_BOUNDS,
    MERGE_THRESHOLD_LEVEL_BOUNDS,
    MARKER_STYLES,
    NAME_TABLE_PATH,
    OPACITY_FLOOR,
    RENDER_DISTANCE_BOUNDS,
    SCALE_MAX_BOUNDS,
    SCALE_MIN_BOUNDS,
    Config,
)
from cotw.game_data import GameDataError, extract_localization, read_game_version
from cotw.names import (
    REFERENCE_NAME_TABLE_PATH,
    NameTableError,
    activate_name_table,
    active_name_table,
    build_name_table,
    load_name_table,
    load_startup_name_table,
    merge_reference_keys,
    save_name_table,
)
from cotw.offsets import CalibrationError, NeedsCalibration, calibrate
from cotw.overlay import OverlayWindow
from cotw.reader import (
    ReadRequirements,
    Snapshot,
    read_snapshot_with_fallback,
    reset_frame_cache,
)
from cotw.win32 import (
    ProcessMemory,
    ReadError,
    WindowRect,
    client_rect_screen,
    enable_dpi_awareness,
    find_game_window,
    find_process,
    foreground_pid,
    is_fullscreen_window,
    key_down,
    process_alive,
    window_belongs_to_process,
    end_high_resolution_timers,
    start_high_resolution_timers,
)

SNAPSHOT_MAX_AGE_SECONDS = 0.5
SYSTEM_POLL_INTERVAL = 2.0
HOTKEY_POLL_INTERVAL = 0.1
CONFIG_SYNC_INTERVAL = 0.1
UI_POLL_INTERVAL_MS = 8
WINDOW_TRACK_INTERVAL_MS = 250


def version_bundle_matches(
    current_version: str,
    current_archives: str,
    other_version: str,
    other_archives: str,
) -> bool:
    if not current_version or current_version != other_version:
        return False
    if current_archives and current_archives != other_archives:
        return False
    return True


def snapshot_is_fresh(
    received_at: float | None,
    now: float,
    max_age: float = SNAPSHOT_MAX_AGE_SECONDS,
) -> bool:
    """Return whether the latest received snapshot may still be displayed."""
    return received_at is not None and 0.0 <= now - received_at <= max_age


def _read_requirements(config: Config) -> ReadRequirements:
    show_labels = config.show_labels
    group_labels = show_labels and config.group_targets
    grade_visible = config.show_grade and (show_labels or config.show_markers)
    names_visible = show_labels and config.show_names
    class_visible = show_labels and config.show_class
    health_visible = show_labels and config.show_health
    return ReadRequirements(
        species=(
            (not config.show_birds)
            or names_visible
            or class_visible
            or grade_visible
            or group_labels
        ),
        sex=names_visible or grade_visible,
        vitals=(
            health_visible
            or (not config.show_alive)
            or (not config.show_corpses)
            or group_labels
        ),
        stats=grade_visible,
    )


class Engine(threading.Thread):
    """Attach read-only to an already-running game and publish snapshots."""

    def __init__(
        self,
        config: Config,
        status: queue.Queue,
        frames: queue.Queue,
        commands: queue.Queue,
        calibration_cache: CalibrationCache | None = None,
    ) -> None:
        super().__init__(daemon=True, name="cotw-engine")
        self.config = config
        self.status_q = status
        self.frames_q = frames
        self.commands_q = commands
        self.calibration_cache = calibration_cache
        self.cached_offsets = (
            dict(calibration_cache.offsets) if calibration_cache is not None else None
        )
        self.adapted_game_version = (
            calibration_cache.adapted_game_version
            if calibration_cache is not None
            else BUILTIN_GAME_VERSION
        )
        self.adapted_archives_version = (
            calibration_cache.archives_version
            if calibration_cache is not None
            else BUILTIN_ARCHIVES_VERSION
        )
        self.game_version = ""
        self.archives_version = ""
        self.stop_event = threading.Event()
        self.connect_event = threading.Event()
        self.calibrate_event = threading.Event()
        self.pm: ProcessMemory | None = None
        self.offsets: dict | None = None
        self.pid: int | None = None
        self.attached = False
        self.aspect = 16.0 / 9.0
        self._last_status = ""
        self._last_attach_attempt = -10.0
        self._last_known_attempt = -10.0
        self._last_alive_check = -10.0
        self._last_hotkey_poll = -10.0
        self.active = False
        self._reset_cache_on_activate = False
        self._f8_down = False
        self._f9_down = False
        self._animals_seen = False
        self.read_cache: dict = {}

    def _status(self, text: str) -> None:
        if text != self._last_status:
            self._last_status = text
            self.status_q.put(text)

    def request_connect(self) -> None:
        self.connect_event.set()

    def request_calibrate(self) -> None:
        self.calibrate_event.set()

    def set_aspect(self, aspect: float) -> None:
        if math.isfinite(aspect) and aspect > 0.0:
            self.aspect = max(0.25, min(4.0, aspect))

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if active == self.active:
            return
        if active:
            self._reset_cache_on_activate = True
        self.active = active

    def _detach(self) -> None:
        if self.pm is not None:
            self.pm.close()
        self.pm = None
        self.offsets = None
        self.pid = None
        self.game_version = ""
        self.archives_version = ""
        self.attached = False
        self._animals_seen = False
        self._last_alive_check = -10.0
        self.read_cache.clear()
        reset_frame_cache()

    def _attach(self) -> bool:
        pid = find_process(GAME_EXE)
        if pid is None:
            self._status("正在查找游戏…请先从 Steam 启动游戏并进入单人保护区，程序会自动连接。")
            self.attached = False
            return False
        try:
            self.pm = ProcessMemory(pid)
            self.pid = pid
            self.attached = True
            self._status(f"已只读附加到游戏 PID {pid}")
            self._read_game_versions()
            return True
        except (ReadError, OSError) as exc:
            self._status(f"附加失败：{exc}")
            self.attached = False
            return False

    def _read_game_versions(self) -> bool:
        if self.pm is None:
            return False
        try:
            version = read_game_version(self.pm.image_path)
        except (GameDataError, OSError) as exc:
            self.game_version = ""
            self.archives_version = ""
            self._status(f"游戏版本读取失败：{exc}")
            return False
        self.game_version = version.code_final
        self.archives_version = version.archives
        self._status(f"已连接游戏版本 {version.code_final}（PID {self.pid}）")
        return True

    def _poll_hotkeys(self) -> bool:
        f8 = key_down(0x77)
        if f8 and not self._f8_down:
            self.commands_q.put("toggle")
        self._f8_down = f8
        f9 = key_down(0x78)
        if f9 and not self._f9_down:
            self.commands_q.put("quit")
            self._f9_down = f9
            return True
        self._f9_down = f9
        return False

    def run(self) -> None:
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now - self._last_hotkey_poll >= HOTKEY_POLL_INTERVAL:
                self._last_hotkey_poll = now
                if self._poll_hotkeys():
                    break

            if not self.attached:
                if self.connect_event.is_set() or now - self._last_attach_attempt >= 2.0:
                    self.connect_event.clear()
                    self._last_attach_attempt = now
                    if self._attach():
                        self._last_known_attempt = -10.0
                self.stop_event.wait(0.05)
                continue

            if now - self._last_alive_check >= SYSTEM_POLL_INTERVAL:
                self._last_alive_check = now
                if not process_alive(self.pid or 0):
                    self._detach()
                    self._status("游戏已退出，重新进入单人保护区后会自动连接。")
                    continue

            if not self.active:
                self.stop_event.wait(0.05)
                continue
            if self._reset_cache_on_activate:
                self.read_cache.clear()
                reset_frame_cache()
                self._reset_cache_on_activate = False

            if self.calibrate_event.is_set():
                self.calibrate_event.clear()
                self._calibrate_current_version()
                self._last_known_attempt = time.monotonic()

            if self.offsets is None:
                if time.monotonic() - self._last_known_attempt >= 0.5:
                    self._last_known_attempt = time.monotonic()
                    self._try_known_offsets()
                self.stop_event.wait(0.05)
                continue

            started = time.monotonic()
            frame_interval = self.config.frame_interval
            try:
                requirements = _read_requirements(self.config)
                snapshot = read_snapshot_with_fallback(
                    self.pm,
                    self.offsets,
                    max_distance=self.config.max_distance,
                    only_alive=not self.config.show_corpses,
                    show_birds=self.config.show_birds,
                    auto_fov=self.config.fov_auto,
                    manual_fov=self.config.manual_fov,
                    aspect=self.aspect,
                    animal_realtime_limit=self.config.animal_realtime_limit,
                    animal_warm_limit=self.config.animal_warm_limit,
                    bird_realtime_limit=self.config.bird_realtime_limit,
                    bird_warm_limit=self.config.bird_warm_limit,
                    cache=self.read_cache,
                    requirements=requirements,
                )
            except (ReadError, OSError) as exc:
                self._status(f"读取失败：{exc}")
                self._detach()
                continue
            if snapshot is not None:
                self._put_frame(snapshot)
                if snapshot.animals:
                    if not self._animals_seen:
                        self._animals_seen = True
                        self._status(f"已连接 · 只读读取正常 · PID {self.pid}")
                elif not self._animals_seen:
                    self._status("已连接，等待动物进入检测范围…")

            elapsed = time.monotonic() - started
            wait = frame_interval - elapsed
            if wait > 0.0:
                self.stop_event.wait(wait)

    def _try_known_offsets(self) -> None:
        if self.pm is None:
            return
        candidates: list[tuple[dict | None, str, str]] = []
        if (
            self.cached_offsets is not None
            and version_bundle_matches(
                self.game_version,
                self.archives_version,
                self.adapted_game_version,
                self.adapted_archives_version,
            )
        ):
            candidates.append(
                (self.cached_offsets, self.adapted_game_version, self.adapted_archives_version)
            )
        candidates.append((None, BUILTIN_GAME_VERSION, BUILTIN_ARCHIVES_VERSION))
        failure = "尚未校准"
        for base_offsets, adapted_version, adapted_archives in candidates:
            try:
                result = calibrate(self.pm, allow_scan=False, base_offsets=base_offsets)
            except NeedsCalibration as exc:
                failure = str(exc)
                continue
            except (CalibrationError, ReadError, OSError) as exc:
                failure = f"读取失败：{exc}"
                continue
            self.offsets = result.offsets
            self.adapted_game_version = adapted_version
            self.adapted_archives_version = adapted_archives
            if base_offsets is not None:
                self._status(f"已载入校准缓存（适配版本 {adapted_version}）")
            else:
                self._status(result.message)
            return
        self.offsets = None
        self._status(failure)

    def _calibrate_current_version(self) -> None:
        if self.pm is None:
            return
        self._status("正在校准版本并读取名称表，请稍候…")
        try:
            result = calibrate(self.pm, allow_scan=True)
            reference_table = load_name_table(REFERENCE_NAME_TABLE_PATH)
            reference_pairs = {
                name_hash: (record.english, record.chinese)
                for name_hash, record in reference_table.records.items()
            }
            reference_keys = {
                name_hash: record.key
                for name_hash, record in reference_table.records.items()
                if record.key
            }
            localization = extract_localization(self.pm.image_path, reference_pairs)
            generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
            name_table = build_name_table(
                localization.english,
                localization.chinese,
                game_version=localization.game_version.code_final,
                archives_version=localization.game_version.archives,
                source=localization.source,
                generated_at=generated_at,
                keys=reference_keys,
            )
            name_table = merge_reference_keys(name_table, reference_table)
            cache = CalibrationCache(
                adapted_game_version=localization.game_version.code_final,
                archives_version=localization.game_version.archives,
                calibrated_at=generated_at,
                offsets=dict(result.offsets),
            )
            self._save_calibration_outputs(name_table, cache)
        except (
            CalibrationError,
            GameDataError,
            NameTableError,
            CalibrationCacheError,
            ReadError,
            OSError,
        ) as exc:
            self._status(f"校准失败：{exc}")
            return
        self.offsets = result.offsets
        self.cached_offsets = dict(result.offsets)
        self.calibration_cache = cache
        self.adapted_game_version = localization.game_version.code_final
        self.adapted_archives_version = localization.game_version.archives
        self.game_version = localization.game_version.code_final
        self.archives_version = localization.game_version.archives
        self.read_cache.clear()
        reset_frame_cache()
        activate_name_table(name_table)
        self._status(
            f"校准完成：游戏版本 {self.adapted_game_version}，"
            f"名称表 {len(name_table.records)} 条"
        )

    def _save_calibration_outputs(
        self,
        name_table,
        cache: CalibrationCache,
    ) -> None:
        backups: dict[str, bytes | None] = {}
        for path in (NAME_TABLE_PATH, CALIBRATION_PATH):
            if os.path.exists(path):
                with open(path, "rb") as stream:
                    backups[path] = stream.read()
            else:
                backups[path] = None
        try:
            save_name_table(NAME_TABLE_PATH, name_table)
            save_calibration_cache(CALIBRATION_PATH, cache)
        except BaseException:
            for path, data in backups.items():
                try:
                    if data is None:
                        if os.path.exists(path):
                            os.remove(path)
                    else:
                        with open(path, "wb") as stream:
                            stream.write(data)
                except OSError as restore_exc:
                    print(
                        f"恢复旧校准文件失败 {path}：{restore_exc}",
                        file=sys.stderr,
                    )
            raise

    def _put_frame(self, snapshot: Snapshot) -> None:
        try:
            self.frames_q.get_nowait()
        except queue.Empty:
            pass
        try:
            self.frames_q.put_nowait(snapshot)
        except queue.Full:
            pass

    def close(self) -> None:
        self.stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=1.5)
            if self.is_alive():
                print("游戏读取线程未在超时前退出", file=sys.stderr)
        self._detach()


class _CollapsibleSection(ttk.LabelFrame):
    def __init__(
        self,
        parent,
        title: str,
        *,
        expanded: bool,
        summary_var: tk.StringVar | None = None,
    ) -> None:
        super().__init__(parent, padding=(10, 6))
        self._expanded = bool(expanded)
        self.header = ttk.Frame(self)
        self.header.pack(fill="x")
        self.arrow_label = ttk.Label(
            self.header,
            text="▾" if self._expanded else "▸",
            width=2,
            cursor="hand2",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self.arrow_label.pack(side="left")
        self.title_label = ttk.Label(
            self.header,
            text=title,
            cursor="hand2",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self.title_label.pack(side="left")
        self.summary_label = None
        if summary_var is not None:
            self.summary_label = ttk.Label(
                self.header,
                textvariable=summary_var,
                foreground="#667085",
                cursor="hand2",
            )
            self.summary_label.pack(side="left", padx=(10, 0))
        for widget in (
            self.header,
            self.arrow_label,
            self.title_label,
            self.summary_label,
        ):
            if widget is not None:
                widget.bind("<Button-1>", self._on_header_click)
        self.body = ttk.Frame(self)
        if self._expanded:
            self.body.pack(fill="x", pady=(6, 0))

    def _on_header_click(self, _event=None) -> None:
        self.set_expanded(not self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        expanded = bool(expanded)
        if expanded == self._expanded:
            return
        self._expanded = expanded
        self.arrow_label.configure(text="▾" if expanded else "▸")
        if expanded:
            self.body.pack(fill="x", pady=(6, 0))
        else:
            self.body.pack_forget()


class App:
    def __init__(self) -> None:
        enable_dpi_awareness()
        self.config = Config.load()
        try:
            name_table, warning = load_startup_name_table()
            activate_name_table(name_table)
            if warning:
                print(warning, file=sys.stderr)
        except (OSError, NameTableError) as exc:
            print(f"名称表读取失败：{exc}", file=sys.stderr)
        calibration_cache = None
        try:
            calibration_cache = load_calibration_cache(CALIBRATION_PATH)
        except (CalibrationCacheError, OSError) as exc:
            print(f"校准缓存读取失败，将使用内置偏移：{exc}", file=sys.stderr)
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        self._topmost_applied = bool(self.config.window_topmost)
        self.root.attributes("-topmost", self._topmost_applied)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._timer_active = start_high_resolution_timers()

        self.status_q: queue.Queue[str] = queue.Queue()
        self.frames_q: queue.Queue[Snapshot] = queue.Queue(maxsize=1)
        self.commands_q: queue.Queue[str] = queue.Queue()
        self.engine = Engine(
            self.config,
            self.status_q,
            self.frames_q,
            self.commands_q,
            calibration_cache=calibration_cache,
        )
        self.overlay = OverlayWindow()
        self.snapshot: Snapshot | None = None
        self._snapshot_at: float | None = None
        self.esp_enabled = True
        self.game_pid: int | None = None
        self._game_hwnd: int | None = None
        self._last_window_search = -10.0
        self.game_focused = False
        self.last_rect: WindowRect | None = None
        self._fullscreen_key: tuple[int, WindowRect] | None = None
        self._fullscreen_visible = False
        self._closing = False
        self._next_draw = 0.0
        self._last_config_sync = -10.0
        self._last_draw_error = ""
        self._saved_config = asdict(self.config)
        self._config_save_job: str | None = None

        self._build_ui()
        self.root.update_idletasks()
        width = max(560, self.root.winfo_reqwidth() + 16)
        height = min(760, max(620, self.root.winfo_screenheight() - 120))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(520, 520)
        self._set_manual_fov_state()
        self._refresh_version_ui()
        self.engine.start()
        self.root.after(UI_POLL_INTERVAL_MS, self._poll)
        self.root.after(250, self._track_window)

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root)
        container.pack(fill="both", expand=True)
        self._ui_canvas = tk.Canvas(container, highlightthickness=0, width=540, height=640)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=self._ui_canvas.yview)
        self._ui_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self._ui_canvas.pack(side="left", fill="both", expand=True)
        outer = ttk.Frame(self._ui_canvas, padding=(14, 10, 14, 10))
        self._ui_window = self._ui_canvas.create_window((0, 0), window=outer, anchor="nw")
        outer.bind(
            "<Configure>",
            lambda _event: self._ui_canvas.configure(scrollregion=self._ui_canvas.bbox("all")),
        )
        self._ui_canvas.bind(
            "<Configure>",
            lambda event: self._ui_canvas.itemconfigure(self._ui_window, width=event.width),
        )
        self.root.bind_all("<MouseWheel>", self._on_ui_mousewheel)

        header = ttk.Frame(outer)
        header.pack(fill="x")
        ttk.Label(header, text=APP_NAME, font=("Microsoft YaHei UI", 16, "bold")).pack(side="left")
        ttk.Label(header, text=f"v{APP_VERSION}", foreground="#667085").pack(
            side="left", padx=(8, 0), pady=(8, 0)
        )
        ttk.Label(
            outer,
            text="实时视野 · 中文物种 · 奖杯等级着色",
            foreground="#667085",
        ).pack(anchor="w", pady=(0, 6))

        status_box = ttk.LabelFrame(outer, text="状态", padding=(10, 5))
        status_box.pack(fill="x")
        self.status_var = tk.StringVar(value="正在查找游戏…")
        self.count_var = tk.StringVar(value="动物：0")
        ttk.Label(status_box, textvariable=self.status_var, wraplength=415, justify="left").pack(anchor="w")
        ttk.Label(status_box, textvariable=self.count_var).pack(anchor="w", pady=(3, 0))
        version_row = ttk.Frame(status_box)
        version_row.pack(fill="x", pady=(3, 0))
        self.version_row = version_row
        self.version_var = tk.StringVar(value="当前游戏版本：未知")
        self.name_table_var = tk.StringVar(value="名称表版本：未校准")
        self.archives_var = tk.StringVar(
            value=f"archives 版本：当前 未知 / ESP适配 {BUILTIN_ARCHIVES_VERSION} / 名称表 未知"
        )
        self.version_label = ttk.Label(
            version_row, textvariable=self.version_var, foreground="#475467"
        )
        self.version_label.pack(side="left")
        self.name_table_label = ttk.Label(
            version_row, textvariable=self.name_table_var, foreground="#475467"
        )
        self.name_table_label.pack(side="right")
        self.archives_label = ttk.Label(
            status_box, textvariable=self.archives_var, foreground="#475467"
        )
        self.archives_label.pack(anchor="w", pady=(2, 0))
        self.fullscreen_var = tk.StringVar(value="")
        self.fullscreen_label = ttk.Label(
            status_box,
            textvariable=self.fullscreen_var,
            foreground="#B42318",
            font=("Microsoft YaHei UI", 10, "bold"),
            wraplength=415,
            justify="left",
        )

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(6, 6))
        ttk.Button(buttons, text="重新连接游戏（只读）", command=self.engine.request_connect).pack(
            side="left", expand=True, fill="x", padx=(0, 4)
        )
        self.calibrate_button = ttk.Button(
            buttons,
            text=f"校准当前版本（{self.engine.adapted_game_version}）",
            command=self.engine.request_calibrate,
        )
        self.calibrate_button.pack(side="left", expand=True, fill="x", padx=(4, 0))

        self.display_section = _CollapsibleSection(outer, "显示内容", expanded=True)
        self.display_section.pack(fill="x")
        display = self.display_section.body
        self.show_names = tk.BooleanVar(value=self.config.show_names)
        self.show_class = tk.BooleanVar(value=self.config.show_class)
        self.show_grade = tk.BooleanVar(value=self.config.show_grade)
        self.show_distance = tk.BooleanVar(value=self.config.show_distance)
        self.show_health = tk.BooleanVar(value=self.config.show_health)
        self.show_birds = tk.BooleanVar(value=self.config.show_birds)
        self.show_alive = tk.BooleanVar(value=self.config.show_alive)
        self.show_corpses = tk.BooleanVar(value=self.config.show_corpses)
        self.show_labels = tk.BooleanVar(value=self.config.show_labels)
        self.show_markers = tk.BooleanVar(value=self.config.show_markers)
        self.group_targets = tk.BooleanVar(value=self.config.group_targets)

        def add_checkbox(parent, row, column, variable, text, command=None):
            checkbox = ttk.Checkbutton(
                parent, text=text, variable=variable, command=command
            )
            checkbox.grid(
                row=row, column=column, sticky="w", padx=(0, 8), pady=(1, 0)
            )
            return checkbox

        def add_group_label(text, row, rowspan=1):
            label = ttk.Label(display, text=text, foreground="#667085")
            label.grid(
                row=row,
                column=0,
                rowspan=rowspan,
                sticky="nw",
                padx=(0, 10),
                pady=(4, 0),
            )
            return label

        for column in (1, 2, 3):
            display.columnconfigure(column, weight=1)

        add_group_label("显示元素", 0)
        add_checkbox(display, 0, 1, self.show_labels, "显示标签")
        add_checkbox(display, 0, 2, self.show_markers, "显示定位框")

        add_group_label("标签内容", 1, rowspan=2)
        add_checkbox(display, 1, 1, self.show_class, "显示动物狩猎等级")
        add_checkbox(display, 1, 2, self.show_names, "名称与性别")
        add_checkbox(display, 1, 3, self.show_grade, "按奖杯等级着色")
        add_checkbox(display, 2, 1, self.show_distance, "距离")
        add_checkbox(display, 2, 2, self.show_health, "血量")

        add_group_label("显示对象", 3)
        add_checkbox(display, 3, 1, self.show_alive, "显示活体")
        add_checkbox(display, 3, 2, self.show_corpses, "显示尸体")
        self.show_birds_check = add_checkbox(
            display,
            3,
            3,
            self.show_birds,
            "显示鸟类",
            command=self._on_birds_toggle,
        )

        add_group_label("合并", 4)
        self.group_targets_check = add_checkbox(
            display,
            4,
            1,
            self.group_targets,
            "合并目标",
            command=self._on_group_targets_toggle,
        )
        slider_row = ttk.Frame(display)
        slider_row.grid(
            row=5, column=1, columnspan=3, sticky="ew", pady=(4, 0)
        )
        slider_row.columnconfigure(1, weight=1)
        ttk.Label(slider_row, text="合并阈值").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.merge_threshold_level_var = tk.DoubleVar(
            value=self.config.merge_threshold_level
        )
        self.merge_threshold_level_scale = self._bind_step_scale(
            ttk.Scale(
                slider_row,
                from_=MERGE_THRESHOLD_LEVEL_BOUNDS[0],
                to=MERGE_THRESHOLD_LEVEL_BOUNDS[1],
                variable=self.merge_threshold_level_var,
                command=self._on_merge_threshold_level,
            ),
            1.0,
        )
        self.merge_threshold_level_scale.grid(row=0, column=1, sticky="ew")
        self.merge_threshold_level_label = ttk.Label(
            slider_row,
            text=f"{self.config.merge_threshold_level}档",
            width=5,
            anchor="e",
        )
        self.merge_threshold_level_label.grid(
            row=0, column=2, sticky="e", padx=(8, 0)
        )
        ttk.Label(slider_row, text="范围内时不合并").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(4, 0)
        )
        self.label_merge_distance_var = tk.DoubleVar(
            value=self.config.label_merge_distance
        )
        self.label_merge_distance_scale = self._bind_step_scale(
            ttk.Scale(
                slider_row,
                from_=LABEL_MERGE_DISTANCE_BOUNDS[0],
                to=LABEL_MERGE_DISTANCE_BOUNDS[1],
                variable=self.label_merge_distance_var,
                command=self._on_label_merge_distance,
            ),
            1.0,
        )
        self.label_merge_distance_scale.grid(
            row=1, column=1, sticky="ew", pady=(4, 0)
        )
        self.label_merge_distance_label = ttk.Label(
            slider_row,
            text=f"{self.config.label_merge_distance}m",
            width=5,
            anchor="e",
        )
        self.label_merge_distance_label.grid(
            row=1, column=2, sticky="e", padx=(8, 0), pady=(4, 0)
        )
        if not self.group_targets.get():
            self.merge_threshold_level_scale.state(["disabled"])
            self.label_merge_distance_scale.state(["disabled"])

        self.performance_summary_var = tk.StringVar()
        self.performance_section = _CollapsibleSection(
            outer,
            "性能与读取",
            expanded=False,
            summary_var=self.performance_summary_var,
        )
        self.performance_section.pack(fill="x", pady=(8, 0))
        counts = self.performance_section.body
        counts.columnconfigure(2, weight=1)
        ttk.Label(counts, text="刷新帧率").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.fps_var = tk.StringVar(value=f"{self.config.target_fps} FPS")
        fps_combo = ttk.Combobox(
            counts,
            textvariable=self.fps_var,
            values=[f"{rate} FPS" for rate in FRAME_RATE_OPTIONS],
            state="readonly",
            width=8,
        )
        fps_combo.bind("<MouseWheel>", self._on_combobox_mousewheel)
        fps_combo.grid(row=0, column=1, sticky="w")
        self.animal_realtime_var = tk.DoubleVar(value=self.config.animal_realtime_limit)
        self.animal_realtime_label = ttk.Label(counts, text=f"{self.config.animal_realtime_limit}", width=4, anchor="e")
        ttk.Label(counts, text="动物实时组").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(4, 0))
        self.animal_realtime_scale = self._bind_step_scale(
            ttk.Scale(
                counts, from_=1, to=50, variable=self.animal_realtime_var,
                command=lambda value: self._on_limit_scale(self.animal_realtime_label, value),
            ),
            1.0,
        )
        self.animal_realtime_scale.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.animal_realtime_label.grid(row=1, column=3, sticky="e", padx=(8, 0), pady=(4, 0))
        self.animal_warm_var = tk.DoubleVar(value=self.config.animal_warm_limit)
        self.animal_warm_label = ttk.Label(counts, text=f"{self.config.animal_warm_limit}", width=4, anchor="e")
        ttk.Label(counts, text="动物非实时").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=(4, 0))
        self.animal_warm_scale = self._bind_step_scale(
            ttk.Scale(
                counts, from_=1, to=100, variable=self.animal_warm_var,
                command=lambda value: self._on_limit_scale(self.animal_warm_label, value),
            ),
            1.0,
        )
        self.animal_warm_scale.grid(row=2, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.animal_warm_label.grid(row=2, column=3, sticky="e", padx=(8, 0), pady=(4, 0))
        self.bird_check = ttk.Checkbutton(
            counts,
            text="显示鸟类",
            variable=self.show_birds,
            command=self._on_birds_toggle,
        )
        self.bird_check.grid(
            row=3, column=0, sticky="w", padx=(0, 8), pady=(4, 0)
        )
        ttk.Label(counts, text="鸟类实时组").grid(row=3, column=1, sticky="w", padx=(0, 8), pady=(4, 0))
        self.bird_realtime_var = tk.DoubleVar(value=self.config.bird_realtime_limit)
        self.bird_realtime_label = ttk.Label(counts, text=f"{self.config.bird_realtime_limit}", width=4, anchor="e")
        self.bird_realtime_scale = self._bind_step_scale(
            ttk.Scale(
                counts, from_=1, to=50, variable=self.bird_realtime_var,
                command=lambda value: self._on_limit_scale(self.bird_realtime_label, value),
            ),
            1.0,
        )
        self.bird_realtime_scale.grid(row=3, column=2, sticky="ew", pady=(4, 0))
        self.bird_realtime_label.grid(row=3, column=3, sticky="e", padx=(8, 0), pady=(4, 0))
        self.bird_warm_var = tk.DoubleVar(value=self.config.bird_warm_limit)
        self.bird_warm_label = ttk.Label(counts, text=f"{self.config.bird_warm_limit}", width=4, anchor="e")
        ttk.Label(counts, text="鸟类非实时").grid(row=4, column=1, sticky="w", padx=(0, 8), pady=(4, 0))
        self.bird_warm_scale = self._bind_step_scale(
            ttk.Scale(
                counts, from_=1, to=100, variable=self.bird_warm_var,
                command=lambda value: self._on_limit_scale(self.bird_warm_label, value),
            ),
            1.0,
        )
        self.bird_warm_scale.grid(row=4, column=2, sticky="ew", pady=(4, 0))
        self.bird_warm_label.grid(row=4, column=3, sticky="e", padx=(8, 0), pady=(4, 0))
        if not self.show_birds.get():
            self.bird_realtime_scale.state(["disabled"])
            self.bird_warm_scale.state(["disabled"])

        self.style_summary_var = tk.StringVar()
        self.style_section = _CollapsibleSection(
            outer,
            "标签样式",
            expanded=False,
            summary_var=self.style_summary_var,
        )
        self.style_section.pack(fill="x", pady=(8, 0))
        appearance = self.style_section.body
        appearance.columnconfigure(1, weight=1)
        ttk.Label(appearance, text="标记形状").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.marker_style_var = tk.StringVar(value=MARKER_STYLES[self.config.marker_style])
        marker_combo = ttk.Combobox(
            appearance,
            textvariable=self.marker_style_var,
            values=list(MARKER_STYLES.values()),
            state="readonly",
            width=8,
        )
        marker_combo.bind("<MouseWheel>", self._on_combobox_mousewheel)
        marker_combo.grid(row=0, column=1, sticky="w")
        ttk.Label(appearance, text="渲染距离").grid(
            row=1, column=0, sticky="w", pady=(6, 0), padx=(0, 8)
        )
        self.max_distance_var = tk.DoubleVar(value=self.config.max_distance)
        self._bind_step_scale(
            ttk.Scale(
                appearance,
                from_=RENDER_DISTANCE_BOUNDS[0],
                to=RENDER_DISTANCE_BOUNDS[1],
                variable=self.max_distance_var,
                command=self._on_max_distance,
            ),
            1.0,
        ).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.max_distance_label = ttk.Label(
            appearance, text=f"{self.config.max_distance:.0f}m", width=6, anchor="e"
        )
        self.max_distance_label.grid(row=1, column=3, sticky="e", pady=(6, 0), padx=(8, 0))
        ttk.Label(appearance, text="未开镜不透明度").grid(
            row=2, column=0, sticky="w", pady=(4, 0), padx=(0, 8)
        )
        self.alpha_unscoped_var = tk.DoubleVar(value=self.config.alpha_unscoped * 100.0)
        self._bind_step_scale(
            ttk.Scale(
                appearance,
                from_=OPACITY_FLOOR * 100.0,
                to=100.0,
                variable=self.alpha_unscoped_var,
                command=self._on_alpha_unscoped,
            ),
            ALPHA_STEP * 100.0,
        ).grid(row=2, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.alpha_unscoped_label = ttk.Label(
            appearance, text=f"{self.config.alpha_unscoped * 100:.0f}%", width=6, anchor="e"
        )
        self.alpha_unscoped_label.grid(row=2, column=3, sticky="e", pady=(4, 0), padx=(8, 0))
        ttk.Label(appearance, text="开镜后不透明度").grid(
            row=3, column=0, sticky="w", pady=(4, 0), padx=(0, 8)
        )
        self.alpha_scoped_var = tk.DoubleVar(value=self.config.alpha_scoped * 100.0)
        self._bind_step_scale(
            ttk.Scale(
                appearance,
                from_=OPACITY_FLOOR * 100.0,
                to=100.0,
                variable=self.alpha_scoped_var,
                command=self._on_alpha_scoped,
            ),
            ALPHA_STEP * 100.0,
        ).grid(row=3, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.alpha_scoped_label = ttk.Label(
            appearance, text=f"{self.config.alpha_scoped * 100:.0f}%", width=6, anchor="e"
        )
        self.alpha_scoped_label.grid(row=3, column=3, sticky="e", pady=(4, 0), padx=(8, 0))
        ttk.Label(appearance, text="最远距离最低不透明度").grid(
            row=4, column=0, sticky="w", pady=(4, 0), padx=(0, 8)
        )
        self.alpha_min_var = tk.DoubleVar(value=self.config.alpha_min_distance * 100.0)
        self._bind_step_scale(
            ttk.Scale(
                appearance,
                from_=OPACITY_FLOOR * 100.0,
                to=100.0,
                variable=self.alpha_min_var,
                command=self._on_alpha_min,
            ),
            ALPHA_STEP * 100.0,
        ).grid(row=4, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.alpha_min_label = ttk.Label(
            appearance, text=f"{self.config.alpha_min_distance * 100:.0f}%", width=6, anchor="e"
        )
        self.alpha_min_label.grid(row=4, column=3, sticky="e", pady=(4, 0), padx=(8, 0))
        ttk.Label(appearance, text="最大缩放（近处）").grid(
            row=5, column=0, sticky="w", pady=(4, 0), padx=(0, 8)
        )
        self.scale_max_var = tk.DoubleVar(value=self.config.scale_max)
        self._bind_step_scale(
            ttk.Scale(
                appearance,
                from_=SCALE_MAX_BOUNDS[0],
                to=SCALE_MAX_BOUNDS[1],
                variable=self.scale_max_var,
                command=self._on_scale_max,
            ),
            0.1,
        ).grid(row=5, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.scale_max_label = ttk.Label(
            appearance, text=f"{self.config.scale_max:.1f}x", width=6, anchor="e"
        )
        self.scale_max_label.grid(row=5, column=3, sticky="e", pady=(4, 0), padx=(8, 0))
        ttk.Label(appearance, text="最小缩放（远处）").grid(
            row=6, column=0, sticky="w", pady=(4, 0), padx=(0, 8)
        )
        self.scale_min_var = tk.DoubleVar(value=self.config.scale_min)
        self._bind_step_scale(
            ttk.Scale(
                appearance,
                from_=SCALE_MIN_BOUNDS[0],
                to=SCALE_MIN_BOUNDS[1],
                variable=self.scale_min_var,
                command=self._on_scale_min,
            ),
            0.1,
        ).grid(row=6, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        self.scale_min_label = ttk.Label(
            appearance, text=f"{self.config.scale_min:.1f}x", width=6, anchor="e"
        )
        self.scale_min_label.grid(row=6, column=3, sticky="e", pady=(4, 0), padx=(8, 0))
        ttk.Label(
            appearance,
            text=(
                "距离越远，标签和定位框越小、越透明（线性）。\n"
                "最远距离使用最小缩放；不透明度取起始值和最低值中较低者。\n"
                "开镜后起始值取上面的开镜不透明度。"
            ),
            foreground="#667085",
            wraplength=500,
            justify="left",
        ).grid(row=7, column=0, columnspan=4, sticky="w", pady=(4, 0))

        self.fov_summary_var = tk.StringVar()
        self.fov_section = _CollapsibleSection(
            outer,
            "视野 FOV",
            expanded=False,
            summary_var=self.fov_summary_var,
        )
        self.fov_section.pack(fill="x", pady=(8, 0))
        fov_box = self.fov_section.body
        fov_box.columnconfigure(1, weight=1)
        self.fov_auto = tk.BooleanVar(value=self.config.fov_auto)
        self.fov_auto_check = ttk.Checkbutton(
            fov_box,
            text="自动读取游戏实时投影（望远镜、枪械瞄具各倍率自适应）",
            variable=self.fov_auto,
            command=self._on_fov_auto,
        )
        self.fov_auto_check.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(fov_box, text="手动垂直 FOV").grid(row=1, column=0, sticky="w", pady=(6, 0), padx=(0, 8))
        self.manual_fov_var = tk.DoubleVar(value=self.config.manual_fov)
        self.manual_fov_scale = self._bind_step_scale(
            ttk.Scale(
                fov_box, from_=20, to=120, variable=self.manual_fov_var,
                command=self._on_manual_fov,
            ),
            1.0,
        )
        self.manual_fov_scale.grid(row=1, column=1, sticky="ew", pady=(6, 0))
        self.manual_fov_label = ttk.Label(fov_box, text=f"{self.config.manual_fov:.0f}°", width=6, anchor="e")
        self.manual_fov_label.grid(row=1, column=2, sticky="e", pady=(6, 0))
        self.fov_status_var = tk.StringVar(value="当前视野：等待游戏画面…")
        ttk.Label(fov_box, textvariable=self.fov_status_var, foreground="#475467").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(5, 0)
        )

        for section in (
            self.display_section,
            self.style_section,
            self.performance_section,
            self.fov_section,
        ):
            section.pack_forget()
        self.display_section.pack(fill="x")
        self.style_section.pack(fill="x", pady=(8, 0))
        self.performance_section.pack(fill="x", pady=(8, 0))
        self.fov_section.pack(fill="x", pady=(8, 0))

        window_options = ttk.Frame(outer)
        window_options.pack(fill="x", pady=(6, 0))
        self.topmost_var = tk.BooleanVar(value=self.config.window_topmost)
        self.topmost_check = ttk.Checkbutton(
            window_options,
            text="设置窗口置顶",
            variable=self.topmost_var,
            command=self._on_topmost,
        )
        self.topmost_check.pack(side="left")
        ttk.Label(window_options, text="默认不置顶，可随时切换", foreground="#667085").pack(side="right")

        bottom = ttk.Frame(outer)
        bottom.pack(fill="x", pady=(8, 0))
        self.toggle_button = ttk.Button(bottom, text="隐藏提示（F8）", command=self.toggle)
        self.toggle_button.pack(side="left", expand=True, fill="x", padx=(0, 4))
        ttk.Button(bottom, text="退出（F9）", command=self.quit).pack(
            side="left", expand=True, fill="x", padx=(4, 0)
        )
        self.footer_var = tk.StringVar(
            value=f"只读内存，不注入游戏 · 提示刷新 {self.config.target_fps} FPS"
        )
        ttk.Label(outer, textvariable=self.footer_var, foreground="#667085").pack(
            anchor="w", pady=(6, 0)
        )
        attribution = ttk.Frame(outer)
        attribution.pack(fill="x", pady=(4, 0))
        ttk.Label(
            attribution,
            text=f"作者：{APP_AUTHOR}",
            foreground="#667085",
        ).pack(anchor="w")
        link_row = ttk.Frame(attribution)
        link_row.pack(anchor="w", pady=(1, 0))
        ttk.Label(
            link_row,
            text="开源地址：",
            foreground="#667085",
        ).pack(side="left")
        self.repository_link_label = ttk.Label(
            link_row,
            text=REPOSITORY_URL.removeprefix("https://"),
            foreground="#175CD3",
            cursor="hand2",
        )
        self.repository_link_label.pack(side="left")
        self.repository_link_label.bind("<Button-1>", self._open_repository)
        self._update_section_summaries()

    def _format_scale_label(self, value: str, spec: str, suffix: str) -> str | None:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            print(f"滑块读数转换失败：{value!r}（{exc}）", file=sys.stderr)
            return None
        if not math.isfinite(number):
            print(f"滑块读数不是有限数值：{value!r}", file=sys.stderr)
            return None
        return f"{number:{spec}}{suffix}"

    def _bind_step_scale(self, scale: ttk.Scale, step: float) -> ttk.Scale:
        scale.bind(
            "<Button-1>",
            lambda event, widget=scale, step=step: self._on_scale_click(
                event, widget, step
            ),
        )
        return scale

    def _on_scale_click(self, event, scale: ttk.Scale, step: float) -> str | None:
        if scale.instate(["disabled"]):
            return "break"
        part = scale.identify(event.x, event.y)
        if "slider" in part:
            return None
        if "trough" not in part:
            return "break"
        low = float(scale.cget("from"))
        high = float(scale.cget("to"))
        current = float(scale.get())
        try:
            slider_x = float(scale.coords(current)[0])
        except (tk.TclError, IndexError, TypeError, ValueError):
            slider_x = scale.winfo_width() / 2.0
        direction = -1.0 if event.x < slider_x else 1.0
        step_text = f"{step:.10f}".rstrip("0").rstrip(".")
        decimals = len(step_text.partition(".")[2])
        value = round(current + direction * step, decimals)
        value = min(high, max(low, value))
        if value != current:
            scale.set(value)
        return "break"

    def _on_alpha_unscoped(self, value: str) -> None:
        self._snap_alpha_percent(
            self.alpha_unscoped_var, self.alpha_unscoped_label, value
        )

    def _on_alpha_scoped(self, value: str) -> None:
        self._snap_alpha_percent(
            self.alpha_scoped_var, self.alpha_scoped_label, value
        )

    def _on_alpha_min(self, value: str) -> None:
        self._snap_alpha_percent(self.alpha_min_var, self.alpha_min_label, value)

    def _snap_alpha_percent(self, variable, label, value: str) -> None:
        try:
            raw = float(value)
        except (TypeError, ValueError) as exc:
            print(f"透明度滑块读数转换失败：{value!r}（{exc}）", file=sys.stderr)
            return
        if not math.isfinite(raw):
            print(f"透明度滑块读数不是有限数值：{value!r}", file=sys.stderr)
            return
        step = ALPHA_STEP * 100.0
        snapped = max(
            OPACITY_FLOOR * 100.0,
            min(100.0, round(raw / step) * step),
        )
        if abs(snapped - raw) > 1e-6:
            variable.set(snapped)
        label.configure(text=f"{snapped:.0f}%")

    def _on_max_distance(self, value: str) -> None:
        text = self._format_scale_label(value, ".0f", "m")
        if text is not None:
            self.max_distance_label.configure(text=text)

    def _on_scale_max(self, value: str) -> None:
        text = self._format_scale_label(value, ".1f", "x")
        if text is not None:
            self.scale_max_label.configure(text=text)

    def _on_scale_min(self, value: str) -> None:
        text = self._format_scale_label(value, ".1f", "x")
        if text is not None:
            self.scale_min_label.configure(text=text)

    def _on_manual_fov(self, value: str) -> None:
        text = self._format_scale_label(value, ".0f", "°")
        if text is not None:
            self.manual_fov_label.configure(text=text)

    def _on_fov_auto(self) -> None:
        self._set_manual_fov_state()

    def _set_manual_fov_state(self) -> None:
        self.manual_fov_scale.state(["disabled"] if self.fov_auto.get() else ["!disabled"])

    def _on_topmost(self) -> None:
        self._apply_topmost()

    def _apply_topmost(self) -> None:
        wanted = bool(self.topmost_var.get())
        if wanted == self._topmost_applied:
            return
        try:
            self.root.attributes("-topmost", wanted)
        except tk.TclError as exc:
            print(f"切换窗口置顶失败：{exc}", file=sys.stderr)
            return
        self._topmost_applied = wanted

    def _sync_config(self) -> None:
        config = self.config
        config.alpha_unscoped = float(self.alpha_unscoped_var.get()) / 100.0
        config.alpha_scoped = float(self.alpha_scoped_var.get()) / 100.0
        config.alpha_min_distance = float(self.alpha_min_var.get()) / 100.0
        config.max_distance = float(self.max_distance_var.get())
        config.scale_max = float(self.scale_max_var.get())
        config.scale_min = float(self.scale_min_var.get())
        config.manual_fov = float(self.manual_fov_var.get())
        config.fov_auto = bool(self.fov_auto.get())
        config.show_names = bool(self.show_names.get())
        config.show_class = bool(self.show_class.get())
        config.show_grade = bool(self.show_grade.get())
        config.show_distance = bool(self.show_distance.get())
        config.show_health = bool(self.show_health.get())
        config.show_birds = bool(self.show_birds.get())
        config.show_alive = bool(self.show_alive.get())
        config.show_corpses = bool(self.show_corpses.get())
        config.marker_style = next(
            (key for key, label in MARKER_STYLES.items() if label == self.marker_style_var.get()),
            "corners",
        )
        config.show_labels = bool(self.show_labels.get())
        config.show_markers = bool(self.show_markers.get())
        config.group_targets = bool(self.group_targets.get())
        config.merge_threshold_level = int(
            round(self.merge_threshold_level_var.get())
        )
        config.label_merge_distance = int(round(self.label_merge_distance_var.get()))
        config.animal_realtime_limit = int(round(self.animal_realtime_var.get()))
        config.animal_warm_limit = int(round(self.animal_warm_var.get()))
        config.bird_realtime_limit = int(round(self.bird_realtime_var.get()))
        config.bird_warm_limit = int(round(self.bird_warm_var.get()))
        config.window_topmost = bool(self.topmost_var.get())
        try:
            config.target_fps = int(self.fps_var.get().split()[0])
        except (IndexError, ValueError) as exc:
            print(f"帧率选项解析失败：{self.fps_var.get()!r}（{exc}）", file=sys.stderr)
        config.clamp()
        self._apply_topmost()
        fps_text = f"{config.target_fps} FPS"
        if self.fps_var.get() != fps_text:
            self.fps_var.set(fps_text)
        footer = f"只读内存，不注入游戏 · 提示刷新 {config.target_fps} FPS"
        if self.footer_var.get() != footer:
            self.footer_var.set(footer)
        self._update_section_summaries()
        snapshot = asdict(config)
        if snapshot != self._saved_config:
            self._saved_config = snapshot
            self._schedule_config_save()

    def _schedule_config_save(self) -> None:
        if self._config_save_job is not None:
            self.root.after_cancel(self._config_save_job)
        self._config_save_job = self.root.after(10_000, self._save_config_after_delay)

    def _save_config_after_delay(self) -> None:
        self._config_save_job = None
        self.config.save()

    def _save_config_now(self) -> None:
        if self._config_save_job is not None:
            self.root.after_cancel(self._config_save_job)
            self._config_save_job = None
        self.config.save()

    def _on_limit_scale(self, label, value: str) -> None:
        text = self._format_scale_label(value, ".0f", "")
        if text is not None:
            label.configure(text=text)

    def _on_label_merge_distance(self, value: str) -> None:
        text = self._format_scale_label(value, ".0f", "m")
        if text is not None:
            self.label_merge_distance_label.configure(text=text)

    def _on_merge_threshold_level(self, value: str) -> None:
        try:
            raw = float(value)
        except (TypeError, ValueError) as exc:
            print(f"合并阈值滑块读数转换失败：{value!r}（{exc}）", file=sys.stderr)
            return
        if not math.isfinite(raw):
            print(f"合并阈值滑块读数不是有限数值：{value!r}", file=sys.stderr)
            return
        low, high = MERGE_THRESHOLD_LEVEL_BOUNDS
        level = min(high, max(low, int(round(raw))))
        if abs(level - raw) > 1e-6:
            self.merge_threshold_level_var.set(level)
        self.merge_threshold_level_label.configure(text=f"{level}档")

    def _on_ui_mousewheel(self, event) -> None:
        if self._ui_canvas.winfo_exists():
            self._ui_canvas.yview_scroll(int(-event.delta / 120), "units")

    def _on_combobox_mousewheel(self, event) -> str:
        self._on_ui_mousewheel(event)
        return "break"

    def _open_repository(self, _event=None) -> str:
        try:
            opened = webbrowser.open(REPOSITORY_URL)
        except (OSError, webbrowser.Error) as exc:
            print(f"打开开源地址失败：{exc}", file=sys.stderr)
            return "break"
        if not opened:
            print("打开开源地址失败：未找到可用浏览器", file=sys.stderr)
        return "break"

    def _on_birds_toggle(self) -> None:
        state = "!disabled" if self.show_birds.get() else "disabled"
        self.bird_realtime_scale.state([state])
        self.bird_warm_scale.state([state])

    def _on_group_targets_toggle(self) -> None:
        state = "!disabled" if self.group_targets.get() else "disabled"
        self.merge_threshold_level_scale.state([state])
        self.label_merge_distance_scale.state([state])

    def _update_section_summaries(self) -> None:
        self.style_summary_var.set(
            f"{self.marker_style_var.get()} · "
            f"{int(round(self.max_distance_var.get()))}m"
        )
        if self.fov_auto.get():
            fov_summary = "自动读取"
        else:
            fov_summary = f"手动 {self.manual_fov_var.get():.0f}°"
        self.fov_summary_var.set(fov_summary)
        self.performance_summary_var.set(
            f"{self.fps_var.get()} · 动物 "
            f"{int(round(self.animal_realtime_var.get()))}/"
            f"{int(round(self.animal_warm_var.get()))} · 鸟类 "
            f"{int(round(self.bird_realtime_var.get()))}/"
            f"{int(round(self.bird_warm_var.get()))}"
        )


    def toggle(self) -> None:
        if self._closing:
            return
        self.esp_enabled = not self.esp_enabled
        self.toggle_button.configure(
            text="隐藏提示（F8）" if self.esp_enabled else "显示提示（F8）"
        )
        if not self.esp_enabled:
            self.overlay.hide()
        else:
            self._next_draw = 0.0
        self._sync_engine_active()

    def _poll(self) -> None:
        if self._closing:
            return
        now = time.monotonic()
        if now - self._last_config_sync >= CONFIG_SYNC_INTERVAL:
            self._last_config_sync = now
            self._sync_config()
        while True:
            try:
                self.status_var.set(self.status_q.get_nowait())
            except queue.Empty:
                break
        while True:
            try:
                self.snapshot = self.frames_q.get_nowait()
                self._snapshot_at = time.monotonic()
            except queue.Empty:
                break
        while True:
            try:
                command = self.commands_q.get_nowait()
            except queue.Empty:
                break
            if command == "toggle":
                self.toggle()
            elif command == "quit":
                self.quit()
                return
        if now >= self._next_draw:
            self._draw()
            after = time.monotonic()
            frame_interval = self.config.frame_interval
            self._next_draw = max(self._next_draw + frame_interval, after + 0.001)
            if self._next_draw < after - frame_interval:
                self._next_draw = after + frame_interval
        if not self._closing:
            self.root.after(UI_POLL_INTERVAL_MS, self._poll)

    def _draw(self) -> None:
        now = time.monotonic()
        snapshot = self.snapshot
        if not snapshot_is_fresh(self._snapshot_at, now):
            self.snapshot = None
            self._snapshot_at = None
            snapshot = None
        if snapshot is None:
            self.count_var.set("动物：0")
            self._set_fov_status("当前视野：等待游戏画面…")
        else:
            self.count_var.set(f"动物：{len(snapshot.animals)}")
            self._update_fov_status(snapshot)
        rect = self.last_rect
        if (
            snapshot is None
            or not self.esp_enabled
            or not self._game_focused()
            or rect is None
            or rect.width < 320
            or rect.height < 200
        ):
            self.overlay.hide()
            return
        try:
            self.overlay.draw(snapshot, self.config, rect)
            self._last_draw_error = ""
        except Exception as exc:
            message = f"绘制提示层失败：{exc}"
            if message != self._last_draw_error:
                self._last_draw_error = message
                print(message, file=sys.stderr)
            self.overlay.hide()
            return

    def _update_fov_status(self, snapshot: Snapshot) -> None:
        if snapshot.proj_x <= 0.0 or snapshot.proj_y <= 0.0:
            text = "当前视野：未读取到有效投影"
        else:
            vertical = math.degrees(2.0 * math.atan(1.0 / snapshot.proj_y))
            horizontal = math.degrees(2.0 * math.atan(1.0 / snapshot.proj_x))
            source = {"live": "实时", "manual": "手动锁定", "fallback": "实时读取失败，回退手动"}.get(
                snapshot.fov_source, snapshot.fov_source or "未知"
            )
            if snapshot.scoped:
                source = f"{source}，开镜纵向投影系数 {snapshot.zoom_ratio:.2f}"
            text = f"当前视野：垂直 {vertical:.1f}° / 水平 {horizontal:.1f}°（{source}）"
        self._set_fov_status(text)

    def _set_fov_status(self, text: str) -> None:
        if self.fov_status_var.get() != text:
            self.fov_status_var.set(text)

    def _game_focused(self) -> bool:
        return self.game_focused

    def _sync_engine_active(self) -> None:
        self.engine.set_active(
            self.esp_enabled and self.game_focused and self.last_rect is not None
        )

    def _track_window(self) -> None:
        if self._closing:
            return
        self._refresh_version_ui()
        if not self.engine.attached:
            self.game_pid = None
            self._game_hwnd = None
            self._last_window_search = -10.0
            self.game_focused = False
            self.last_rect = None
            self._fullscreen_key = None
            self._set_fullscreen_warning(False)
            self.snapshot = None
            self._snapshot_at = None
            self.overlay.hide()
        else:
            pid = self.engine.pid
            self.game_pid = pid
            now = time.monotonic()
            hwnd = self._game_hwnd
            if not window_belongs_to_process(hwnd, pid):
                hwnd = None
                self._game_hwnd = None
            if hwnd is None and now - self._last_window_search >= SYSTEM_POLL_INTERVAL:
                self._last_window_search = now
                hwnd = find_game_window(pid) if pid else None
                self._game_hwnd = hwnd
            rect = client_rect_screen(hwnd) if hwnd else None
            self.game_focused = pid is not None and foreground_pid() == pid
            if rect and rect.width > 0 and rect.height > 0:
                key = (hwnd, rect)
                if key != self._fullscreen_key:
                    self._fullscreen_key = key
                    self._set_fullscreen_warning(is_fullscreen_window(hwnd))
                if rect != self.last_rect:
                    self.last_rect = rect
                    self.engine.set_aspect(rect.width / rect.height)
            else:
                self.last_rect = None
                self._fullscreen_key = None
                self._set_fullscreen_warning(False)
                self.overlay.hide()
        self._sync_engine_active()
        if not self._closing:
            self.root.after(WINDOW_TRACK_INTERVAL_MS, self._track_window)

    def _set_fullscreen_warning(self, fullscreen: bool) -> None:
        text = (
            "当前为全屏模式，投影无法正常显示，请切换为窗口模式。"
            if fullscreen
            else ""
        )
        if self.fullscreen_var.get() != text:
            self.fullscreen_var.set(text)
        if fullscreen and not self._fullscreen_visible:
            self.fullscreen_label.pack(
                anchor="w", pady=(3, 0), before=self.version_row
            )
            self._fullscreen_visible = True
        elif not fullscreen and self._fullscreen_visible:
            self.fullscreen_label.pack_forget()
            self._fullscreen_visible = False

    def _refresh_version_ui(self) -> None:
        current = self.engine.game_version
        current_archives = self.engine.archives_version
        adapted = self.engine.adapted_game_version
        adapted_archives = self.engine.adapted_archives_version
        table = active_name_table()
        table_version = table.game_version if table is not None else ""
        table_archives = table.archives_version if table is not None else ""
        mismatch = bool(
            current
            and (
                not version_bundle_matches(
                    current, current_archives, adapted, adapted_archives
                )
                or not table_version
                or not version_bundle_matches(
                    current, current_archives, table_version, table_archives
                )
            )
        )
        self.version_var.set(
            f"当前游戏版本：{current}（需校准）" if mismatch else f"当前游戏版本：{current or '未知'}"
        )
        self.name_table_var.set(f"名称表版本：{table_version or '未校准'}")
        self.archives_var.set(
            f"archives 版本：当前 {current_archives or '未知'} / "
            f"ESP适配 {adapted_archives or '未知'} / "
            f"名称表 {table_archives or '未知'}"
        )
        button_text = f"校准当前版本（{adapted}）"
        if self.calibrate_button.cget("text") != button_text:
            self.calibrate_button.configure(text=button_text)
        color = "#B54708" if mismatch else "#475467"
        self.version_label.configure(foreground=color)
        self.name_table_label.configure(foreground=color)
        self.archives_label.configure(foreground=color)

    def quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._sync_config()
        self._save_config_now()
        try:
            self.overlay.close()
        except Exception as exc:
            print(f"关闭提示层失败：{exc}", file=sys.stderr)
        self.engine.close()
        if self._timer_active:
            end_high_resolution_timers()
            self._timer_active = False
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def probe_mode() -> int:
    enable_dpi_awareness()
    try:
        name_table, warning = load_startup_name_table()
        activate_name_table(name_table)
        if warning:
            print(warning)
    except (OSError, NameTableError) as exc:
        print(f"名称表读取失败：{exc}")
    pid = find_process(GAME_EXE)
    if pid is None:
        print("未找到 theHunterCotW_F.exe，请先手动启动游戏并进入单人保护区。")
        return 2
    try:
        with ProcessMemory(pid) as pm:
            print(f"PID: {pid}")
            print(f"EXE: {pm.image_path}")
            print(f"模块基址: {pm.base:#x}")
            try:
                version = read_game_version(pm.image_path)
                print(f"游戏版本: {version.code_final} / archives {version.archives}")
            except GameDataError as exc:
                print(f"游戏版本读取失败: {exc}")
            print("只读附加成功；下面只做已知偏移校验，不做自动扫描。")
            result = calibrate(pm, allow_scan=False)
            print(f"校准: {result.message}")
            print(
                f"world={result.offsets['world_rva']:#x} "
                f"camera={result.offsets['camera_rva']:#x} "
                f"viewproj={result.offsets['viewproj_rva']:#x} "
                f"layout={result.offsets['matrix_layout']}"
            )
            snapshot = read_snapshot_with_fallback(
                pm, result.offsets, 800.0, False, True, auto_fov=True, manual_fov=60.0
            )
            if snapshot is None:
                print("读取快照失败。")
                return 3
            print(
                f"动物数: {len(snapshot.animals)}  "
                f"投影={snapshot.fov_source} kx={snapshot.proj_x:.4f} ky={snapshot.proj_y:.4f} "
                f"开镜={snapshot.scoped} 纵向投影系数={snapshot.zoom_ratio:.2f}"
            )
            for animal in snapshot.animals[:10]:
                print(
                    f"  {animal.label} {animal.grade} {animal.distance:.1f}m "
                    f"重量={animal.weight_kg} 评分={animal.trophy_score}"
                )
            return 0
    except (ReadError, OSError, CalibrationError) as exc:
        print(f"失败: {exc}")
        return 1


def main() -> int:
    if os.name != "nt":
        print("本程序仅支持 Windows。")
        return 1
    if "--probe" in sys.argv:
        return probe_mode()
    app = App()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
