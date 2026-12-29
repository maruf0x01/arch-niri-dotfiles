#!/usr/bin/env python3
"""Waydroid gesture bridge for Niri (v3.3 - final).

While a fullscreen Waydroid window is focused, laptop input becomes Android touch:

  * touchpad 2-finger swipe        -> map pan   (virtual single finger, cursor does NOT move)
  * touchpad 2-finger pinch        -> zoom      (virtual two fingers, cursor does NOT move)
  * Ctrl + touchpad 2-finger swipe -> zoom      (up = in, down = out)
  * Ctrl + mouse wheel             -> zoom

Architecture
------------
  1. The physical touchpad is grabbed while Waydroid is active and 1/3+-finger input is forwarded
     through a virtual clone ("Waydroid-Touchpad-Passthrough"), keeping cursor motion, clicks,
     1-finger taps, click-and-drag, and 3/4-finger compositor gestures native.
  2. Two-finger gestures are intercepted and converted into virtual touchscreen gestures
     ("Waydroid-Touch-Zoom"). Aborted 2-finger touches are swallowed so libinput never turns
     them into phantom taps or random building clicks inside Clash of Clans.
  3. Pan separates ACTION_DOWN, ACTION_MOVE, and ACTION_UP across distinct 60Hz frames, applies
     directional lead offset + Frame-1 touchSlop pre-compensation, and tracks fingers at 144Hz
     with exponential smoothing so panning has zero initial jerk and no mid-swipe edge re-grips.
  4. Top-bar (`dms:bar` / Waybar) awareness syncs `libinput debug-events` to Niri's touchpad
     `accel-speed` and preserves bar hover across repeated workspace/window swipes.
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import fcntl
import glob
import json
import logging
import math
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

import evdev
from evdev import AbsInfo, UInput, ecodes as e

log = logging.getLogger("waydroid-gestures")

TOUCH_MAX = 10000          # virtual touchscreen coordinate range: 0..TOUCH_MAX
MT_TOOL_PALM = 2           # ABS_MT_TOOL_TYPE value for a palm contact
CLONE_NAME = "Waydroid-Touchpad-Passthrough"


# ===================== Configuration =====================
@dataclasses.dataclass(frozen=True)
class Config:
    # --- Virtual touch geometry ---
    center_x: int = 5000
    center_y: int = 5000
    base_pinch_dx: float = 2200.0
    min_pinch_dx: float = 350.0
    max_pinch_dx: float = 4650.0

    # --- Activation & top-bar (dms:bar) safety ---
    require_fullscreen: bool = True   # only active when Waydroid is focused AND fullscreen
    focus_settle_sec: float = 0.30    # no 2-finger capture right after a focus switch
    bar_enter_px: float = 56.0        # top-bar zone height: 2-finger gestures pass through natively
    bar_exit_px: float = 72.0
    bar_snap_window: float = 0.35     # scroll -> workspace-switch detection window

    # --- Touchpad capture ---
    touchpad_capture: bool = True     # False = never grab the touchpad (only Ctrl+wheel zoom)
    two_finger_tap: bool = False      # False = swallow 2-finger taps in-game (prevents CoC building clicks)

    # --- 2-finger pan (virtual single finger) ---
    pan_gain: float = 1.5             # 1.0 = swipe over the full pad width -> one screen width
    pan_invert: bool = False          # False: map follows your fingers
    pan_start: str = "center"         # "center" = screen centre (safe from CoC troop bar), "cursor" = under cursor
    pan_lead_offset: float = 1600.0   # shift center pan start opposite swipe dir for ~6300-unit runway
    pan_edge_margin: float = 320.0    # lift & re-grip when the virtual finger gets this close to an edge
    pan_down_hold_sec: float = 0.010  # hold ACTION_DOWN for 1 frame before first MOVE (no Frame-0 coalescing)
    pan_up_hold_sec: float = 0.010    # hold slop-clearing MOVE for 1 frame before ACTION_UP
    pan_slop_kick: float = 150.0      # one-time kick along initial swipe dir to clear touchSlop on Frame 1
    pan_smooth_rate: float = 140.0    # 144Hz exponential smoothing rate (1/s); 0 = unsmoothed
    pan_regrip_gap: float = 0.010     # minimum finger-up -> finger-down gap while re-gripping
    pan_regrip_slop: float = 80.0     # re-grip only after this much travel (virtual units)
    pan_min_drag: float = 240.0       # minimum drag travel before finger-up so Android never sees a tap
    pan_idle_release: float = 20.0    # safety net: release a pan whose fingers rest for this long

    # --- Gesture recognition (physical touchpad distances) ---
    gesture_pan_start_mm: float = 1.0       # centroid travel that starts a pan / Ctrl-swipe
    gesture_pinch_start_mm: float = 2.0     # finger-distance change that starts a pinch
    gesture_decide_timeout: float = 0.5     # 2 resting fingers release any staggered clone touch after this
    gesture_min_finger_ratio: float = 0.22  # both fingers must move (palm / resting thumb guard)
    palm_edge_frac: float = 0.03            # contacts starting this close to the pad's left/right edge are ignored
    tap_guard_sec: float = 0.25             # keep a forwarded finger down this long (prevents phantom taps)
    third_finger_window: float = 0.25       # 3rd finger this soon after a capture -> hand over to the compositor

    # --- Ctrl + 2-finger swipe zoom ---
    swipe_zoom_strength: float = 2.6
    swipe_zoom_deadzone: float = 0.008
    swipe_zoom_invert: bool = False
    swipe_spring_omega: float = 24.0
    swipe_start_in_dx: float = 1050.0
    swipe_start_out_dx: float = 3950.0
    swipe_edge_margin: float = 140.0
    swipe_idle_release: float = 4.0

    # --- Ctrl + mouse wheel zoom ---
    wheel_require_ctrl: bool = True
    wheel_zoom_gain: float = 0.24     # ~27% zoom per notch
    wheel_invert: bool = False
    wheel_spring_omega: float = 24.0
    wheel_idle_timeout: float = 0.38
    wheel_hard_idle: float = 1.0
    wheel_max_notches: float = 3.0
    wheel_start_in_dx: float = 1500.0
    wheel_start_out_dx: float = 3500.0
    wheel_edge_margin: float = 160.0

    # --- Touchpad pinch zoom ---
    pinch_spring_omega: float = 28.0
    pinch_idle_release: float = 5.0
    pinch_start_in_dx: float = 1050.0
    pinch_start_out_dx: float = 3950.0
    pinch_edge_margin: float = 140.0

    # --- Engine ---
    tick_hz: float = 144.0
    zoom_edge_slack: float = 30.0     # distance from the pinch limit that triggers a re-anchor
    restart_gap_sec: float = 0.008    # finger-up -> finger-down gap on zoom re-anchor
    grab_release_delay: float = 0.25  # mouse: max wait for held buttons before un-grabbing
    mouse_cache_ttl: float = 5.0

    def validate(self) -> None:
        if self.pan_start not in ("cursor", "center"):
            raise ValueError("pan_start must be 'cursor' or 'center'")
        if self.tick_hz <= 0 or self.pan_gain <= 0:
            raise ValueError("tick_hz and pan_gain must be > 0")
        for name in ("swipe_spring_omega", "wheel_spring_omega", "pinch_spring_omega"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be > 0")
        if not (0 < self.min_pinch_dx < self.base_pinch_dx < self.max_pinch_dx <= TOUCH_MAX / 2):
            raise ValueError("need 0 < min_pinch_dx < base_pinch_dx < max_pinch_dx <= 5000")
        if not (0 <= self.pan_edge_margin < TOUCH_MAX / 2 - 500):
            raise ValueError("pan_edge_margin must be in [0, 4500)")
        if self.pan_edge_margin + 2.0 * self.pan_regrip_slop >= TOUCH_MAX * 0.35:
            raise ValueError("pan_edge_margin + 2 * pan_regrip_slop must be < 3500")
        if self.pan_lead_offset < 0 or self.pan_slop_kick < 0 or self.pan_smooth_rate < 0:
            raise ValueError("pan_lead_offset, pan_slop_kick and pan_smooth_rate must be >= 0")
        if self.pan_down_hold_sec < 0 or self.pan_up_hold_sec < 0:
            raise ValueError("pan_down_hold_sec and pan_up_hold_sec must be >= 0")
        if self.gesture_pan_start_mm <= 0 or self.gesture_pinch_start_mm <= 0:
            raise ValueError("gesture start thresholds must be > 0")
        if self.pan_regrip_slop < 0 or self.pan_regrip_gap < 0 or self.tap_guard_sec < 0:
            raise ValueError("pan_regrip_slop, pan_regrip_gap and tap_guard_sec must be >= 0")
        if self.pan_idle_release <= 0 or self.third_finger_window < 0:
            raise ValueError("pan_idle_release must be > 0 and third_finger_window >= 0")


DEFAULT_CONFIG_PATH = os.path.expanduser("~/.config/waydroid-gestures.toml")


def load_config(path: Optional[str] = None) -> Config:
    explicit = path is not None
    path = path or DEFAULT_CONFIG_PATH
    cfg = Config()
    if not os.path.exists(path):
        if explicit:
            raise ValueError(f"config file not found: {path}")
        return cfg
    if tomllib is None:
        log.warning("Python < 3.11: ignoring TOML config %s", path)
        return cfg
    with open(path, "rb") as fh:
        data = tomllib.load(fh)

    known = {f.name for f in dataclasses.fields(Config)}
    changes = {}
    for key, value in data.items():
        if key not in known:
            log.warning("unknown config key %r ignored", key)
            continue
        default = getattr(cfg, key)
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, int):
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif isinstance(default, float):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            if ok:
                value = float(value)
        else:
            ok = isinstance(value, str)
        if not ok:
            raise ValueError(f"config key {key!r} has the wrong type: {value!r}")
        changes[key] = value
    cfg = dataclasses.replace(cfg, **changes)
    cfg.validate()
    log.info("loaded config overrides from %s: %s", path, sorted(changes) or "none")
    return cfg


# ===================== Constants =====================
PASS_MOUSE_BTNS = (
    e.BTN_LEFT,
    e.BTN_RIGHT,
    e.BTN_MIDDLE,
    e.BTN_SIDE,
    e.BTN_EXTRA,
    e.BTN_FORWARD,
    e.BTN_BACK,
)
PASS_MOUSE_BTN_SET = frozenset(PASS_MOUSE_BTNS)

# Touchpad event classes used by the raw filter
TOUCH_KEYS = frozenset(
    {e.BTN_TOUCH, e.BTN_TOOL_FINGER, e.BTN_TOOL_DOUBLETAP, e.BTN_TOOL_TRIPLETAP,
     e.BTN_TOOL_QUADTAP, e.BTN_TOOL_QUINTTAP}
)
PAD_BUTTONS = frozenset({e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE})
MT_VALUE_CODES = frozenset(range(e.ABS_MT_SLOT + 1, e.ABS_MT_TOOL_Y + 1))  # every ABS_MT_* except SLOT

RE_VERT = re.compile(r"vert\s+(-?[0-9]+(?:\.[0-9]+)?)(?:/(-?[0-9.]+))?(\*?)")
RE_HORIZ = re.compile(r"horiz\s+(-?[0-9]+(?:\.[0-9]+)?)(?:/(-?[0-9.]+))?(\*?)")
RE_CTRL = re.compile(r"\((29|97)\)\s+(pressed|released)")
RE_MOTION = re.compile(r"\+[0-9.]+s\s+([+-]?[0-9.]+)\s*/\s*([+-]?[0-9.]+)")


class Mode(enum.Enum):
    NONE = enum.auto()
    PINCH = enum.auto()
    PAN = enum.auto()
    SWIPE_ZOOM = enum.auto()
    WHEEL = enum.auto()


class Phase(enum.Enum):
    FORWARD = enum.auto()   # touchpad events pass straight through to the clone
    PENDING = enum.auto()   # two fingers landed; frames are held back until the gesture is known
    CAPTURE = enum.auto()   # two-finger gesture is being converted to virtual touch
    DRAIN = enum.auto()     # swallow the rest of a touch sequence until all fingers are up


class Kind(enum.Enum):
    PAN = enum.auto()
    PINCH = enum.auto()
    SWIPE = enum.auto()


@dataclasses.dataclass(frozen=True)
class ZoomProfile:
    omega: float
    start_in: float
    start_out: float
    edge_margin: float


# ===================== Pure helpers =====================
def clamp(val, lo, hi):
    return lo if val < lo else (hi if val > hi else val)


def exp_step(cur: float, tgt: float, rate: float, dt: float) -> float:
    """First-order exponential smoothing step (dt-independent)."""
    if rate <= 0.0 or dt <= 0.0:
        return tgt
    return cur + (tgt - cur) * (1.0 - math.exp(-rate * dt))


def spring_step(cur: float, vel: float, tgt: float, omega: float, dt: float) -> Tuple[float, float]:
    """Exact critically damped spring update (stable for any dt)."""
    y = cur - tgt
    decay = math.exp(-omega * dt)
    b = vel + omega * y
    return tgt + (y + b * dt) * decay, (vel - b * omega * dt) * decay


def _event_node(line: str) -> str:
    parts = line.split(None, 1)
    return parts[0].lstrip("-") if parts else ""


def parse_libinput_line(line: str) -> Optional[tuple]:
    """Parse one `libinput debug-events` line into a small tuple (or None).

    Kinds: device_added, motion, key, scroll_finger, scroll_wheel
    """
    if "DEVICE_ADDED" in line:
        return ("device_added", _event_node(line), line)

    if "POINTER_MOTION" in line and "ABSOLUTE" not in line:
        dx = dy = 0.0
        m = RE_MOTION.search(line)
        if m:
            try:
                dx, dy = float(m.group(1)), float(m.group(2))
            except ValueError:
                pass
        return ("motion", _event_node(line), dx, dy)

    if "KEYBOARD_KEY" in line:
        m = RE_CTRL.search(line)
        if m:
            return ("key", m.group(1), m.group(2) == "pressed")
        return ("key", None, False)

    if "POINTER_SCROLL_FINGER" in line or ("POINTER_AXIS" in line and "(finger)" in line):
        mv = RE_VERT.search(line)
        mh = RE_HORIZ.search(line)
        dv = float(mv.group(1)) if mv else 0.0
        dh = float(mh.group(1)) if mh else 0.0
        stopped = bool((mv and mv.group(3) == "*") or (mh and mh.group(3) == "*"))
        return ("scroll_finger", dh, dv, stopped)

    if "POINTER_SCROLL_WHEEL" in line or ("POINTER_AXIS" in line and "(wheel)" in line):
        mv = RE_VERT.search(line)
        if mv:
            deg = float(mv.group(1))
            v120 = float(mv.group(2)) if mv.group(2) else 0.0
            return ("scroll_wheel", deg, v120)
        return None

    return None


def _extract_kdl_block(text: str, name: str) -> Optional[str]:
    """Return the body of the first `name { ... }` block (handles nested braces)."""
    m = re.search(r"(?m)^\s*" + re.escape(name) + r"\s*\{", text)
    if not m:
        return None
    depth, i = 1, m.end()
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[m.end():i - 1] if depth == 0 else None


def read_niri_touchpad_accel_speed() -> Optional[float]:
    """Read Niri's configured touchpad accel-speed in [-1.0, 1.0] (or None if unset)."""
    niri_dir = os.path.expanduser("~/.config/niri")
    for cfg_path in (
        os.path.join(niri_dir, "dms", "input.kdl"),
        os.path.join(niri_dir, "config.kdl"),
    ):
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
            text = "\n".join(re.sub(r"//.*", "", ln) for ln in text.splitlines())
            block = _extract_kdl_block(text, "touchpad")
            if block:
                m = re.search(r"accel-speed\s+([+-]?[0-9]+(?:\.[0-9]+)?)", block)
                if m:
                    return clamp(float(m.group(1)), -1.0, 1.0)
        except OSError as exc:
            log.debug("cannot read niri config %s: %s", cfg_path, exc)
    dms_settings = os.path.expanduser("~/.config/dms/settings.json")
    try:
        with open(dms_settings, "r", encoding="utf-8", errors="ignore") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("touchpadAccelSpeed"), (int, float)):
            return clamp(float(data["touchpadAccelSpeed"]), -1.0, 1.0)
    except (OSError, ValueError):
        pass
    return None


# ===================== System helpers =====================
def ensure_niri_socket() -> None:
    if os.environ.get("NIRI_SOCKET"):
        return
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    matches = sorted(glob.glob(os.path.join(runtime_dir, "niri.wayland-*.sock")))
    if matches:
        os.environ["NIRI_SOCKET"] = matches[-1]


def fetch_niri_outputs() -> Dict[str, Tuple[float, float]]:
    """Return {output_name: (logical_width, logical_height)} from Niri IPC."""
    result: Dict[str, Tuple[float, float]] = {}
    try:
        out = subprocess.check_output(
            ["niri", "msg", "-j", "outputs"], text=True, stderr=subprocess.DEVNULL, timeout=2.0
        )
        for name, info in json.loads(out).items():
            logical = info.get("logical") or {}
            w, h = logical.get("width"), logical.get("height")
            if w and h:
                result[name] = (float(w), float(h))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.debug("niri outputs query failed: %s", exc)
    return result


def find_touchpad_path() -> Optional[str]:
    """Auto-detect the laptop multitouch touchpad (not touchscreens, not our virtual devices)."""
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        try:
            caps = dev.capabilities()
            keys = caps.get(e.EV_KEY, ())
            abs_codes = {code for code, _ in caps.get(e.EV_ABS, ())}
            props = dev.input_props()
            if (
                e.BTN_TOOL_DOUBLETAP in keys
                and e.ABS_MT_POSITION_Y in abs_codes
                and e.INPUT_PROP_DIRECT not in props
                and "waydroid" not in dev.name.lower()
            ):
                return path
        except Exception as exc:
            log.debug("probe %s failed: %s", path, exc)
        finally:
            dev.close()
    return None


def find_mouse_devices() -> List[Tuple[str, str]]:
    """Auto-detect physical mice with a wheel (not keyboards/touchpads/our virtual devices)."""
    found = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        try:
            if "waydroid" in dev.name.lower():
                continue
            caps = dev.capabilities()
            rel = set(caps.get(e.EV_REL, ()))
            keys = set(caps.get(e.EV_KEY, ()))
            props = dev.input_props()
            if (
                e.REL_X in rel
                and e.REL_Y in rel
                and (e.REL_WHEEL in rel or getattr(e, "REL_WHEEL_HI_RES", -1) in rel)
                and e.BTN_LEFT in keys
                and e.KEY_LEFTCTRL not in keys
                and e.KEY_A not in keys
                and e.BTN_TOOL_DOUBLETAP not in keys
                and e.INPUT_PROP_DIRECT not in props
            ):
                found.append((path, dev.name))
        except Exception as exc:
            log.debug("probe %s failed: %s", path, exc)
        finally:
            dev.close()
    return found


def drain_stderr(proc: subprocess.Popen, tag: str) -> None:
    """Forward a child's stderr to the log so failures are never silent."""

    def run():
        try:
            for ln in proc.stderr:
                ln = ln.strip()
                if ln:
                    log.warning("%s: %s", tag, ln)
        except (OSError, ValueError):
            pass

    threading.Thread(target=run, daemon=True).start()


def preflight() -> List[str]:
    errors = []
    for binary in ("libinput", "niri", "stdbuf"):
        if shutil.which(binary) is None:
            errors.append(f"'{binary}' not found in PATH")
    if not os.path.exists("/dev/uinput"):
        errors.append("/dev/uinput is missing (try: sudo modprobe uinput)")
    elif not os.access("/dev/uinput", os.R_OK | os.W_OK):
        errors.append("no read/write access to /dev/uinput (add a udev rule or use the 'input' group)")
    event_nodes = glob.glob("/dev/input/event*")
    if not any(os.access(p, os.R_OK) for p in event_nodes):
        errors.append("cannot read /dev/input/event* (add your user to the 'input' group and re-login)")
    return errors


def acquire_single_instance_lock():
    lock_path = f"/tmp/waydroid-gestures-{os.getuid()}.lock"
    fp = open(lock_path, "w")
    try:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    fp.write(f"{os.getpid()}\n")
    fp.flush()
    return fp


# ===================== Niri focus tracking =====================
class NiriFocusTracker:
    """Zero-polling Niri IPC tracker: active ONLY when Waydroid is focused (and fullscreen)."""

    def __init__(self, cfg: Config, initial_outputs, on_change, on_nav_switch):
        self._cfg = cfg
        self._lock = threading.Lock()
        self._windows: Dict[int, dict] = {}
        self._workspaces: Dict[int, str] = {}
        self._outputs = dict(initial_outputs) if initial_outputs else {}
        self._focused_id = None
        self._overview_open = False
        self._was_active = False
        self._active_since = 0.0
        self._on_change = on_change
        self._on_nav_switch = on_nav_switch
        self._stop = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self.screen_size: Tuple[float, float] = (
            next(iter(self._outputs.values())) if self._outputs else (1920.0, 1200.0)
        )
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def is_active(self) -> bool:
        return self._was_active

    def is_pan_ready(self) -> bool:
        return self._was_active and (time.monotonic() - self._active_since) >= self._cfg.focus_settle_sec

    def _output_size_for_locked(self, w) -> Tuple[float, float]:
        out_name = self._workspaces.get(w.get("workspace_id")) if w else None
        size = self._outputs.get(out_name) if out_name else None
        if size is None and self._outputs:
            size = next(iter(self._outputs.values()))
        return size or (1920.0, 1200.0)

    def _is_fullscreen_locked(self, w) -> bool:
        if "is_fullscreen" in w:
            return bool(w["is_fullscreen"])
        if w.get("is_floating", False):
            return False

        layout = w.get("layout") or {}
        ts = layout.get("tile_size")
        ws = layout.get("window_size")
        offset = layout.get("window_offset_in_tile")
        ow, oh = self._output_size_for_locked(w)

        def full(size):
            return (
                isinstance(size, (list, tuple))
                and len(size) == 2
                and abs(float(size[0]) - ow) <= 1.0
                and abs(float(size[1]) - oh) <= 1.0
            )

        zero_off = (
            not isinstance(offset, (list, tuple))
            or len(offset) != 2
            or (abs(float(offset[0])) <= 1.0 and abs(float(offset[1])) <= 1.0)
        )
        return full(ts) and full(ws) and zero_off

    def _recompute_locked(self):
        detail = ""
        w = self._windows.get(self._focused_id)
        if w:
            self.screen_size = self._output_size_for_locked(w)
        if self._overview_open or not w:
            now_active = False
        else:
            app_id = (w.get("app_id") or "").lower()
            is_wd = app_id == "waydroid" or app_id.startswith("waydroid.")
            if not is_wd:
                now_active = False
            elif self._cfg.require_fullscreen:
                now_active = self._is_fullscreen_locked(w)
            else:
                now_active = True
            if now_active:
                layout = w.get("layout") or {}
                detail = f"app_id={w.get('app_id')} win={layout.get('window_size')}"

        changed = now_active != self._was_active
        if changed:
            self._was_active = now_active
            if now_active:
                self._active_since = time.monotonic()
        return changed, now_active, detail

    def _handle_event(self, data) -> None:
        if not isinstance(data, dict):
            return
        fresh = fetch_niri_outputs() if ("ConfigLoaded" in data or "WorkspacesChanged" in data) else None

        changed, now_active, detail, nav_switched = False, False, "", False
        with self._lock:
            if fresh:
                self._outputs = fresh
            if "WorkspacesChanged" in data:
                self._workspaces.clear()
                for ws in data["WorkspacesChanged"].get("workspaces", ()):
                    ws_id, out_name = ws.get("id"), ws.get("output")
                    if ws_id is not None and out_name:
                        self._workspaces[ws_id] = out_name
                changed, now_active, detail = self._recompute_locked()
            elif "ConfigLoaded" in data:
                changed, now_active, detail = self._recompute_locked()
            elif "WorkspaceActivated" in data:
                nav_switched = True
            elif "WindowsChanged" in data:
                self._windows.clear()
                self._focused_id = None
                for w in data["WindowsChanged"].get("windows", ()):
                    wid = w.get("id")
                    if wid is not None:
                        self._windows[wid] = w
                        if w.get("is_focused"):
                            self._focused_id = wid
                changed, now_active, detail = self._recompute_locked()
            elif "WindowOpenedOrChanged" in data:
                w = data["WindowOpenedOrChanged"].get("window")
                wid = w.get("id") if w else None
                if wid is not None:
                    self._windows[wid] = w
                    if w.get("is_focused"):
                        self._focused_id = wid
                    elif self._focused_id == wid:
                        self._focused_id = None
                changed, now_active, detail = self._recompute_locked()
            elif "WindowLayoutsChanged" in data:
                for item in data["WindowLayoutsChanged"].get("changes", ()):
                    if isinstance(item, list) and len(item) == 2:
                        wid, layout = item
                        if wid in self._windows and isinstance(layout, dict):
                            self._windows[wid]["layout"] = layout
                changed, now_active, detail = self._recompute_locked()
            elif "WindowClosed" in data:
                wid = data["WindowClosed"].get("id")
                self._windows.pop(wid, None)
                if self._focused_id == wid:
                    self._focused_id = None
                changed, now_active, detail = self._recompute_locked()
            elif "WindowFocusChanged" in data:
                new_id = data["WindowFocusChanged"].get("id")
                if new_id != self._focused_id:
                    nav_switched = True
                self._focused_id = new_id
                changed, now_active, detail = self._recompute_locked()
            elif "OverviewOpenedOrClosed" in data:
                self._overview_open = bool(data["OverviewOpenedOrClosed"].get("is_open", False))
                changed, now_active, detail = self._recompute_locked()

        if nav_switched:
            self._on_nav_switch()
        if changed:
            self._on_change(now_active, detail)

    def _run(self) -> None:
        first = True
        while not self._stop.is_set():
            ensure_niri_socket()
            if not first or not self._outputs:
                outputs = fetch_niri_outputs()
                if outputs:
                    with self._lock:
                        self._outputs = outputs
            first = False
            try:
                self._proc = subprocess.Popen(
                    ["niri", "msg", "-j", "event-stream"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                drain_stderr(self._proc, "niri")
                for line in self._proc.stdout:
                    if self._stop.is_set():
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self._handle_event(json.loads(line))
                    except json.JSONDecodeError:
                        log.debug("bad niri event line: %r", line[:120])
                    except Exception:
                        log.exception("error while handling niri event")
            except FileNotFoundError:
                log.error("'niri' binary not found; focus tracking disabled (retrying)")
                self._stop.wait(5.0)
            except OSError as exc:
                log.warning("niri event stream failed: %s", exc)
            finally:
                if self._proc and self._proc.poll() is None:
                    self._proc.terminate()
                with self._lock:
                    was_active = self._was_active
                    self._was_active = False
                    self._focused_id = None
                    self._overview_open = False
                if was_active:
                    self._on_change(False, "")
            self._stop.wait(1.0)

    def stop(self) -> None:
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


# ===================== Virtual touchscreen =====================
class TouchSink:
    """The virtual touchscreen Android sees (zoom and pan are both drawn here)."""

    def __init__(self):
        caps = {
            e.EV_KEY: [e.BTN_TOUCH],
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(0, 0, TOUCH_MAX, 0, 0, 10)),
                (e.ABS_Y, AbsInfo(0, 0, TOUCH_MAX, 0, 0, 10)),
                (e.ABS_MT_SLOT, AbsInfo(0, 0, 9, 0, 0, 0)),
                (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 65535, 0, 0, 0)),
                (e.ABS_MT_POSITION_X, AbsInfo(0, 0, TOUCH_MAX, 0, 0, 10)),
                (e.ABS_MT_POSITION_Y, AbsInfo(0, 0, TOUCH_MAX, 0, 0, 10)),
            ],
        }
        self._ui = UInput(caps, name="Waydroid-Touch-Zoom", input_props=[e.INPUT_PROP_DIRECT])

    def write(self, etype: int, code: int, value: int) -> None:
        self._ui.write(etype, code, value)

    def syn(self) -> None:
        self._ui.syn()

    def close(self) -> None:
        self._ui.close()


# ===================== Gesture engine =====================
class GestureController:
    """Turns pan / zoom requests into virtual touch.

    Pan separates ACTION_DOWN, ACTION_MOVE, and ACTION_UP across distinct 60Hz frames and tracks
    the target at 144Hz. Zoom runs a fixed-timestep critically damped spring on the engine thread.
    """

    def __init__(self, cfg: Config, touch_out=None):
        self._cfg = cfg
        self._out = touch_out if touch_out is not None else TouchSink()

        self._profiles = {
            Mode.PINCH: ZoomProfile(
                cfg.pinch_spring_omega, cfg.pinch_start_in_dx, cfg.pinch_start_out_dx, cfg.pinch_edge_margin
            ),
            Mode.SWIPE_ZOOM: ZoomProfile(
                cfg.swipe_spring_omega, cfg.swipe_start_in_dx, cfg.swipe_start_out_dx, cfg.swipe_edge_margin
            ),
            Mode.WHEEL: ZoomProfile(
                cfg.wheel_spring_omega, cfg.wheel_start_in_dx, cfg.wheel_start_out_dx, cfg.wheel_edge_margin
            ),
        }

        self._cond = threading.Condition()
        self._stop = False
        self._tid = 1

        self._mode = Mode.NONE
        self._touch_fingers = 0
        self._last_input = 0.0
        self._pending_release = False

        # zoom state
        self._cur_dx = cfg.base_pinch_dx
        self._vel_dx = 0.0
        self._tgt_dx = cfg.base_pinch_dx
        self._last_zoom_coords = None
        self._swipe_zoom_acc = 0.0
        self._deferred_zoom: Optional[list] = None  # [mode, start_dx, factor, due]

        # pan state: target = anchor + kick + (raw - ref)
        self._pan_anchor = (0.0, 0.0)
        self._pan_ref = (0.0, 0.0)
        self._pan_raw = (0.0, 0.0)
        self._pan_cur = (0.0, 0.0)
        self._pan_tgt = (0.0, 0.0)
        self._pan_regrip_due: Optional[float] = None
        self._pan_drag_dist = 0.0
        self._pan_dir = (0.0, -1.0)
        self._pan_kick_vec = (0.0, 0.0)
        self._pan_kicked = False
        self._pan_hold_until = 0.0
        self._pan_up_ready_at = 0.0
        self._pan_step_ts = 0.0
        self._last_pan_pos: Optional[Tuple[int, int]] = None

        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # ---------- low-level touch output (call with lock held) ----------
    def _touch_down_locked(self, points) -> None:
        w = self._out.write
        self._tid = (self._tid + 2) % 60000 + 1
        for slot, (x, y) in enumerate(points):
            w(e.EV_ABS, e.ABS_MT_SLOT, slot)
            w(e.EV_ABS, e.ABS_MT_TRACKING_ID, self._tid + slot)
            w(e.EV_ABS, e.ABS_MT_POSITION_X, int(x))
            w(e.EV_ABS, e.ABS_MT_POSITION_Y, int(y))
        w(e.EV_KEY, e.BTN_TOUCH, 1)
        w(e.EV_ABS, e.ABS_X, int(points[0][0]))
        w(e.EV_ABS, e.ABS_Y, int(points[0][1]))
        self._out.syn()
        self._touch_fingers = len(points)

    def _touch_move_locked(self, points) -> None:
        w = self._out.write
        for slot, (x, y) in enumerate(points):
            w(e.EV_ABS, e.ABS_MT_SLOT, slot)
            w(e.EV_ABS, e.ABS_MT_POSITION_X, int(clamp(x, 0, TOUCH_MAX)))
            w(e.EV_ABS, e.ABS_MT_POSITION_Y, int(clamp(y, 0, TOUCH_MAX)))
        w(e.EV_ABS, e.ABS_X, int(clamp(points[0][0], 0, TOUCH_MAX)))
        w(e.EV_ABS, e.ABS_Y, int(clamp(points[0][1], 0, TOUCH_MAX)))
        self._out.syn()

    def _touch_up_locked(self) -> None:
        if not self._touch_fingers:
            return
        w = self._out.write
        for slot in range(self._touch_fingers):
            w(e.EV_ABS, e.ABS_MT_SLOT, slot)
            w(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
        w(e.EV_KEY, e.BTN_TOUCH, 0)
        self._out.syn()
        self._touch_fingers = 0
        self._last_zoom_coords = None
        self._last_pan_pos = None

    def _emit_zoom(self, dx: float, down: bool = False) -> None:
        c = self._cfg
        x0 = int(clamp(round(c.center_x - dx), 0, TOUCH_MAX))
        x1 = int(clamp(round(c.center_x + dx), 0, TOUCH_MAX))
        coords = (x0, x1)
        if not down and coords == self._last_zoom_coords:
            return
        points = [(x0, c.center_y), (x1, c.center_y)]
        if down:
            self._touch_down_locked(points)
        else:
            self._touch_move_locked(points)
        self._last_zoom_coords = coords

    def _flush_short_pan_locked(self) -> None:
        if self._mode is Mode.PAN and self._touch_fingers == 1 and self._pan_drag_dist < self._cfg.pan_min_drag:
            self._pending_release = True
            self._pan_hold_until = 0.0
            self._advance_pan_locked(time.monotonic(), 0.0)

    def _release_locked(self) -> None:
        self._touch_up_locked()
        self._mode = Mode.NONE
        self._vel_dx = 0.0
        self._swipe_zoom_acc = 0.0
        self._pending_release = False
        self._deferred_zoom = None
        self._pan_regrip_due = None
        self._pan_drag_dist = 0.0
        self._pan_kick_vec = (0.0, 0.0)
        self._pan_kicked = False

    # ---------- public API ----------
    def release(self) -> None:
        with self._cond:
            self._release_locked()

    def on_ctrl_change(self, ctrl_held: bool) -> None:
        with self._cond:
            self._swipe_zoom_acc = 0.0
            if self._cfg.touchpad_capture:
                # TouchpadMachine owns PAN and SWIPE_ZOOM on its own thread; only WHEEL is released here.
                if not ctrl_held:
                    if self._deferred_zoom is not None and self._deferred_zoom[0] is Mode.WHEEL:
                        self._deferred_zoom = None
                    if self._mode is Mode.WHEEL:
                        self._release_locked()
                return
            if ctrl_held and self._mode is Mode.PAN:
                self._flush_short_pan_locked()
                self._release_locked()
            elif not ctrl_held:
                self._deferred_zoom = None
                if self._mode in (Mode.SWIPE_ZOOM, Mode.WHEEL):
                    self._release_locked()

    # ----- pan -----
    def pan_begin(self, x: float, y: float, ux: float = 0.0, uy: float = 0.0) -> bool:
        """Start a pan with one virtual finger at (x, y) (virtual units)."""
        c = self._cfg
        m = c.pan_edge_margin
        mag = math.hypot(ux, uy)
        if mag > 1e-6:
            ux, uy = ux / mag, uy / mag
            if c.pan_start == "center" and c.pan_lead_offset > 0.0:
                lo = m + 300.0
                hi_x = TOUCH_MAX - lo
                hi_y = min(TOUCH_MAX - lo, 6800.0)  # stay above the CoC bottom troop bar
                x = clamp(x - ux * c.pan_lead_offset, lo, hi_x)
                y = clamp(y - uy * c.pan_lead_offset, lo, hi_y)
        else:
            ux, uy = 0.0, -1.0
        x = clamp(x, m, TOUCH_MAX - m)
        y = clamp(y, m, TOUCH_MAX - m)
        with self._cond:
            had_zoom_touch = self._touch_fingers >= 2
            self._flush_short_pan_locked()
            self._release_locked()
            if had_zoom_touch and c.restart_gap_sec > 0:
                time.sleep(min(0.010, c.restart_gap_sec))
            now = time.monotonic()
            self._mode = Mode.PAN
            self._pan_anchor = (x, y)
            self._pan_ref = (0.0, 0.0)
            self._pan_raw = (0.0, 0.0)
            self._pan_cur = (x, y)
            self._pan_tgt = (x, y)
            self._pan_drag_dist = 0.0
            self._pan_dir = (ux, uy)
            self._pan_kick_vec = (0.0, 0.0)
            self._pan_kicked = False
            self._pan_regrip_due = None
            self._pan_hold_until = now + c.pan_down_hold_sec
            self._pan_up_ready_at = self._pan_hold_until + c.pan_up_hold_sec
            self._pan_step_ts = now
            self._last_input = now
            self._touch_down_locked([(x, y)])
            self._last_pan_pos = (int(round(x)), int(round(y)))
            self._cond.notify()
            return True

    def _advance_pan_locked(self, now: float, dt: float) -> None:
        c = self._cfg
        if self._pan_regrip_due is not None or now < self._pan_hold_until:
            return
        self._pan_step_ts = now
        ax, ay = self._pan_anchor
        rx, ry = self._pan_ref
        dx, dy = self._pan_raw
        m = c.pan_edge_margin

        first_move = not self._pan_kicked
        if first_move:
            self._pan_kicked = True
            ux, uy = self._pan_dir
            self._pan_kick_vec = (ux * c.pan_slop_kick, uy * c.pan_slop_kick)

        kx, ky = self._pan_kick_vec
        fx = ax + kx + (dx - rx)
        fy = ay + ky + (dy - ry)

        if self._pending_release and math.hypot(fx - ax, fy - ay) < c.pan_min_drag:
            ux, uy = self._pan_dir
            if ax + ux * c.pan_min_drag < m or ax + ux * c.pan_min_drag > TOUCH_MAX - m:
                ux = -ux
            if ay + uy * c.pan_min_drag < m or ay + uy * c.pan_min_drag > TOUCH_MAX - m:
                uy = -uy
            fx = ax + ux * c.pan_min_drag
            fy = ay + uy * c.pan_min_drag

        if not self._pending_release and (fx < m or fx > TOUCH_MAX - m or fy < m or fy > TOUCH_MAX - m):
            # Near an edge: lift and re-grip on the far side so the drag never gets stuck.
            if self._pan_drag_dist < c.pan_min_drag and c.pan_down_hold_sec > 0.0:
                fx = clamp(fx, m, TOUCH_MAX - m)
                fy = clamp(fy, m, TOUCH_MAX - m)
            else:
                lo = m + 2.0 * c.pan_regrip_slop
                hi = TOUCH_MAX - lo
                nax = TOUCH_MAX * 0.35 if fx > TOUCH_MAX - m else (TOUCH_MAX * 0.65 if fx < m else clamp(fx, lo, hi))
                nay = TOUCH_MAX * 0.35 if fy > TOUCH_MAX - m else (TOUCH_MAX * 0.65 if fy < m else clamp(fy, lo, hi))
                self._touch_up_locked()
                self._pan_anchor = (nax, nay)
                self._pan_ref = (dx, dy)
                self._pan_cur = (nax, nay)
                self._pan_tgt = (nax, nay)
                self._pan_drag_dist = 0.0
                self._pan_kick_vec = (0.0, 0.0)
                self._pan_kicked = False
                self._pan_regrip_due = now + c.pan_regrip_gap
                return

        tx = clamp(fx, m, TOUCH_MAX - m)
        ty = clamp(fy, m, TOUCH_MAX - m)
        self._pan_tgt = (tx, ty)

        if first_move or self._pending_release or c.pan_smooth_rate <= 0.0:
            cx, cy = tx, ty
        else:
            cx = exp_step(self._pan_cur[0], tx, c.pan_smooth_rate, dt)
            cy = exp_step(self._pan_cur[1], ty, c.pan_smooth_rate, dt)
            if math.hypot(tx - cx, ty - cy) <= 0.5:
                cx, cy = tx, ty
        self._pan_cur = (cx, cy)

        pos = (int(round(cx)), int(round(cy)))
        if pos != self._last_pan_pos:
            self._touch_move_locked([pos])
            self._last_pan_pos = pos
            prev_drag = self._pan_drag_dist
            self._pan_drag_dist = max(
                self._pan_drag_dist,
                math.hypot(cx - ax, cy - ay),
                math.hypot(pos[0] - ax, pos[1] - ay),
            )
            if prev_drag < c.pan_min_drag <= self._pan_drag_dist:
                self._pan_up_ready_at = now + c.pan_up_hold_sec

    def pan_move(self, dx: float, dy: float) -> bool:
        """Move the finger by the cumulative (dx, dy) since pan_begin. False if no pan is running."""
        c = self._cfg
        with self._cond:
            if self._mode is not Mode.PAN or self._pending_release:
                return False
            now = time.monotonic()
            self._last_input = now
            px, py = self._pan_raw
            step_x, step_y = dx - px, dy - py
            step = math.hypot(step_x, step_y)
            if step > 1e-6:
                self._pan_dir = (step_x / step, step_y / step)
            self._pan_raw = (dx, dy)

            if self._pan_regrip_due is not None:
                rx, ry = self._pan_ref
                if now < self._pan_regrip_due or math.hypot(dx - rx, dy - ry) < c.pan_regrip_slop:
                    return True
                # Edge re-grip: put the finger down in its own SYN_REPORT frame so DOWN and MOVE
                # are never coalesced into a tap by a 60Hz game loop.
                ax, ay = self._pan_anchor
                self._pan_regrip_due = None
                self._pan_ref = (dx, dy)
                self._pan_cur = (ax, ay)
                self._pan_tgt = (ax, ay)
                self._pan_drag_dist = 0.0
                self._pan_kick_vec = (0.0, 0.0)
                self._pan_kicked = False
                self._pan_hold_until = now + c.pan_down_hold_sec
                self._pan_up_ready_at = self._pan_hold_until + c.pan_up_hold_sec
                self._pan_step_ts = now
                self._touch_down_locked([(ax, ay)])
                self._last_pan_pos = (int(round(ax)), int(round(ay)))
                self._cond.notify()
                return True

            if now >= self._pan_hold_until:
                dt = clamp(now - self._pan_step_ts, 1.0 / c.tick_hz, 0.05)
                self._advance_pan_locked(now, dt)
            self._cond.notify()
            return True

    def pan_end(self) -> None:
        c = self._cfg
        with self._cond:
            if self._mode is not Mode.PAN:
                return
            if self._touch_fingers == 0:
                self._release_locked()
                return
            now = time.monotonic()
            self._pending_release = True
            if now >= self._pan_hold_until:
                self._advance_pan_locked(now, 0.0)
            if self._pan_drag_dist >= c.pan_min_drag and now >= self._pan_up_ready_at:
                self._release_locked()
            else:
                self._cond.notify()

    # ----- hardware pinch -----
    def pinch_begin(self) -> None:
        with self._cond:
            self._flush_short_pan_locked()
            self._release_locked()
            self._start_zoom_anchor_locked(Mode.PINCH, self._cfg.base_pinch_dx, 1.0)

    def pinch_factor(self, factor: float) -> None:
        """Multiply the pinch target by `factor` (relative finger-distance change)."""
        if not (factor > 0.0) or math.isinf(factor):
            return
        with self._cond:
            if self._mode is not Mode.PINCH and not (
                self._deferred_zoom is not None and self._deferred_zoom[0] is Mode.PINCH
            ):
                return
            self._zoom_by_locked(Mode.PINCH, factor)

    def pinch_end(self) -> None:
        with self._cond:
            if self._deferred_zoom is not None and self._deferred_zoom[0] is Mode.PINCH:
                self._deferred_zoom = None
            if self._mode is Mode.PINCH:
                self._pending_release = True  # let the spring finish, then lift
                self._cond.notify()

    # ----- zoom core -----
    def _start_zoom_anchor_locked(self, mode: Mode, start_dx: float, factor: float) -> None:
        c = self._cfg
        self._mode = mode
        self._pending_release = False
        self._cur_dx = start_dx
        self._vel_dx = 0.0
        self._tgt_dx = clamp(start_dx * factor, c.min_pinch_dx, c.max_pinch_dx)
        self._last_input = time.monotonic()
        self._emit_zoom(start_dx, down=True)
        self._cond.notify()

    def _zoom_by_locked(self, mode: Mode, factor: float) -> None:
        """Multiply the zoom target by `factor`, re-anchoring when the pinch hits its limits."""
        c = self._cfg
        prof = self._profiles[mode]
        start_dx = prof.start_in if factor > 1.0 else prof.start_out

        if self._deferred_zoom is not None:
            if self._deferred_zoom[0] is mode:
                self._deferred_zoom[2] *= factor
            return

        if self._mode is not mode:
            if self._mode is not Mode.NONE:
                self._flush_short_pan_locked()
                self._release_locked()
            self._start_zoom_anchor_locked(mode, start_dx, factor)
            return

        self._pending_release = False
        nxt = self._tgt_dx * factor
        slack = c.zoom_edge_slack
        if (nxt < c.min_pinch_dx + slack and self._cur_dx < c.min_pinch_dx + prof.edge_margin) or (
            nxt > c.max_pinch_dx - slack and self._cur_dx > c.max_pinch_dx - prof.edge_margin
        ):
            # Out of pinch range: lift, then (from the engine thread) put the fingers back.
            self._release_locked()
            self._deferred_zoom = [mode, start_dx, factor, time.monotonic() + c.restart_gap_sec]
            self._cond.notify()
            return

        self._tgt_dx = clamp(nxt, c.min_pinch_dx, c.max_pinch_dx)
        self._last_input = time.monotonic()
        self._cond.notify()

    def swipe_zoom_norm(self, norm_dy: float) -> None:
        """Ctrl + 2-finger vertical swipe (norm_dy < 0 = up = zoom in)."""
        c = self._cfg
        with self._cond:
            if norm_dy == 0.0 or self._mode is Mode.PINCH:
                return
            eff = -norm_dy if c.swipe_zoom_invert else norm_dy
            if self._mode is not Mode.SWIPE_ZOOM and self._deferred_zoom is None:
                self._swipe_zoom_acc += eff
                if abs(self._swipe_zoom_acc) < c.swipe_zoom_deadzone:
                    return
                eff = self._swipe_zoom_acc
                self._swipe_zoom_acc = 0.0
            self._zoom_by_locked(Mode.SWIPE_ZOOM, math.exp(-eff * c.swipe_zoom_strength))

    def swipe_zoom_end(self) -> None:
        with self._cond:
            self._swipe_zoom_acc = 0.0
            if self._deferred_zoom is not None and self._deferred_zoom[0] is Mode.SWIPE_ZOOM:
                self._deferred_zoom = None
            if self._mode is Mode.SWIPE_ZOOM:
                self._pending_release = True
                self._cond.notify()

    def wheel_zoom_notches(self, notches: float) -> None:
        c = self._cfg
        with self._cond:
            if self._mode is Mode.PINCH or (self._mode is Mode.PAN and not self._pending_release) or notches == 0.0:
                return
            if c.wheel_invert:
                notches = -notches
            notches = clamp(notches, -c.wheel_max_notches, c.wheel_max_notches)
            self._zoom_by_locked(Mode.WHEEL, math.exp(notches * c.wheel_zoom_gain))

    # ---------- engine thread (zoom springs + 144Hz pan tracking) ----------
    def _idle_expired(self, mode: Mode, idle: float) -> bool:
        c = self._cfg
        if mode is Mode.PAN:
            return idle >= c.pan_idle_release
        if mode is Mode.PINCH:
            return idle >= c.pinch_idle_release
        if mode is Mode.SWIPE_ZOOM:
            return idle >= c.swipe_idle_release
        if mode is Mode.WHEEL:
            return idle >= c.wheel_hard_idle or (
                idle >= c.wheel_idle_timeout and abs(self._tgt_dx - self._cur_dx) < 1.5
            )
        return False

    def _step_zoom_locked(self, mode: Mode, dt: float) -> bool:
        """Advance the zoom spring. Returns True if the gesture was released."""
        c = self._cfg
        prof = self._profiles[mode]
        if abs(self._cur_dx - self._tgt_dx) > 0.8 or abs(self._vel_dx) > 15.0:
            cur, self._vel_dx = spring_step(self._cur_dx, self._vel_dx, self._tgt_dx, prof.omega, dt)
            self._cur_dx = clamp(cur, c.min_pinch_dx, c.max_pinch_dx)
            self._emit_zoom(self._cur_dx)
            return False
        if self._cur_dx != self._tgt_dx:
            self._cur_dx = self._tgt_dx
            self._vel_dx = 0.0
            self._emit_zoom(self._cur_dx)
        if self._pending_release and mode in (Mode.PINCH, Mode.SWIPE_ZOOM):
            self._release_locked()
            return True
        return False

    def _loop(self) -> None:
        dt_target = 1.0 / self._cfg.tick_hz
        mono = time.monotonic
        last_tick = next_tick = mono()

        with self._cond:
            while not self._stop:
                now = mono()

                # Deferred zoom re-anchor (finger-up gap elapsed -> fingers back down).
                if self._deferred_zoom is not None:
                    mode, start_dx, factor, due = self._deferred_zoom
                    if now < due:
                        self._cond.wait(due - now)
                        continue
                    self._deferred_zoom = None
                    self._start_zoom_anchor_locked(mode, start_dx, factor)
                    last_tick = next_tick = mono()
                    continue

                mode = self._mode
                if mode is Mode.NONE:
                    self._cond.wait()
                    last_tick = next_tick = mono()
                    continue

                idle = now - self._last_input
                if self._idle_expired(mode, idle):
                    self._release_locked()
                    continue

                if mode is Mode.PAN:
                    if self._pan_regrip_due is None and now < self._pan_hold_until:
                        self._cond.wait(self._pan_hold_until - now)
                        last_tick = next_tick = mono()
                        continue
                    dt = clamp(now - last_tick, dt_target, 0.05) if now > last_tick else dt_target
                    last_tick = now
                    self._advance_pan_locked(now, dt)
                    if self._pending_release:
                        if self._touch_fingers == 0:
                            self._release_locked()
                            continue
                        if self._pan_drag_dist >= self._cfg.pan_min_drag:
                            rem = self._pan_up_ready_at - mono()
                            if rem <= 0.0:
                                self._release_locked()
                                continue
                            self._cond.wait(rem)
                            last_tick = next_tick = mono()
                            continue
                    cx, cy = self._pan_cur
                    tx, ty = self._pan_tgt
                    if self._pan_regrip_due is None and (not self._pan_kicked or math.hypot(tx - cx, ty - cy) > 0.5):
                        next_tick = mono() + dt_target
                        rem = next_tick - mono()
                        if rem > 0.0:
                            self._cond.wait(rem)
                        continue
                    self._cond.wait(max(0.01, self._cfg.pan_idle_release - idle))
                    last_tick = next_tick = mono()
                    continue

                dt = now - last_tick
                if dt <= 0.0:
                    dt = dt_target
                elif dt > 0.05:
                    dt = 0.05
                last_tick = now

                if self._step_zoom_locked(mode, dt):
                    continue

                # Fixed timestep: input notifications must not cause extra ticks.
                next_tick += dt_target
                if next_tick < mono():
                    next_tick = mono() + dt_target
                while not self._stop:
                    remaining = next_tick - mono()
                    if remaining <= 0.0 or self._mode is not mode or self._deferred_zoom is not None:
                        break
                    self._cond.wait(remaining)

    def close(self) -> None:
        with self._cond:
            self._stop = True
            self._release_locked()
            self._cond.notify_all()
        self._thread.join(timeout=1.0)
        self._out.close()


# ===================== Touchpad: raw state machine =====================
@dataclasses.dataclass(frozen=True)
class PadGeometry:
    x_min: int
    x_max: int
    y_min: int
    y_max: int
    res_x: float = 0.0   # units per mm (0 = unknown)
    res_y: float = 0.0

    @property
    def x_span(self) -> float:
        return float(max(1, self.x_max - self.x_min))

    @property
    def y_span(self) -> float:
        return float(max(1, self.y_max - self.y_min))

    def mm_factors(self) -> Tuple[float, float]:
        """Multipliers that turn raw units into millimetres (isotropic 100 mm wide guess if unknown)."""
        if self.res_x > 0 and self.res_y > 0:
            return 1.0 / self.res_x, 1.0 / self.res_y
        k = 100.0 / self.x_span
        return k, k


@dataclasses.dataclass
class TouchpadHooks:
    ctrl_held: Callable[[], bool]
    allow_capture: Callable[[bool], bool]
    pan_start: Callable[[], Tuple[float, float]]
    screen_aspect: Callable[[], float]


class _Contact:
    __slots__ = ("x", "y", "tool", "edge", "tid", "vals")

    def __init__(self, tid: Optional[int] = None):
        self.x = None
        self.y = None
        self.tool = 0
        self.edge = None
        self.tid = tid
        self.vals: Dict[int, int] = {}   # last value of every ABS_MT_* code (for re-sync on the clone)


class TouchpadMachine:
    """Decides, frame by frame, whether touchpad input is forwarded or captured.

    * FORWARD: every event is replayed on the clone device, so the compositor sees a normal touchpad.
    * Exactly two fingers landing: frames are held (PENDING) until the movement tells pan from pinch.
        - pan / pinch / Ctrl-swipe -> CAPTURE: events are consumed and drawn as virtual touch
        - 3rd finger / clickpad button / 1 resting finger + 1 moving pointer finger -> held frames
          are replayed on the clone so compositor swipes and pointer motion keep working
        - 2 fingers lifting early without a gesture -> swallowed (unless `two_finger_tap = true`),
          so libinput never turns a burst replay into a phantom tap / building click in CoC.
    * A finger that was already forwarded when the second one landed is kept down on the clone for
      `tap_guard_sec` before it is lifted, otherwise libinput would turn it into a phantom tap.
    """

    def __init__(self, cfg: Config, geom: PadGeometry, out, ctrl, hooks: TouchpadHooks, clock=time.monotonic):
        self.cfg = cfg
        self.geom = geom
        self.out = out
        self.ctrl = ctrl
        self.hooks = hooks
        self.clock = clock
        self.kx, self.ky = geom.mm_factors()
        self.pad_w_mm = geom.x_span * self.kx
        self.pad_h_mm = geom.y_span * self.ky

        self.active = False
        self.phase = Phase.FORWARD
        self.kind: Optional[Kind] = None
        self.skip_until_syn = False

        # raw (physical) state
        self.slots: Dict[int, _Contact] = {}
        self.raw_slot = 0
        self.touch_down = False
        self.raw_keys: set = set()            # BTN_TOUCH / BTN_TOOL_* currently pressed on the pad
        self.raw_buttons: set = set()         # physical clickpad buttons currently pressed (BTN_LEFT/RIGHT/MIDDLE)
        self.raw_abs: Dict[int, int] = {}     # last single-touch ABS_* values (ABS_X, ABS_PRESSURE...)
        self.frame: List[Tuple[int, int, int]] = []
        self.prev_n = 0
        self.fwd_lock = False

        # what the clone device currently looks like
        self.clone_slot: Optional[int] = None
        self.clone_slots: set = set()
        self.clone_keys: set = set()
        self.clone_buttons: set = set()
        self.clone_down_since: Optional[float] = None
        self.clone_release_pending = False
        self.clone_release_due = 0.0
        self.deferred: List[Tuple[list, int]] = []   # forwarded frames waiting for the tap guard

        # gesture state
        self.pending: List[Tuple[list, int]] = []
        self.p_t0 = 0.0
        self.p_ctrl = False
        self.p_from_drain = False
        self.p_max_travel_mm = 0.0
        self.capture_t0 = 0.0
        self.g_slots: Tuple[int, ...] = ()
        self.g_p0: List[Tuple[float, float]] = []
        self.origin_mm = (0.0, 0.0)
        self.d_prev = 1.0
        self.cy_prev = 0.0

    def sync_slot(self, slot: int) -> None:
        """Sync the initial kernel ABS_MT_SLOT value when grabbing or recovering from SYN_DROPPED."""
        self.raw_slot = int(slot)

    def reset_for_grab(self, slot: int = 0) -> None:
        """Ensure clean state right before grabbing an idle touchpad."""
        self.frame = []
        self.skip_until_syn = False
        self.pending = []
        self.deferred = []
        self.slots.clear()
        self.raw_keys.clear()
        self.raw_buttons.clear()
        self.touch_down = False
        self.raw_slot = int(slot)
        self.prev_n = 0
        self.fwd_lock = False
        self.phase = Phase.FORWARD
        self.kind = None

    # ---------- feeding ----------
    def feed(self, etype: int, code: int, value: int) -> None:
        if etype == e.EV_SYN:
            if code == e.SYN_REPORT:
                if self.skip_until_syn:
                    self.skip_until_syn = False
                    self.frame = []
                    return
                self._end_frame()
            return
        if self.skip_until_syn:
            return
        self.frame.append((etype, code, value))

    def set_active(self, on: bool) -> None:
        self.active = on
        if on:
            self.phase = Phase.FORWARD
            self.fwd_lock = False
            self.prev_n = len(self._eff())

    def update_want(self, want: bool) -> None:
        """Called when Waydroid stops being active: wind down any gesture in flight."""
        if want:
            return
        if self.phase is Phase.PENDING:
            self._cancel_pending(self.clock(), allow_tap_flush=False)
        elif self.phase is Phase.CAPTURE:
            self._end_capture()

    def dropped(self, touch_down_now: bool, current_slot: Optional[int] = None) -> None:
        """SYN_DROPPED: the kernel buffer overflowed, our picture of the pad is stale."""
        self.frame = []
        self.skip_until_syn = True
        if self.phase is Phase.CAPTURE:
            self._end_capture()
        self.pending = []
        self.deferred = []
        self._release_clone()
        self.slots.clear()
        self.raw_keys.clear()
        self.raw_buttons.clear()
        if current_slot is not None:
            self.raw_slot = int(current_slot)
        self.touch_down = touch_down_now
        self.prev_n = 0
        if self.active:
            self.phase = Phase.DRAIN if touch_down_now else Phase.FORWARD
            self.fwd_lock = touch_down_now

    def idle(self) -> bool:
        return (
            self.phase is Phase.FORWARD
            and not self.slots
            and not self.touch_down
            and not self.raw_buttons
            and not self.clone_slots
            and not self.clone_keys
            and not self.clone_buttons
            and not self.clone_release_pending
            and not self.deferred
        )

    def next_timeout(self, now: float) -> Optional[float]:
        t = None
        if self.phase is Phase.PENDING and (self.clone_slots or self.clone_keys):
            t = self.p_t0 + self.cfg.gesture_decide_timeout - now
        if self.clone_release_pending:
            r = self.clone_release_due - now
            t = r if t is None else min(t, r)
        elif self.deferred and self.phase is Phase.FORWARD:
            t = 0.0
        return None if t is None else max(0.0, t)

    def tick(self, now: float) -> None:
        if self.phase is Phase.PENDING and now - self.p_t0 >= self.cfg.gesture_decide_timeout:
            # Two fingers resting gently before a pan/pinch: release any staggered 1st finger on
            # the clone (past tap_guard_sec) and stay ready in PENDING without dumping a burst tap.
            self._request_clone_release(now)
        if self.clone_release_pending and now >= self.clone_release_due:
            self._release_clone()
        if self.deferred and not self.clone_release_pending and self.phase is Phase.FORWARD:
            self._replay_deferred(now)

    def abort(self) -> None:
        """Release everything we hold (shutdown / error)."""
        try:
            self.ctrl.release()
        except Exception:
            log.exception("releasing virtual touch failed")
        self.pending = []
        self.deferred = []
        self._release_clone(include_buttons=True)
        self.slots.clear()
        self.raw_keys.clear()
        self.raw_buttons.clear()
        self.touch_down = False
        self.phase = Phase.FORWARD
        self.kind = None
        self.active = False
        self.fwd_lock = False
        self.frame = []

    # ---------- raw state ----------
    def _contact(self) -> _Contact:
        ct = self.slots.get(self.raw_slot)
        if ct is None:
            ct = self.slots[self.raw_slot] = _Contact()
        return ct

    def _apply_raw(self, events) -> None:
        saw_touch_up = False
        for t, c, v in events:
            if t == e.EV_ABS:
                if c == e.ABS_MT_SLOT:
                    self.raw_slot = v
                elif c == e.ABS_MT_TRACKING_ID:
                    if v == -1:
                        self.slots.pop(self.raw_slot, None)
                    else:
                        self.slots[self.raw_slot] = _Contact(v)
                elif c in MT_VALUE_CODES:
                    ct = self._contact()
                    ct.vals[c] = v
                    if c == e.ABS_MT_POSITION_X:
                        ct.x = v
                    elif c == e.ABS_MT_POSITION_Y:
                        ct.y = v
                    elif c == e.ABS_MT_TOOL_TYPE:
                        ct.tool = v
                else:
                    self.raw_abs[c] = v
            elif t == e.EV_KEY:
                if c in TOUCH_KEYS:
                    (self.raw_keys.add if v else self.raw_keys.discard)(c)
                    if c == e.BTN_TOUCH:
                        self.touch_down = bool(v)
                        if not v:
                            saw_touch_up = True
                elif c in PAD_BUTTONS:
                    (self.raw_buttons.add if v else self.raw_buttons.discard)(c)
        if saw_touch_up and not self.touch_down:
            # Kernel guarantees BTN_TOUCH=0 means no finger remains on the touchpad: purge any stale slot.
            self.slots.clear()
        lo = self.geom.x_min + self.cfg.palm_edge_frac * self.geom.x_span
        hi = self.geom.x_max - self.cfg.palm_edge_frac * self.geom.x_span
        for ct in self.slots.values():
            if ct.edge is None and ct.x is not None:
                ct.edge = ct.x < lo or ct.x > hi

    def _eff(self) -> List[int]:
        """Slots that count as fingers (no palms, no edge-resting contacts)."""
        out = []
        for s in sorted(self.slots):
            ct = self.slots[s]
            if ct.x is None or ct.y is None or ct.tool == MT_TOOL_PALM or ct.edge:
                continue
            out.append(s)
        return out

    def _pts(self, slots) -> List[Tuple[float, float]]:
        return [(self.slots[s].x * self.kx, self.slots[s].y * self.ky) for s in slots]

    # ---------- frame processing ----------
    def _end_frame(self) -> None:
        events = self.frame
        self.frame = []
        start_slot = self.raw_slot
        self._apply_raw(events)
        eff = self._eff()
        n = len(eff)
        if self.active:
            now = self.clock()
            phase = self.phase
            if phase is Phase.FORWARD:
                self._step_forward(events, start_slot, now, eff)
            elif phase is Phase.PENDING:
                self._step_pending(events, start_slot, now, eff)
            elif phase is Phase.CAPTURE:
                self._step_capture(events, eff, now)
            else:
                self._step_drain(events, start_slot, now, eff)
        self.prev_n = n

    def _step_forward(self, events, start_slot, now, eff) -> None:
        n = len(eff)
        if n == 2 and self.prev_n < 2 and not self.fwd_lock:
            if self.raw_buttons or self.clone_buttons:
                # Physical clickpad button held (click-and-drag): never hijack into pan/pinch.
                self.fwd_lock = True
            else:
                held = self.hooks.ctrl_held()
                if self.hooks.allow_capture(held):
                    self._begin_pending(events, start_slot, now, eff, held, from_drain=False)
                    return
                self.fwd_lock = True  # judged "native": don't re-decide mid-gesture
        self._forward(events, start_slot, now)
        if not self.slots and not self.touch_down and not self.raw_buttons and not self.clone_buttons:
            self.fwd_lock = False

    def _begin_pending(self, events, start_slot, now, eff, held, from_drain: bool = False) -> None:
        self.phase = Phase.PENDING
        self.pending = [(events, start_slot)]
        self.p_t0 = now
        self.p_ctrl = held
        self.p_from_drain = from_drain
        self.p_max_travel_mm = 0.0
        self.g_slots = tuple(eff)
        self.g_p0 = self._pts(eff)

    def _cancel_pending(self, now, allow_tap_flush: bool) -> None:
        if self.p_from_drain or not allow_tap_flush:
            # Never dump an undecided or aborted 2-finger touch onto the clone touchpad
            # (replaying DOWN+UP in a microsecond burst triggers libinput tap-to-click!).
            self.pending = []
            self._request_clone_release(now)
            if not self.slots and not self.touch_down:
                self.phase = Phase.FORWARD
                self.fwd_lock = False
            else:
                self.phase = Phase.DRAIN
            return
        self._flush_pending(now)

    def _step_pending(self, events, start_slot, now, eff) -> None:
        self.pending.append((events, start_slot))
        if self.raw_buttons or self.clone_buttons:
            self._cancel_pending(now, allow_tap_flush=True)
            return
        if tuple(eff) != self.g_slots:
            # 3rd finger landed -> flush so 3-finger compositor swipe works.
            # Finger lifted -> swallow by default (no burst tap on clone); only flush if
            # two_finger_tap=True and the touch was a brief stationary tap.
            is_more_fingers = len(eff) > len(self.g_slots)
            is_valid_2f_tap = (
                self.cfg.two_finger_tap
                and self.p_max_travel_mm < self.cfg.gesture_pan_start_mm
                and (now - self.p_t0) < 0.18
            )
            self._cancel_pending(now, allow_tap_flush=(is_more_fingers or is_valid_2f_tap))
            return

        cfg = self.cfg
        (x1, y1), (x2, y2) = self._pts(eff)
        (a1, b1), (a2, b2) = self.g_p0
        c0 = ((a1 + a2) / 2.0, (b1 + b2) / 2.0)
        c_now = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        d0 = math.hypot(a2 - a1, b2 - b1)
        d_now = math.hypot(x2 - x1, y2 - y1)
        dc = math.hypot(c_now[0] - c0[0], c_now[1] - c0[1])
        dd = abs(d_now - d0)
        v1x, v1y = x1 - a1, y1 - b1
        v2x, v2y = x2 - a2, y2 - b2
        t1 = math.hypot(v1x, v1y)
        t2 = math.hypot(v2x, v2y)
        dot = v1x * v2x + v1y * v2y
        self.p_max_travel_mm = max(self.p_max_travel_mm, t1, t2, dc)

        r_pan = dc / cfg.gesture_pan_start_mm
        r_pinch = dd / cfg.gesture_pinch_start_mm
        both_moving = (
            min(t1, t2) >= cfg.gesture_min_finger_ratio * max(t1, t2)
            or (dot > 0.0 and min(t1, t2) >= 0.35 * cfg.gesture_pan_start_mm)
        )
        ctrl_now = self.hooks.ctrl_held()

        if max(r_pan, r_pinch) >= 1.0:
            if ctrl_now and r_pan >= 1.0 and both_moving:
                self._decide(Kind.SWIPE, now, c0, c_now, d0, d_now)
                return
            if r_pan >= 1.0 and both_moving and (dot > 0.0 and dd < 1.35 * dc):
                self._decide(Kind.SWIPE if ctrl_now else Kind.PAN, now, c0, c_now, d0, d_now)
                return
            if not ctrl_now and r_pinch >= 1.0 and (dot <= 0.0 or dd >= 1.35 * dc) and r_pinch >= r_pan:
                self._decide(Kind.PINCH, now, c0, c_now, d0, d_now)
                return
            if r_pan >= 1.0 and both_moving:
                self._decide(Kind.SWIPE if ctrl_now else Kind.PAN, now, c0, c_now, d0, d_now)
                return
            if dc >= 3.0 * cfg.gesture_pan_start_mm:
                self._cancel_pending(now, allow_tap_flush=True)  # one finger resting, one moving: pointer use
                return

        if now - self.p_t0 >= cfg.gesture_decide_timeout:
            self._request_clone_release(now)

    def _decide(self, kind, now, c0, c_now, d0, d_now) -> None:
        self.pending = []
        # Forwarded frames still waiting for the tap guard belong to a finger that is now part of the
        # captured gesture: the compositor must never see them.
        self.deferred = []
        self.phase = Phase.CAPTURE
        self.kind = kind
        self.capture_t0 = now
        self._request_clone_release(now)
        if kind is Kind.PAN:
            self._start_pan(c0, c_now)
            self._pan_to(c_now)
        elif kind is Kind.PINCH:
            self.d_prev = d0
            self.ctrl.pinch_begin()
            self._pinch_to(d_now)
        else:
            self.cy_prev = c0[1]
            self._swipe_to(c_now[1])

    def _start_pan(self, origin_mm, c_now=None) -> None:
        sx, sy = self.hooks.pan_start()
        self.origin_mm = origin_mm
        ux = uy = 0.0
        if c_now is not None:
            cfg = self.cfg
            gx = cfg.pan_gain * TOUCH_MAX / self.pad_w_mm
            gy = gx * self.hooks.screen_aspect()
            sign = -1.0 if cfg.pan_invert else 1.0
            ux = sign * (c_now[0] - origin_mm[0]) * gx
            uy = sign * (c_now[1] - origin_mm[1]) * gy
        self.ctrl.pan_begin(sx, sy, ux, uy)

    def _pan_to(self, c_now) -> None:
        cfg = self.cfg
        gx = cfg.pan_gain * TOUCH_MAX / self.pad_w_mm
        gy = gx * self.hooks.screen_aspect()
        sign = -1.0 if cfg.pan_invert else 1.0
        ok = self.ctrl.pan_move(
            sign * (c_now[0] - self.origin_mm[0]) * gx,
            sign * (c_now[1] - self.origin_mm[1]) * gy,
        )
        if not ok and self.phase is Phase.CAPTURE:
            # The controller dropped the pan (idle watchdog / focus loss): swallow the rest cleanly.
            self._end_capture()

    def _pinch_to(self, d_now) -> None:
        if self.d_prev > 1e-6 and d_now > 1e-6:
            self.ctrl.pinch_factor(clamp(d_now / self.d_prev, 0.5, 2.0))
            self.d_prev = d_now

    def _swipe_to(self, cy) -> None:
        norm = (cy - self.cy_prev) / self.pad_h_mm
        self.cy_prev = cy
        if norm != 0.0:
            self.ctrl.swipe_zoom_norm(norm)

    def _step_capture(self, events, eff, now) -> None:
        self._forward_buttons(events)
        if tuple(eff) != self.g_slots:
            if (
                len(eff) > len(self.g_slots)
                and set(self.g_slots) <= set(eff)
                and now - self.capture_t0 <= self.cfg.third_finger_window
            ):
                self._handover(now)  # staggered 3/4-finger swipe: give it to the compositor
            else:
                self._end_capture()
            return
        (x1, y1), (x2, y2) = self._pts(eff)
        c_now = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)

        if self.kind is Kind.PAN or self.kind is Kind.SWIPE:
            held = self.hooks.ctrl_held()
            if self.kind is Kind.PAN and held:
                # Ctrl pressed mid-pan: continue seamlessly as Ctrl-swipe zoom.
                self.ctrl.pan_end()
                self.kind = Kind.SWIPE
                self.cy_prev = c_now[1]
                return
            if self.kind is Kind.SWIPE and not held:
                # Ctrl released mid-swipe: stop zooming (never restart it) and continue as a pan.
                self.ctrl.swipe_zoom_end()
                if self.hooks.allow_capture(False):
                    self.kind = Kind.PAN
                    self._start_pan(c_now)
                else:
                    self.kind = None
                    self._end_capture()
                return

        if self.kind is Kind.PAN:
            self._pan_to(c_now)
        elif self.kind is Kind.PINCH:
            self._pinch_to(math.hypot(x2 - x1, y2 - y1))
        else:
            self._swipe_to(c_now[1])

    def _end_ctrl_gesture(self) -> None:
        if self.kind is Kind.PAN:
            self.ctrl.pan_end()
        elif self.kind is Kind.PINCH:
            self.ctrl.pinch_end()
        elif self.kind is Kind.SWIPE:
            self.ctrl.swipe_zoom_end()
        self.kind = None

    def _end_capture(self) -> None:
        self._end_ctrl_gesture()
        if not self.slots and not self.touch_down:
            self.phase = Phase.FORWARD
            self.fwd_lock = False
        else:
            self.phase = Phase.DRAIN

    def _handover(self, now) -> None:
        """End the captured gesture and replay the pad's *current* state on the clone, so the
        compositor sees all fingers land together and the 3/4-finger gesture works natively."""
        self._end_ctrl_gesture()
        self.clone_release_pending = False
        self.deferred = []
        w = self.out.write
        for s in sorted(self.clone_slots - set(self.slots)):
            w(e.EV_ABS, e.ABS_MT_SLOT, s)
            w(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
            self.clone_slot = s
            self.clone_slots.discard(s)
        for s in sorted(self.slots):
            ct = self.slots[s]
            if ct.x is None or ct.y is None:
                continue
            w(e.EV_ABS, e.ABS_MT_SLOT, s)
            self.clone_slot = s
            if s not in self.clone_slots:
                w(e.EV_ABS, e.ABS_MT_TRACKING_ID, ct.tid if ct.tid is not None else 60000 + s)
                self.clone_slots.add(s)
            for code in sorted(ct.vals):
                w(e.EV_ABS, code, ct.vals[code])
        for code in sorted(self.raw_abs):
            w(e.EV_ABS, code, self.raw_abs[code])
        for k in sorted(TOUCH_KEYS):
            want = k in self.raw_keys
            if want != (k in self.clone_keys):
                w(e.EV_KEY, k, int(want))
                (self.clone_keys.add if want else self.clone_keys.discard)(k)
        self.out.syn()
        if self.clone_down_since is None:
            self.clone_down_since = now
        self.phase = Phase.FORWARD
        self.fwd_lock = True

    def _step_drain(self, events, start_slot=0, now: Optional[float] = None, eff: Optional[List[int]] = None) -> None:
        self._forward_buttons(events)
        if not self.slots and not self.touch_down:
            self.phase = Phase.FORWARD
            self.fwd_lock = False
            return
        if eff is not None and len(eff) == 2 and self.prev_n < 2 and not (self.raw_buttons or self.clone_buttons):
            # User kept one finger on the pad after a gesture and placed the second finger back down
            # to chain another 2-finger pan/zoom: start PENDING right away instead of staying dead.
            t_now = self.clock() if now is None else now
            held = self.hooks.ctrl_held()
            if self.hooks.allow_capture(held):
                self._begin_pending(events, start_slot, t_now, eff, held, from_drain=True)

    # ---------- clone output ----------
    def _flush_pending(self, now) -> None:
        frames, self.pending = self.pending, []
        self.phase = Phase.FORWARD
        for events, start_slot in frames:
            self._forward(events, start_slot, now)
        self.fwd_lock = bool(self.slots) or self.touch_down

    def _forward(self, events, start_slot, now) -> None:
        if self.clone_release_pending:
            if now < self.clone_release_due:
                # The clone still holds a finger that must stay down until the tap guard expires
                # (lifting it now would be a phantom tap/click). Hold the new frames back; tick()
                # replays them in order right after the guard (<= tap_guard_sec of delay).
                self.deferred.append((events, start_slot))
                return
            self._release_clone()
        if self.deferred:
            self._replay_deferred(now)
        self._write_frame(events, start_slot, now)

    def _replay_deferred(self, now) -> None:
        frames, self.deferred = self.deferred, []
        for events, start_slot in frames:
            self._write_frame(events, start_slot, now)

    def _write_frame(self, events, start_slot, now) -> None:
        w = self.out.write
        rs = start_slot
        wrote = False
        saw_btn_touch_up = False
        for t, c, v in events:
            if t == e.EV_SYN:
                continue
            if t == e.EV_ABS and c == e.ABS_MT_SLOT:
                rs = v  # written lazily, right before the first event that needs it
                continue
            if t == e.EV_ABS and c in MT_VALUE_CODES:
                if self.clone_slot != rs:
                    w(e.EV_ABS, e.ABS_MT_SLOT, rs)
                    self.clone_slot = rs
                if c == e.ABS_MT_TRACKING_ID:
                    if v == -1:
                        self.clone_slots.discard(rs)
                    else:
                        if not self.clone_slots:
                            self.clone_down_since = now
                        self.clone_slots.add(rs)
            elif t == e.EV_KEY:
                if c in TOUCH_KEYS:
                    (self.clone_keys.add if v else self.clone_keys.discard)(c)
                    if c == e.BTN_TOUCH and not v:
                        saw_btn_touch_up = True
                elif c in PAD_BUTTONS:
                    (self.clone_buttons.add if v else self.clone_buttons.discard)(c)
            w(t, c, v)
            wrote = True
        if saw_btn_touch_up and self.clone_slots:
            for s in sorted(self.clone_slots):
                if self.clone_slot != s:
                    w(e.EV_ABS, e.ABS_MT_SLOT, s)
                    self.clone_slot = s
                w(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
            self.clone_slots.clear()
            wrote = True
        if wrote:
            self.out.syn()

    def _forward_buttons(self, events) -> None:
        wrote = False
        for t, c, v in events:
            if t == e.EV_KEY and c in PAD_BUTTONS:
                (self.clone_buttons.add if v else self.clone_buttons.discard)(c)
                self.out.write(t, c, v)
                wrote = True
        if wrote:
            self.out.syn()

    def _request_clone_release(self, now) -> None:
        """Lift whatever finger the clone still holds, but not before the tap guard expires."""
        if not (self.clone_slots or any(k in TOUCH_KEYS for k in self.clone_keys)):
            return
        since = self.clone_down_since if self.clone_down_since is not None else now
        due = max(now, since + self.cfg.tap_guard_sec)
        if now >= due:
            self._release_clone()
        else:
            self.clone_release_pending = True
            self.clone_release_due = due

    def _release_clone(self, include_buttons: bool = False) -> None:
        w = self.out.write
        wrote = False
        for s in sorted(self.clone_slots):
            if self.clone_slot != s:
                w(e.EV_ABS, e.ABS_MT_SLOT, s)
                self.clone_slot = s
            w(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
            wrote = True
        for code in sorted(self.clone_keys):
            w(e.EV_KEY, code, 0)
            wrote = True
        if include_buttons:
            for code in sorted(self.clone_buttons):
                w(e.EV_KEY, code, 0)
                wrote = True
            self.clone_buttons.clear()
        if wrote:
            self.out.syn()
        self.clone_slots.clear()
        self.clone_keys.clear()
        self.clone_down_since = None
        self.clone_release_pending = False


# ===================== Touchpad: device I/O =====================
class _CloneOut:
    def __init__(self, ui: UInput):
        self._ui = ui

    def write(self, etype, code, value):
        self._ui.write(etype, code, value)

    def syn(self):
        self._ui.syn()

    def close(self):
        self._ui.close()


class TouchpadFilter:
    """Owns the physical touchpad while Waydroid is active.

    Grabs the device only when no finger is on it (and only gives it back the same way), replays
    one/three+-finger input on a clone device and hands two-finger gestures to TouchpadMachine.
    """

    def __init__(self, cfg: Config, ctrl: GestureController, hooks: TouchpadHooks,
                 initial_path: Optional[str] = None):
        self._cfg = cfg
        self._ctrl = ctrl
        self._hooks = hooks
        self._initial_path = initial_path
        self._want_grab = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_error = ""
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_want_grab(self, want: bool) -> None:
        with self._lock:
            if self._want_grab == want:
                return
            self._want_grab = want
        self._poke()

    def _wanted(self) -> bool:
        with self._lock:
            return self._want_grab

    def _poke(self) -> None:
        try:
            os.write(self._wake_w, b"1")
        except OSError:
            pass

    def _drain_wake(self) -> None:
        try:
            while os.read(self._wake_r, 64):
                pass
        except OSError:
            pass

    @staticmethod
    def _geometry(dev) -> PadGeometry:
        ax = dev.absinfo(e.ABS_MT_POSITION_X)
        ay = dev.absinfo(e.ABS_MT_POSITION_Y)
        return PadGeometry(ax.min, ax.max, ay.min, ay.max, float(ax.resolution or 0), float(ay.resolution or 0))

    @staticmethod
    def _make_clone(dev) -> UInput:
        info = dev.info
        return UInput.from_device(
            dev,
            name=CLONE_NAME,
            vendor=info.vendor,
            product=info.product,
            version=info.version,
            bustype=info.bustype,
            input_props=list(dev.input_props()),
            phys="waydroid-gestures/touchpad",
        )

    @staticmethod
    def _touching(dev) -> bool:
        try:
            keys = set(dev.active_keys())
            return e.BTN_TOUCH in keys or bool(keys & PAD_BUTTONS)
        except OSError:
            return False

    @staticmethod
    def _current_slot(dev) -> int:
        try:
            return int(dev.absinfo(e.ABS_MT_SLOT).value)
        except Exception:
            return 0

    def _run(self) -> None:
        first = True
        while not self._stop.is_set():
            path = self._initial_path if (first and self._initial_path) else find_touchpad_path()
            first = False
            if not path:
                self._stop.wait(2.0)
                continue
            try:
                self._serve(path)
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                if msg != self._last_error:  # don't spam the log with the same failure
                    log.error("touchpad filter on %s stopped: %s", path, msg)
                    self._last_error = msg
                self._stop.wait(3.0)

    def _serve(self, path: str) -> None:
        dev = evdev.InputDevice(path)
        clone = None
        machine: Optional[TouchpadMachine] = None
        grabbed = False
        try:
            geom = self._geometry(dev)
            clone = self._make_clone(dev)
            out = _CloneOut(clone)
            machine = TouchpadMachine(self._cfg, geom, out, self._ctrl, self._hooks)
            machine.sync_slot(self._current_slot(dev))
            log.info("touchpad %s (%s): clone '%s' ready", path, dev.name, CLONE_NAME)
            self._stop.wait(0.5)  # let the compositor pick up the new device before it carries events
            next_grab_try = 0.0

            while not self._stop.is_set():
                timeout = machine.next_timeout(time.monotonic()) if grabbed else None
                timeout = 0.5 if timeout is None else clamp(timeout, 0.002, 0.5)
                fds = [dev.fd, self._wake_r] if grabbed else [self._wake_r]
                rlist, _, _ = select.select(fds, [], [], timeout)
                if self._wake_r in rlist:
                    self._drain_wake()
                want = self._wanted()

                if grabbed and dev.fd in rlist:
                    try:
                        for ev in dev.read():
                            if ev.type == e.EV_SYN and ev.code == e.SYN_DROPPED:
                                machine.dropped(self._touching(dev), self._current_slot(dev))
                            else:
                                machine.feed(ev.type, ev.code, ev.value)
                    except BlockingIOError:
                        pass

                if grabbed:
                    machine.update_want(want)
                    machine.tick(time.monotonic())
                now = time.monotonic()

                if want and not grabbed:
                    if now >= next_grab_try and not self._touching(dev):
                        try:
                            try:
                                while dev.read_one() is not None:
                                    pass
                            except OSError:
                                pass
                            machine.reset_for_grab(self._current_slot(dev))
                            dev.grab()
                            grabbed = True
                            machine.set_active(True)
                            log.debug("touchpad grabbed")
                        except OSError as exc:
                            log.warning("cannot grab touchpad (%s); retrying", exc)
                            next_grab_try = now + 2.0
                elif grabbed and not want and machine.idle() and not self._touching(dev):
                    try:
                        dev.ungrab()
                    except OSError:
                        pass
                    grabbed = False
                    machine.set_active(False)
                    log.debug("touchpad released")
        finally:
            if machine is not None:
                machine.abort()
            if grabbed:
                try:
                    dev.ungrab()
                except OSError:
                    pass
            if clone is not None:
                try:
                    clone.close()
                except Exception:
                    pass
            try:
                dev.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._poke()
        self._thread.join(timeout=2.0)
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass


# ===================== Raw evdev: mouse wheel (Ctrl + wheel) =====================
class _WheelFrame:
    __slots__ = ("hi", "lo", "raw", "dirty")

    def __init__(self):
        self.hi = 0
        self.lo = 0
        self.raw: List[Tuple[int, int]] = []
        self.dirty = False

    def reset(self):
        self.hi = 0
        self.lo = 0
        self.raw.clear()
        self.dirty = False


class MouseCtrlWheelZoom:
    """On-demand wheel interceptor, active ONLY while zoom is wanted in fullscreen Waydroid."""

    def __init__(self, cfg: Config, ctrl: GestureController, initial_paths: Optional[List[str]] = None):
        self._cfg = cfg
        self._ctrl = ctrl
        self._want_grab = False
        self._grabbed_any = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._paths_cache = list(initial_paths) if initial_paths is not None else None
        self._paths_ts = time.monotonic()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)

        wheel_codes = [
            getattr(e, name)
            for name in ("REL_WHEEL", "REL_WHEEL_HI_RES", "REL_HWHEEL", "REL_HWHEEL_HI_RES")
            if hasattr(e, name)
        ]
        self._wheel_hi = getattr(e, "REL_WHEEL_HI_RES", None)
        self._passthrough_rel = frozenset({e.REL_X, e.REL_Y, e.REL_HWHEEL, getattr(e, "REL_HWHEEL_HI_RES", -1)})
        self._pass_ui = UInput(
            {e.EV_KEY: list(PASS_MOUSE_BTNS), e.EV_REL: [e.REL_X, e.REL_Y, *wheel_codes]},
            name="Waydroid-Mouse-Passthrough",
        )
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def is_grabbed(self) -> bool:
        return self._grabbed_any

    def set_want_grab(self, want: bool) -> None:
        with self._lock:
            if self._want_grab == want:
                return
            self._want_grab = want
        self._poke()

    def _wanted(self) -> bool:
        with self._lock:
            return self._want_grab

    def _poke(self) -> None:
        try:
            os.write(self._wake_w, b"1")
        except OSError:
            pass

    def _drain_wake(self) -> None:
        try:
            while os.read(self._wake_r, 64):
                pass
        except OSError:
            pass

    def _candidate_paths(self, force: bool = False) -> List[str]:
        now = time.monotonic()
        if force or self._paths_cache is None or now - self._paths_ts > self._cfg.mouse_cache_ttl:
            self._paths_cache = [p for p, _ in find_mouse_devices()]
            self._paths_ts = now
        return self._paths_cache

    def _release_all(self, active_devs: dict, held_btns: set, frames: dict) -> None:
        if held_btns:
            for code in list(held_btns):
                self._pass_ui.write(e.EV_KEY, code, 0)
            self._pass_ui.syn()
            held_btns.clear()
        for dev in list(active_devs.values()):
            try:
                dev.ungrab()
            except OSError:
                pass
            try:
                dev.close()
            except OSError:
                pass
        active_devs.clear()
        frames.clear()
        self._grabbed_any = False

    def _acquire_mice(self, active_devs: dict) -> None:
        for attempt in (0, 1):
            for path in self._candidate_paths(force=(attempt == 1)):
                dev = None
                try:
                    dev = evdev.InputDevice(path)
                    if any(k in PASS_MOUSE_BTN_SET for k in dev.active_keys()):
                        dev.close()  # never grab a mouse mid-click
                        continue
                    dev.grab()
                    active_devs[dev.fd] = dev
                except OSError as exc:
                    log.debug("cannot grab mouse %s: %s", path, exc)
                    if dev is not None:
                        try:
                            dev.close()
                        except OSError:
                            pass
            if active_devs:
                break
        self._grabbed_any = bool(active_devs)

    def _end_frame(self, frame: _WheelFrame) -> None:
        if self._wanted():
            if frame.hi:
                self._ctrl.wheel_zoom_notches(frame.hi / 120.0)
            elif frame.lo:
                self._ctrl.wheel_zoom_notches(float(frame.lo))
        else:
            for code, value in frame.raw:
                self._pass_ui.write(e.EV_REL, code, value)
                frame.dirty = True
        if frame.dirty:
            self._pass_ui.syn()
        frame.reset()

    def _read_device(self, dev, frame: _WheelFrame, held_btns: set) -> None:
        for ev in dev.read():
            if ev.type == e.EV_REL:
                if self._wheel_hi is not None and ev.code == self._wheel_hi:
                    frame.hi += ev.value
                    frame.raw.append((ev.code, ev.value))
                elif ev.code == e.REL_WHEEL:
                    frame.lo += ev.value
                    frame.raw.append((ev.code, ev.value))
                elif ev.code in self._passthrough_rel:
                    self._pass_ui.write(e.EV_REL, ev.code, ev.value)
                    frame.dirty = True
            elif ev.type == e.EV_KEY and ev.code in PASS_MOUSE_BTN_SET:
                if ev.value:
                    held_btns.add(ev.code)
                else:
                    held_btns.discard(ev.code)
                self._pass_ui.write(e.EV_KEY, ev.code, ev.value)
                frame.dirty = True
            elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
                self._end_frame(frame)

    def _run(self) -> None:
        active_devs: Dict[int, evdev.InputDevice] = {}
        frames: Dict[int, _WheelFrame] = {}
        held_btns: set = set()
        ungrab_deadline: Optional[float] = None

        try:
            while not self._stop.is_set():
                if not active_devs:
                    rlist, _, _ = select.select([self._wake_r], [], [], 1.0)
                    if self._wake_r in rlist:
                        self._drain_wake()
                    if self._wanted():
                        ungrab_deadline = None
                        self._acquire_mice(active_devs)
                    continue

                fds = list(active_devs.keys()) + [self._wake_r]
                timeout = 0.08 if ungrab_deadline is not None else 0.5
                rlist, _, _ = select.select(fds, [], [], timeout)

                if self._wake_r in rlist:
                    self._drain_wake()
                    if self._wanted():
                        ungrab_deadline = None
                    elif not held_btns:
                        self._release_all(active_devs, held_btns, frames)
                        ungrab_deadline = None
                        continue
                    elif ungrab_deadline is None:
                        ungrab_deadline = time.monotonic() + self._cfg.grab_release_delay

                if ungrab_deadline is not None and time.monotonic() >= ungrab_deadline:
                    self._release_all(active_devs, held_btns, frames)
                    ungrab_deadline = None
                    continue

                dead_fds = []
                for fd in rlist:
                    if fd == self._wake_r:
                        continue
                    dev = active_devs.get(fd)
                    if dev is None:
                        continue
                    try:
                        self._read_device(dev, frames.setdefault(fd, _WheelFrame()), held_btns)
                    except BlockingIOError:
                        pass
                    except OSError:
                        dead_fds.append(fd)

                for fd in dead_fds:
                    dev = active_devs.pop(fd, None)
                    frames.pop(fd, None)
                    self._paths_cache = None  # device vanished: rescan next time
                    if dev is not None:
                        try:
                            dev.ungrab()
                        except OSError:
                            pass
                        try:
                            dev.close()
                        except OSError:
                            pass
                self._grabbed_any = bool(active_devs)

                if not self._wanted() and not held_btns and active_devs:
                    self._release_all(active_devs, held_btns, frames)
                    ungrab_deadline = None
        finally:
            self._release_all(active_devs, held_btns, frames)

    def stop(self) -> None:
        self._stop.set()
        self._poke()
        self._thread.join(timeout=1.0)
        self._pass_ui.close()
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass


# ===================== Grab coordination =====================
def find_keyboard_devices() -> List[evdev.InputDevice]:
    """Open physical keyboards that have Left/Right Ctrl (used to verify live Ctrl key state)."""
    found = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        try:
            if "waydroid" in dev.name.lower():
                dev.close()
                continue
            keys = set(dev.capabilities().get(e.EV_KEY, ()))
            if e.KEY_LEFTCTRL in keys and e.KEY_A in keys:
                found.append(dev)
            else:
                dev.close()
        except Exception:
            try:
                dev.close()
            except OSError:
                pass
    return found


class GrabCoordinator:
    """Single place that decides whether the touchpad/mouse should be grabbed."""

    def __init__(self, cfg: Config, tp, mouse, tp_always: bool = False, live_kbd: bool = False):
        self._cfg = cfg
        self._tp = tp
        self._mouse = mouse
        self._tp_always = tp_always
        self._lock = threading.Lock()
        self._keys: set = set()
        self._active = False
        self._kbds: List[evdev.InputDevice] = find_keyboard_devices() if live_kbd else []

    def _sync_locked(self) -> None:
        ctrl = bool(self._keys)
        if self._tp is not None:
            self._tp.set_want_grab(bool(self._active and (ctrl or self._tp_always)))
        self._mouse.set_want_grab(bool(self._active and (ctrl or not self._cfg.wheel_require_ctrl)))

    def _hw_ctrl_down_locked(self) -> Optional[bool]:
        if not self._kbds:
            return None
        checked = False
        for dev in list(self._kbds):
            try:
                ak = dev.active_keys()
                checked = True
                if e.KEY_LEFTCTRL in ak or e.KEY_RIGHTCTRL in ak:
                    return True
            except OSError:
                self._kbds.remove(dev)
                try:
                    dev.close()
                except OSError:
                    pass
        return False if checked else None

    def ctrl_held(self) -> bool:
        with self._lock:
            if not self._keys:
                return bool(self._hw_ctrl_down_locked())
            if self._hw_ctrl_down_locked() is False:
                # Physical keyboard says Ctrl is already released (libinput pipe hasn't caught up yet).
                self._keys.clear()
                self._sync_locked()
                return False
            return True

    def set_key(self, code: str, pressed: bool) -> Tuple[bool, bool]:
        """Returns (changed, ctrl_held_now)."""
        with self._lock:
            was = bool(self._keys)
            if pressed:
                self._keys.add(code)
            else:
                self._keys.discard(code)
            now = bool(self._keys)
            self._sync_locked()
            return was != now, now

    def set_active(self, active: bool) -> None:
        with self._lock:
            self._active = active
            self._sync_locked()

    def reset(self) -> None:
        with self._lock:
            self._keys.clear()
            self._sync_locked()


# ===================== Main bridge =====================
class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.running = True
        self.focus: Optional[NiriFocusTracker] = None
        self.proc: Optional[subprocess.Popen] = None
        self._stop_evt = threading.Event()

        ensure_niri_socket()
        outputs = fetch_niri_outputs()
        tp_path = find_touchpad_path()
        self.tp_nodes = {os.path.basename(tp_path)} if tp_path else set()
        self.tp_accel_speed = read_niri_touchpad_accel_speed()
        mice = find_mouse_devices()

        self.ctrl = GestureController(cfg)
        self.tp_filter: Optional[TouchpadFilter] = None
        if cfg.touchpad_capture:
            hooks = TouchpadHooks(
                ctrl_held=lambda: self.grabs.ctrl_held(),
                allow_capture=self._allow_capture,
                pan_start=self._pan_start_units,
                screen_aspect=self._screen_aspect,
            )
            self.tp_filter = TouchpadFilter(cfg, self.ctrl, hooks, initial_path=tp_path)
        self.mouse_zoom = MouseCtrlWheelZoom(cfg, self.ctrl, [p for p, _ in mice])
        self.grabs = GrabCoordinator(cfg, self.tp_filter, self.mouse_zoom, tp_always=True, live_kbd=True)

        self.bar_snap = threading.Event()
        self.last_bar_scroll_ts = 0.0
        self._reset_session_state()

        self.focus = NiriFocusTracker(cfg, outputs, self._on_active_change, self._on_nav_switch)

        log.info(
            "Ready (pan gain=%.2f start=%s, zoom %.0fHz spring, top-bar safe=%dpx, touchpad capture=%s)",
            cfg.pan_gain, cfg.pan_start, cfg.tick_hz, int(cfg.bar_enter_px),
            "on" if cfg.touchpad_capture else "off",
        )
        log.info(
            "Detected wheel mice: %s",
            [f"{os.path.basename(p)} ({n})" for p, n in mice] or "none (hotplug rescan enabled)",
        )
        log.info("Active only while Waydroid is focused%s", " and fullscreen" if cfg.require_fullscreen else "")

    # ----- helpers -----
    def _screen_size(self) -> Tuple[float, float]:
        f = self.focus
        return f.screen_size if f else (1920.0, 1200.0)

    def _screen_aspect(self) -> float:
        w, h = self._screen_size()
        return w / h if h > 0 else 1.6

    def _allow_capture(self, ctrl_held: bool) -> bool:
        self._apply_bar_snap()
        f = self.focus
        if not (f and f.is_active()):
            return False
        if ctrl_held:
            # Using Ctrl zoom inside Waydroid means the user is interacting with the game, not the bar.
            self._clear_bar_state()
            return True
        if not f.is_pan_ready() or self.in_bar:
            return False
        # Actively starting a 2-finger gesture inside the game: prevent upward drift accumulation.
        self.cursor_y = max(self.cursor_y, 200.0)
        return True

    def _clear_bar_state(self) -> None:
        if self.in_bar:
            self.in_bar = False
            self.last_bar_scroll_ts = 0.0
            self.cursor_y = max(self.cursor_y, self.cfg.bar_exit_px + 80.0)

    def _pan_start_units(self) -> Tuple[float, float]:
        c = self.cfg
        if c.pan_start == "center":
            return float(c.center_x), float(c.center_y)
        w, h = self._screen_size()
        return (
            clamp(self.cursor_x / max(w, 1.0), 0.12, 0.88) * TOUCH_MAX,
            clamp(self.cursor_y / max(h, 1.0), 0.12, 0.72) * TOUCH_MAX,
        )

    def _reset_session_state(self) -> None:
        w, h = self._screen_size()
        self.cursor_x = w * 0.5
        self.cursor_y = h * 0.5
        self.in_bar = False
        self.last_nav_switch_ts = 0.0

    def _on_active_change(self, now_active: bool, detail: str) -> None:
        if not now_active:
            self.ctrl.release()
        self.grabs.set_active(now_active)
        log.info("Fullscreen Waydroid active=%s%s", now_active, f" ({detail})" if detail else "")

    def _on_nav_switch(self) -> None:
        now = time.monotonic()
        self.last_nav_switch_ts = now
        if (now - self.last_bar_scroll_ts) <= self.cfg.bar_snap_window:
            self.bar_snap.set()

    def _apply_bar_snap(self) -> None:
        if self.bar_snap.is_set():
            self.bar_snap.clear()
            self.cursor_y = 12.0
            self.in_bar = True

    # ----- event handlers -----
    def _dispatch(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "device_added":
            if CLONE_NAME in ev[2]:
                self.tp_nodes.add(ev[1])
                log.debug("bound touchpad clone node %s", ev[1])
        elif kind == "motion":
            self._on_motion(ev[1], ev[2], ev[3])
        elif kind == "key":
            self._on_key(ev[1], ev[2])
        elif kind == "scroll_finger":
            # Only native (forwarded) two-finger scrolls reach us: captured gestures never leave the filter.
            self._apply_bar_snap()
            self.last_bar_scroll_ts = time.monotonic()
            if self.in_bar:
                self.cursor_y = min(self.cursor_y, 20.0)
        elif kind == "scroll_wheel":
            self._on_wheel(ev[1], ev[2])

    def _on_motion(self, node: str, dx: float, dy: float) -> None:
        self._apply_bar_snap()
        if dx == 0.0 and dy == 0.0:
            return
        if node in self.tp_nodes and dy < 0.0:
            # Reaching the top 1px reveal strip of auto-hidden dms:bar must always clamp cursor_y to 0.
            dy *= 1.18
        w, h = self._screen_size()
        self.cursor_x = clamp(self.cursor_x + dx, 0.0, w)
        self.cursor_y = clamp(self.cursor_y + dy, 0.0, h)
        if not self.in_bar and self.cursor_y <= self.cfg.bar_enter_px:
            self.in_bar = True
            self.cursor_y = min(self.cursor_y, 12.0)
            self.last_bar_scroll_ts = 0.0
        elif self.in_bar and self.cursor_y >= self.cfg.bar_exit_px:
            self.in_bar = False
            self.last_bar_scroll_ts = 0.0

    def _on_key(self, code: Optional[str], pressed: bool) -> None:
        if code is None:
            return
        changed, held = self.grabs.set_key(code, pressed)
        if changed:
            if held and self.focus and self.focus.is_active():
                self._clear_bar_state()
            self.ctrl.on_ctrl_change(held)

    def _on_wheel(self, deg: float, v120: float) -> None:
        ctrl_held = self.grabs.ctrl_held()
        if not ctrl_held:
            self.last_bar_scroll_ts = time.monotonic()
        if self.mouse_zoom.is_grabbed():
            return  # raw evdev path handles it
        if self.cfg.wheel_require_ctrl and not ctrl_held:
            return
        if not (self.focus and self.focus.is_active()):
            return
        self._clear_bar_state()
        if deg != 0.0:
            self.ctrl.wheel_zoom_notches(-deg / 15.0)
        elif v120 != 0.0:
            self.ctrl.wheel_zoom_notches(-v120 / 120.0)

    # ----- lifecycle -----
    def _run_libinput_once(self) -> float:
        started = time.monotonic()
        cmd = ["stdbuf", "-oL", "libinput", "debug-events", "--show-keycodes"]
        if self.tp_accel_speed is not None:
            cmd.append(f"--set-speed={self.tp_accel_speed:.2f}")
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        drain_stderr(self.proc, "libinput")
        self._reset_session_state()
        try:
            for line in self.proc.stdout:
                if not self.running:
                    break
                ev = parse_libinput_line(line)
                if ev is None:
                    continue
                try:
                    self._dispatch(ev)
                except Exception:
                    log.exception("error while handling %r", ev[0])
        finally:
            self.grabs.reset()
            if self.proc.poll() is None:
                self.proc.terminate()
            try:
                rc = self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                rc = None
            if self.running:
                log.warning("libinput debug-events exited (rc=%s)", rc)
        return time.monotonic() - started

    def run(self) -> None:
        try:
            while self.running:
                lived = self._run_libinput_once()
                if self.running:
                    self._stop_evt.wait(1.0 if lived > 5.0 else 3.0)
        finally:
            self.close()

    def request_stop(self, *_args) -> None:
        self.running = False
        self._stop_evt.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def close(self) -> None:
        if self.tp_filter is not None:
            self.tp_filter.stop()   # releases the virtual touch, the clone and the grab
        self.mouse_zoom.stop()
        if self.focus:
            self.focus.stop()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.ctrl.close()


# ===================== Self-test (no hardware needed) =====================
class _FakeOut:
    def __init__(self):
        self.log: List[tuple] = []

    def write(self, t, c, v):
        self.log.append((t, c, v))

    def syn(self):
        self.log.append(("SYN",))

    def close(self):
        pass

    def has(self, t, c, v=None):
        return any(x[0] == t and x[1] == c and (v is None or x[2] == v) for x in self.log if len(x) == 3)


class _FakeCtrl:
    def __init__(self):
        self.calls: List[tuple] = []
        self.pan_ok = True

    def pan_begin(self, x, y, ux=0.0, uy=0.0):
        self.calls.append(("pan_begin", round(x), round(y)))
        return True

    def pan_move(self, dx, dy):
        self.calls.append(("pan_move", round(dx, 1), round(dy, 1)))
        return self.pan_ok

    def pan_end(self):
        self.calls.append(("pan_end",))

    def pinch_begin(self):
        self.calls.append(("pinch_begin",))

    def pinch_factor(self, f):
        self.calls.append(("pinch_factor", round(f, 3)))

    def pinch_end(self):
        self.calls.append(("pinch_end",))

    def swipe_zoom_norm(self, n):
        self.calls.append(("swipe", round(n, 4)))

    def swipe_zoom_end(self):
        self.calls.append(("swipe_end",))

    def release(self):
        self.calls.append(("release",))

    def names(self):
        return [c[0] for c in self.calls]


def _down(slot, tid, x, y):
    return [(e.EV_ABS, e.ABS_MT_SLOT, slot), (e.EV_ABS, e.ABS_MT_TRACKING_ID, tid),
            (e.EV_ABS, e.ABS_MT_POSITION_X, x), (e.EV_ABS, e.ABS_MT_POSITION_Y, y)]


def _mv(slot, x=None, y=None):
    out = [(e.EV_ABS, e.ABS_MT_SLOT, slot)]
    if x is not None:
        out.append((e.EV_ABS, e.ABS_MT_POSITION_X, x))
    if y is not None:
        out.append((e.EV_ABS, e.ABS_MT_POSITION_Y, y))
    return out


def _up(slot):
    return [(e.EV_ABS, e.ABS_MT_SLOT, slot), (e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)]


def _key(code, val):
    return [(e.EV_KEY, code, val)]


class _Sim:
    """Drives a TouchpadMachine with a controllable clock (pad: 100 x 60 mm, 10 units/mm)."""

    def __init__(self, held=False, allow=True, cfg=None):
        self.t = 100.0
        self.held = held
        self.allow = allow
        self.out = _FakeOut()
        self.ctrl = _FakeCtrl()
        hooks = TouchpadHooks(
            ctrl_held=lambda: self.held,
            allow_capture=lambda h: self.allow,
            pan_start=lambda: (5000.0, 5000.0),
            screen_aspect=lambda: 1.6,
        )
        self.m = TouchpadMachine(cfg or Config(), PadGeometry(0, 1000, 0, 600, 10.0, 10.0),
                                 self.out, self.ctrl, hooks, clock=lambda: self.t)
        self.m.set_active(True)

    def frame(self, *groups, dt=0.008):
        self.t += dt
        for g in groups:
            for t, c, v in g:
                self.m.feed(t, c, v)
        self.m.feed(e.EV_SYN, e.SYN_REPORT, 0)
        self.m.tick(self.t)

    def two_down(self, y=300):
        self.frame(_down(0, 1, 300, y), _down(1, 2, 400, y),
                   _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_DOUBLETAP, 1))

    def two_up(self):
        self.frame(_up(0), _up(1), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_DOUBLETAP, 0))


def run_selftest() -> int:
    failures = 0

    def check(name: str, cond: bool) -> None:
        nonlocal failures
        print(f"[{'ok' if cond else 'FAIL'}] {name}")
        if not cond:
            failures += 1

    # ---- spring / helpers ----
    cur, vel, peak = 0.0, 0.0, 0.0
    for _ in range(int(144 * 2)):
        cur, vel = spring_step(cur, vel, 100.0, 30.0, 1 / 144)
        peak = max(peak, cur)
    check("spring converges to target", abs(cur - 100.0) < 0.01)
    check("spring never overshoots (critically damped)", peak <= 100.0 + 1e-6)
    a = spring_step(0.0, 0.0, 50.0, 24.0, 0.01)
    b = spring_step(*spring_step(0.0, 0.0, 50.0, 24.0, 0.005), 50.0, 24.0, 0.005)
    check("spring step is dt-independent", abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9)
    e1 = exp_step(0.0, 100.0, 140.0, 0.01)
    e2 = exp_step(exp_step(0.0, 100.0, 140.0, 0.005), 100.0, 140.0, 0.005)
    check("exp_step is dt-independent", abs(e1 - e2) < 1e-9 and 0.0 < e1 < 100.0)
    check("clamp", clamp(5, 0, 3) == 3 and clamp(-1, 0, 3) == 0 and clamp(2, 0, 3) == 2)

    # ---- libinput parsing ----
    ev = parse_libinput_line(" event5   POINTER_MOTION    +1.23s\t  1.00/ -2.00 ( +1.00/ -2.00 unaccelerated)")
    check("parse motion", ev == ("motion", "event5", 1.0, -2.0))
    ev = parse_libinput_line("-event7   POINTER_MOTION    +0.50s\t -3.5/ 4.25 ( -3.5/ 4.25 unaccelerated)")
    check("parse motion (negative device marker)", ev == ("motion", "event7", -3.5, 4.25))
    check("ignore absolute motion", parse_libinput_line(" event5 POINTER_MOTION_ABSOLUTE +1.0s 10.00/20.00") is None)
    ev = parse_libinput_line(" event6   POINTER_SCROLL_WHEEL  +1.50s\tvert -15.00/-120.0 horiz 0.00/0.0* (wheel)")
    check("parse wheel scroll", ev == ("scroll_wheel", -15.0, -120.0))
    ev = parse_libinput_line(" event5   POINTER_SCROLL_FINGER +1.50s\tvert 3.00/0.0 horiz -1.50/0.0* (finger)")
    check("parse finger scroll", ev is not None and ev[0] == "scroll_finger" and ev[2] == 3.0)
    ev = parse_libinput_line(" event3   KEYBOARD_KEY      +2.00s\tKEY_LEFTCTRL (29) pressed")
    check("parse ctrl pressed", ev == ("key", "29", True))
    ev = parse_libinput_line(" event3   KEYBOARD_KEY      +2.10s\tKEY_RIGHTCTRL (97) released")
    check("parse ctrl released", ev == ("key", "97", False))
    check("parse other key", parse_libinput_line(" event3   KEYBOARD_KEY      +2.10s\tKEY_A (30) pressed") == ("key", None, False))
    ev = parse_libinput_line(f"-event9   DEVICE_ADDED     {CLONE_NAME}  seat0 default")
    check("parse device added", ev is not None and ev[1] == "event9" and CLONE_NAME in ev[2])

    kdl = "input {\n  touchpad {\n    tap\n    accel-speed 0.4\n  }\n  mouse { }\n}\n"
    check("kdl block extraction", "accel-speed 0.4" in (_extract_kdl_block(kdl, "touchpad") or ""))
    check("kdl block missing", _extract_kdl_block(kdl, "keyboard") is None)

    # ---- config ----
    try:
        Config().validate()
        check("default config is valid", True)
    except ValueError:
        check("default config is valid", False)
    try:
        dataclasses.replace(Config(), pan_start="bogus").validate()
        check("config rejects bad pan_start", False)
    except ValueError:
        check("config rejects bad pan_start", True)

    # ---- grab policy ----
    class _Fake:
        def __init__(self):
            self.want = None

        def set_want_grab(self, w):
            self.want = w

    for require, always, ctrl_down, exp_tp, exp_mouse in (
        (True, False, False, False, False),
        (True, False, True, True, True),
        (False, False, False, False, True),
        (True, True, False, True, False),
        (True, True, True, True, True),
    ):
        tp, ms = _Fake(), _Fake()
        gc = GrabCoordinator(dataclasses.replace(Config(), wheel_require_ctrl=require), tp, ms, tp_always=always)
        gc.set_active(True)
        if ctrl_down:
            gc.set_key("29", True)
        check(f"grab policy require_ctrl={require} tp_always={always} ctrl={ctrl_down}",
              tp.want == exp_tp and ms.want == exp_mouse)
    tp, ms = _Fake(), _Fake()
    gc = GrabCoordinator(Config(), tp, ms, tp_always=True)
    gc.set_active(False)
    check("no grab when Waydroid inactive", tp.want is False and ms.want is False)
    ms = _Fake()
    GrabCoordinator(Config(), None, ms, tp_always=True).set_active(True)
    check("grab coordinator works without touchpad filter", ms.want is False)

    # ---- touchpad machine ----
    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    s.frame(_mv(0, 305, 301))
    check("one finger is forwarded untouched", s.out.has(e.EV_ABS, e.ABS_MT_POSITION_X, 305) and not s.ctrl.calls)
    s.frame(_up(0), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_FINGER, 0))
    check("clone is clean after a one-finger touch", s.m.idle())

    s = _Sim()
    s.two_down()
    check("two fingers land: nothing forwarded yet", not s.out.log and s.m.phase is Phase.PENDING)
    s.frame(_mv(0, y=306), _mv(1, y=306))
    check("below threshold: still undecided", not s.ctrl.calls)
    s.frame(_mv(0, y=324), _mv(1, y=324))
    check("pan starts at the cursor position", s.ctrl.calls[:1] == [("pan_begin", 5000, 5000)])
    check("pan delta scaled by gain and aspect", s.ctrl.calls[1] == ("pan_move", 0.0, 576.0))
    s.frame(_mv(0, y=344), _mv(1, y=344))
    check("pan follows the fingers", s.ctrl.calls[-1][0] == "pan_move" and s.ctrl.calls[-1][2] > 576.0)
    s.frame(_mv(0, x=290), _mv(1, x=390))
    check("pan moves left when fingers move left", s.ctrl.calls[-1][1] < 0)
    s.two_up()
    check("pan ends when fingers lift", s.ctrl.calls[-1] == ("pan_end",) and s.m.phase is Phase.FORWARD)
    check("captured pan never touched the clone (no native scroll, no cursor move)", not s.out.log)

    s = _Sim(cfg=dataclasses.replace(Config(), pan_invert=True))
    s.two_down()
    s.frame(_mv(0, y=324), _mv(1, y=324))
    check("pan_invert flips direction", s.ctrl.calls[1][2] < 0)

    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    s.frame(_down(1, 2, 400, 300), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1), dt=0.02)
    s.frame(_mv(0, y=306), _mv(1, y=306))
    s.frame(_mv(0, y=326), _mv(1, y=326))
    check("staggered landing becomes a pan", "pan_begin" in s.ctrl.names())
    check("forwarded finger is kept down during the tap guard (no phantom tap)",
          not s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1) and s.m.clone_release_pending)
    s.t += 0.3
    s.m.tick(s.t)
    check("clone finger lifted after the guard",
          s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1) and s.out.has(e.EV_KEY, e.BTN_TOUCH, 0))
    check("clone fully released", not s.m.clone_slots and not s.m.clone_keys)

    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    s.t += 0.5  # finger rested long enough already
    s.frame(_down(1, 2, 400, 300), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1))
    s.frame(_mv(0, y=326), _mv(1, y=326))
    check("long-resting finger is lifted at once on capture", s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1))

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=303), _mv(1, y=303))
    s.frame(_down(2, 3, 500, 300), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_TOOL_TRIPLETAP, 1))
    check("third finger: held frames are replayed on the clone",
          s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 1) and s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 3)
          and not s.ctrl.calls and s.m.phase is Phase.FORWARD)
    s.frame(_mv(0, y=340), _mv(1, y=340), _mv(2, y=340))
    check("3-finger gesture keeps flowing to the compositor", s.out.has(e.EV_ABS, e.ABS_MT_POSITION_Y, 340))

    s = _Sim()
    s.two_down()
    s.frame(_up(0), _up(1), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_DOUBLETAP, 0))
    check("two-finger tap is swallowed by default (no building click in CoC)",
          not s.out.log and not s.ctrl.calls and s.m.idle())

    s = _Sim(cfg=dataclasses.replace(Config(), two_finger_tap=True))
    s.two_down()
    s.frame(_up(0), _up(1), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_DOUBLETAP, 0))
    check("two-finger tap is replayed when two_finger_tap=True",
          s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 2) and s.out.has(e.EV_KEY, e.BTN_TOUCH, 0) and s.m.idle())

    s = _Sim()
    s.two_down()
    s.t += 0.6
    s.m.tick(s.t)
    check("two fingers resting: never dumped onto clone as a burst tap",
          s.m.phase is Phase.PENDING and not s.out.log)
    s.frame(_mv(0, y=324), _mv(1, y=324))
    check("resting two fingers can still start a pan when moved",
          s.m.phase is Phase.CAPTURE and "pan_begin" in s.ctrl.names())

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, x=285), _mv(1, x=415))
    check("pinch recognised", s.ctrl.names()[:2] == ["pinch_begin", "pinch_factor"])
    check("pinch factor equals finger distance ratio", abs(s.ctrl.calls[1][1] - 1.3) < 0.01)
    s.frame(_mv(0, x=270), _mv(1, x=430))
    check("pinch keeps zooming", s.ctrl.calls[-1][0] == "pinch_factor" and s.ctrl.calls[-1][1] > 1.0)
    s.two_up()
    check("pinch ends", s.ctrl.calls[-1] == ("pinch_end",) and not s.out.log)

    s = _Sim(held=True)
    s.two_down()
    s.frame(_mv(0, y=280), _mv(1, y=280))
    check("Ctrl + swipe up = zoom-in swipe", s.ctrl.calls and s.ctrl.calls[0][0] == "swipe" and s.ctrl.calls[0][1] < 0)
    s.two_up()
    check("Ctrl swipe ends", s.ctrl.calls[-1] == ("swipe_end",))

    s = _Sim()
    s.frame(_down(0, 1, 300, 300), [(e.EV_ABS, e.ABS_MT_TOOL_TYPE, MT_TOOL_PALM)], _down(1, 2, 400, 300),
            _key(e.BTN_TOUCH, 1))
    s.frame(_mv(1, y=330))
    check("palm contact is ignored (pointer movement stays native)", not s.ctrl.calls and s.out.log)

    s = _Sim()
    s.frame(_down(0, 1, 5, 300), _down(1, 2, 400, 300), _key(e.BTN_TOUCH, 1))
    s.frame(_mv(1, y=340))
    check("edge-resting contact is ignored", not s.ctrl.calls and s.out.log)

    s = _Sim()
    s.two_down()
    for i in range(1, 6):
        s.frame(_mv(1, y=300 + 20 * i))
    check("one finger resting + one moving is NOT a pan", not s.ctrl.calls and s.m.phase is Phase.FORWARD and s.out.log)

    s = _Sim(allow=False)
    s.two_down()
    s.frame(_mv(0, y=330), _mv(1, y=330))
    check("capture denied (e.g. cursor in top bar): fully native", not s.ctrl.calls and s.out.has(e.EV_ABS, e.ABS_MT_POSITION_Y, 330))

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.frame(_up(0), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_TOOL_FINGER, 1))
    check("lifting one finger ends the pan", s.ctrl.calls[-1] == ("pan_end",) and s.m.phase is Phase.DRAIN)
    s.frame(_mv(1, y=360))
    check("remaining finger does not move the cursor", not s.out.log)
    s.frame(_up(1), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_FINGER, 0))
    check("drain ends when all fingers are up", s.m.phase is Phase.FORWARD and s.m.idle())

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.frame(_key(e.BTN_LEFT, 1))
    s.frame(_key(e.BTN_LEFT, 0))
    check("physical click during pan is still forwarded",
          s.out.has(e.EV_KEY, e.BTN_LEFT, 1) and s.out.has(e.EV_KEY, e.BTN_LEFT, 0))

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.m.update_want(False)
    check("losing focus mid-pan ends the pan", s.ctrl.calls[-1] == ("pan_end",))
    s.two_up()
    check("touchpad idle again afterwards (can be ungrabbed)", s.m.idle())

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.two_up()
    s.frame([(e.EV_ABS, e.ABS_MT_TRACKING_ID, 9), (e.EV_ABS, e.ABS_MT_POSITION_X, 200),
             (e.EV_ABS, e.ABS_MT_POSITION_Y, 200), (e.EV_KEY, e.BTN_TOUCH, 1)])
    check("clone slot is re-synced after a captured gesture",
          s.out.log and s.out.log[0] == (e.EV_ABS, e.ABS_MT_SLOT, 1))

    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    s.m.dropped(True)
    check("SYN_DROPPED resets cleanly", s.m.phase is Phase.DRAIN and s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1))
    s.m.abort()
    check("abort releases virtual touch", s.ctrl.calls[-1] == ("release",) and not s.m.active)

    # ---- Ctrl change mid-gesture ----
    s = _Sim(held=True)
    s.two_down()
    s.frame(_mv(0, y=280), _mv(1, y=280))
    s.held = False
    s.frame(_mv(0, y=270), _mv(1, y=270))
    names = s.ctrl.names()
    check("Ctrl released mid-swipe: zoom ends and the gesture becomes a pan",
          "swipe_end" in names and names[-1] == "pan_begin")
    s.frame(_mv(0, y=250), _mv(1, y=250))
    names = s.ctrl.names()
    check("zoom never restarts after Ctrl release",
          "swipe" not in names[names.index("swipe_end"):] and names[-1] == "pan_move")
    s.two_up()
    check("converted pan ends normally", s.ctrl.calls[-1] == ("pan_end",) and s.m.idle())

    s = _Sim(held=True)
    s.two_down()
    s.frame(_mv(0, y=280), _mv(1, y=280))
    s.allow = False
    s.held = False
    s.frame(_mv(0, y=270), _mv(1, y=270))
    check("Ctrl released mid-swipe without pan permission: drained, nothing restarts",
          s.m.phase is Phase.DRAIN and "pan_begin" not in s.ctrl.names() and s.ctrl.calls[-1] == ("swipe_end",))

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.held = True
    s.frame(_mv(0, y=316), _mv(1, y=316))
    s.frame(_mv(0, y=300), _mv(1, y=300))
    names = s.ctrl.names()
    after = names[names.index("pan_end"):] if "pan_end" in names else []
    check("Ctrl pressed mid-pan: pan ends and swipe zoom continues",
          after and "swipe" in after and "pan_move" not in after and s.ctrl.calls[-1][1] < 0)

    # ---- no phantom tap after a fast staggered pan ----
    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    s.frame(_down(1, 2, 400, 300), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1), dt=0.02)
    s.frame(_mv(0, y=306), _mv(1, y=306))
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.two_up()
    s.frame(_down(0, 5, 200, 200), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    check("new touch inside the tap guard does not lift the old clone finger early",
          not s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1) and not s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 5)
          and len(s.m.deferred) == 1 and not s.m.idle())
    s.t += 0.3
    s.m.tick(s.t)
    lg = [x for x in s.out.log if len(x) == 3]
    i_up = lg.index((e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)) if (e.EV_ABS, e.ABS_MT_TRACKING_ID, -1) in lg else -1
    i_new = lg.index((e.EV_ABS, e.ABS_MT_TRACKING_ID, 5)) if (e.EV_ABS, e.ABS_MT_TRACKING_ID, 5) in lg else -1
    check("after the guard: old finger lifted first, then the new touch is replayed",
          0 <= i_up < i_new and not s.m.deferred)
    s.frame(_mv(0, 210, 200))
    check("forwarding continues normally afterwards", s.out.has(e.EV_ABS, e.ABS_MT_POSITION_X, 210))
    s.frame(_up(0), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_FINGER, 0))
    check("clone clean after the replayed touch", s.m.idle())

    # ---- staggered 3-finger swipe is handed to the compositor ----
    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.frame(_down(2, 3, 500, 326), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_TOOL_TRIPLETAP, 1))
    check("late third finger: pan ends and all three fingers land on the clone",
          s.ctrl.calls[-1] == ("pan_end",) and s.m.phase is Phase.FORWARD
          and all(s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, t) for t in (1, 2, 3))
          and s.out.has(e.EV_KEY, e.BTN_TOOL_TRIPLETAP, 1) and s.out.has(e.EV_KEY, e.BTN_TOUCH, 1)
          and s.out.has(e.EV_ABS, e.ABS_MT_POSITION_Y, 326))
    s.frame(_mv(0, y=360), _mv(1, y=360), _mv(2, y=360))
    check("3-finger swipe flows to the compositor after the handover", s.out.has(e.EV_ABS, e.ABS_MT_POSITION_Y, 360))
    s.frame(_up(0), _up(1), _up(2), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_TRIPLETAP, 0))
    check("clone clean after the handed-over gesture", s.m.idle())

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.t += 0.5
    s.frame(_down(2, 3, 500, 326), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_TOOL_TRIPLETAP, 1))
    check("third finger long after the pan started: drained, not handed over",
          s.m.phase is Phase.DRAIN and not s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 3))

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=326), _mv(1, y=326))
    s.ctrl.pan_ok = False
    s.frame(_mv(0, y=346), _mv(1, y=346))
    check("pan dropped by the controller: rest of the gesture is drained", s.m.phase is Phase.DRAIN)
    s.two_up()
    check("idle after the drained gesture", s.m.idle())

    # ---- virtual touch output (controller: deterministic coordinate & edge re-grip checks) ----
    raw_cfg = dataclasses.replace(
        Config(),
        pan_edge_margin=600.0,
        pan_down_hold_sec=0.0,
        pan_up_hold_sec=0.0,
        pan_slop_kick=0.0,
        pan_smooth_rate=0.0,
    )
    fo = _FakeOut()
    gc = GestureController(raw_cfg, touch_out=fo)
    try:
        gc.pan_begin(5000, 5000)
        check("pan_begin puts one finger down", fo.has(e.EV_KEY, e.BTN_TOUCH, 1))
        gc.pan_move(100, -200)
        check("pan_move writes the position directly",
              fo.has(e.EV_ABS, e.ABS_MT_POSITION_X, 5100) and fo.has(e.EV_ABS, e.ABS_MT_POSITION_Y, 4800))
        gc.pan_move(0, 4600)
        check("edge reached: finger is lifted", fo.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1))
        downs = sum(1 for x in fo.log if x == (e.EV_KEY, e.BTN_TOUCH, 1))
        time.sleep(0.03)
        gc.pan_move(0, 4650)
        check("tiny travel after the lift: finger stays up (no phantom tap)",
              sum(1 for x in fo.log if x == (e.EV_KEY, e.BTN_TOUCH, 1)) == downs)
        gc.pan_move(0, 4700)
        check("finger re-gripped on the far side",
              fo.has(e.EV_ABS, e.ABS_MT_POSITION_Y, int(TOUCH_MAX * 0.35))
              and sum(1 for x in fo.log if x == (e.EV_KEY, e.BTN_TOUCH, 1)) == downs + 1)
        gc.pan_move(0, 4900)
        check("drag continues from the new grip", fo.has(e.EV_ABS, e.ABS_MT_POSITION_Y, int(TOUCH_MAX * 0.35) + 200))
        gc.pan_end()
        check("pan_end lifts the finger", gc._mode is Mode.NONE and fo.log[-2:][0][2] == 0)
        check("pan_move without a pan is ignored", gc.pan_move(1, 1) is False)

        fo.log.clear()
        gc.pan_begin(5000, 5000)
        gc.pan_move(0, 4500)
        gc.pan_end()
        check("lift right after an edge re-grip: no extra touch (no tap)",
              sum(1 for x in fo.log if x == (e.EV_KEY, e.BTN_TOUCH, 1)) == 1 and gc._mode is Mode.NONE)

        fo.log.clear()
        gc.pan_begin(5000, 5000)
        gc.pan_move(0, 4600)
        time.sleep(0.03)
        gc.pan_move(0, 4700)
        gc.pan_end()
        check("lift right after re-grip touch-down kicks past touchSlop before lifting",
              fo.has(e.EV_ABS, e.ABS_MT_POSITION_Y, int(TOUCH_MAX * 0.35) + int(Config().pan_min_drag)))
    finally:
        gc.close()

    # ---- v3.3 pan engine: lead offset, 60Hz frame separation & touchSlop kick ----
    fo = _FakeOut()
    gc = GestureController(Config(), touch_out=fo)
    try:
        gc.pan_begin(5000, 5000, 0.0, 200.0)   # swiping down -> anchor shifts up by pan_lead_offset (to 3400)
        gc.pan_move(0.0, 120.0)                # called in the same microsecond as pan_begin
        ys_now = [x[2] for x in fo.log if len(x) == 3 and x[1] == e.ABS_MT_POSITION_Y]
        check("pan_begin shifts start behind swipe dir and holds Frame 0 (no Frame-0 move coalescing)",
              ys_now == [3400] and not fo.has(e.EV_KEY, e.BTN_TOUCH, 0))
        gc.pan_end()                           # short flick ends immediately: must still separate MOVE and UP
        check("short flick does not emit BTN_TOUCH=0 in the same frame as DOWN",
              not fo.has(e.EV_KEY, e.BTN_TOUCH, 0))
        time.sleep(0.04)
        ys_all = [x[2] for x in fo.log if len(x) == 3 and x[1] == e.ABS_MT_POSITION_Y]
        check("after frame hold: slop-kicked MOVE (>=240 units) and separate UP are emitted",
              len(ys_all) >= 2 and ys_all[-1] >= 3400 + int(Config().pan_min_drag)
              and fo.has(e.EV_KEY, e.BTN_TOUCH, 0) and gc._mode is Mode.NONE)
    finally:
        gc.close()

    # ---- click-and-drag, slot desync / BTN_TOUCH=0, deferred leak, DRAIN chaining ----
    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1), _key(e.BTN_LEFT, 1))
    s.frame(_down(1, 2, 400, 300), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1))
    s.frame(_mv(0, y=340), _mv(1, y=340))
    check("click-and-drag (BTN_LEFT held) is never hijacked as pan/pinch",
          not s.ctrl.calls and s.m.phase is Phase.FORWARD and s.out.has(e.EV_ABS, e.ABS_MT_POSITION_Y, 340))
    s.frame(_up(0), _up(1), _key(e.BTN_TOUCH, 0), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_LEFT, 0))
    check("idle after click-and-drag release", s.m.idle())

    s = _Sim()
    s.m.sync_slot(1)
    s.frame([(e.EV_ABS, e.ABS_MT_TRACKING_ID, 11), (e.EV_ABS, e.ABS_MT_POSITION_X, 300),
             (e.EV_ABS, e.ABS_MT_POSITION_Y, 300), (e.EV_KEY, e.BTN_TOUCH, 1)])
    check("sync_slot keeps kernel slot 1 in sync without ABS_MT_SLOT event", 1 in s.m.slots and 0 not in s.m.slots)
    s.m.slots[4] = _Contact(99)
    s.frame(_up(1), _key(e.BTN_TOUCH, 0))
    check("BTN_TOUCH=0 purges any stale ghost slots so touchpad never gets stuck", not s.m.slots and s.m.idle())

    s = _Sim()
    s.frame(_down(0, 1, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1))
    s.frame(_down(1, 2, 400, 300), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1), dt=0.02)
    s.frame(_mv(0, y=330), _mv(1, y=330))
    s.two_up()
    s.frame(_down(0, 5, 300, 300), _key(e.BTN_TOUCH, 1), _key(e.BTN_TOOL_FINGER, 1), dt=0.01)
    s.frame(_down(1, 6, 400, 300), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1), dt=0.01)
    s.t += 0.26
    s.m.tick(s.t)
    check("deferred frames do not leak onto clone while Phase.PENDING",
          s.m.phase is Phase.PENDING and not s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 5))
    s.frame(_mv(0, y=330), _mv(1, y=330))
    check("second pan decides cleanly without extra clone touch",
          s.ctrl.names().count("pan_begin") == 2 and not s.out.has(e.EV_ABS, e.ABS_MT_TRACKING_ID, 5))

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=330), _mv(1, y=330))
    s.frame(_up(1), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_TOOL_FINGER, 1))
    check("in DRAIN with one finger still resting", s.m.phase is Phase.DRAIN)
    s.frame(_down(1, 7, 400, 330), _key(e.BTN_TOOL_FINGER, 0), _key(e.BTN_TOOL_DOUBLETAP, 1))
    s.frame(_mv(0, y=360), _mv(1, y=360))
    check("putting 2nd finger back down in DRAIN chains a new pan immediately",
          s.m.phase is Phase.CAPTURE and s.ctrl.names().count("pan_begin") == 2)

    s = _Sim()
    s.two_down()
    s.frame(_mv(0, y=312), _mv(1, y=312))
    s.frame(_up(1), _key(e.BTN_TOOL_DOUBLETAP, 0), _key(e.BTN_TOOL_FINGER, 1))
    check("aborted short 2-finger flick is NOT flushed to clone as a phantom tap",
          not s.out.log and s.m.phase is Phase.DRAIN)

    fo = _FakeOut()
    gc = GestureController(Config(), touch_out=fo)
    try:
        gc.pinch_begin()
        gc.pinch_factor(1.5)
        time.sleep(0.5)
        xs = [x[2] for x in fo.log if len(x) == 3 and x[1] == e.ABS_MT_POSITION_X]
        check("pinch spreads the virtual fingers", xs[-1] - xs[-2] > 2 * Config().base_pinch_dx)
        last = [x for x in fo.log if len(x) == 3 and x[1] == e.ABS_MT_POSITION_X][-2:]
        check("pinch spacing reaches base*factor", abs((last[1][2] - last[0][2]) - 2 * 2200 * 1.5) <= 4)
        gc.pinch_end()
        time.sleep(0.3)
        check("pinch releases after the spring settles", gc._mode is Mode.NONE)
    finally:
        gc.close()

    print("selftest:", "PASSED" if not failures else f"{failures} FAILED")
    return 1 if failures else 0


# ===================== Entry point =====================
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Waydroid gesture bridge for Niri")
    parser.add_argument("--config", help=f"TOML config file (default: {DEFAULT_CONFIG_PATH})")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("--print-config", action="store_true", help="print effective settings and exit")
    parser.add_argument("--selftest", action="store_true", help="run built-in tests and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )

    if args.selftest:
        return run_selftest()

    try:
        cfg = load_config(args.config)
    except (ValueError, OSError) as exc:
        log.error("config error: %s", exc)
        return 2

    if args.print_config:
        for f in dataclasses.fields(Config):
            print(f"{f.name} = {getattr(cfg, f.name)!r}")
        return 0

    lock_fp = acquire_single_instance_lock()
    if lock_fp is None:
        log.error("waydroid-gestures is already running.")
        return 0

    problems = preflight()
    if problems:
        for p in problems:
            log.error("%s", p)
        return 1

    try:
        bridge = Bridge(cfg)
    except PermissionError as exc:
        log.error("permission denied creating virtual input devices: %s", exc)
        log.error("check access to /dev/uinput (udev rule or 'input' group)")
        return 1

    signal.signal(signal.SIGINT, bridge.request_stop)
    signal.signal(signal.SIGTERM, bridge.request_stop)

    try:
        bridge.run()
    finally:
        lock_fp.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
