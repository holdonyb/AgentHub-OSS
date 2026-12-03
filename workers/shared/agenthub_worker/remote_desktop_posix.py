"""Zero-idle on-demand AHRF v1 desktop capture and input agent for macOS and Linux."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from agenthub_worker.ahrf_protocol import (
    CODEC_JPEG,
    CODEC_PNG,
    FLAG_CURSOR_VISIBLE,
    FLAG_INPUT_ENABLED,
    KIND_DIRTY_TILES,
    KIND_KEYFRAME_FULL,
    KIND_LOSSLESS_POLISH,
    AhrfTile,
    is_control_event_allowed,
    pack_ahrf_frame,
)
from agenthub_worker.ws_client import WebSocketError, WebSocketTimeoutError, connect_websocket

GRID_COLS = 4
GRID_ROWS = 4
SMOOTH_SCALE_FACTOR = 0.65
SHARP_JPEG_QUALITY = 82
SMOOTH_JPEG_QUALITY = 52
POLISH_DELAY_MS = 150
AUTO_DOWNGRADE_RTT_MS = 220.0
AUTO_RECOVER_RTT_MS = 120.0
SMOOTH_MIN_FRAME_INTERVAL_SEC = 1.0 / 15.0
MOBILE_FULL_FRAME_MIN_INTERVAL_SEC = 1.0 / 12.0
SHARP_MIN_FRAME_INTERVAL_SEC = 1.0 / 30.0
TEXT_INPUT_CHUNK_SIZE = 200
TEXT_INPUT_SUBPROCESS_TIMEOUT_SEC = 10.0


def _require_finite_float(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        raise ValueError("Expected finite float")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("Non-finite float")
    return val


def _parse_optional_int(raw: Any, default: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError("Boolean is not a valid integer input")
    if isinstance(raw, int):
        return raw
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("Non-finite integer input")
    return int(round(val))


@dataclass(slots=True)
class CapturedFrame:
    width: int
    height: int
    jpeg_bytes: bytes | None = None
    png_bytes: bytes | None = None
    pil_image: Any = None
    cursor_x: int = 0
    cursor_y: int = 0
    cursor_visible: bool = True


def _has_module(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def _macos_screencapture_path() -> str | None:
    default_bin = Path("/usr/sbin/screencapture")
    if default_bin.is_file() and os.access(default_bin, os.X_OK):
        return str(default_bin)
    return shutil.which("screencapture")


def _is_macos_gui_session_active(environ: Mapping[str, str]) -> bool:
    override = (environ.get("AGENTHUB_POSIX_GUI_SESSION") or "").strip().lower()
    if override in {"1", "true", "yes"}:
        return True
    if override in {"0", "false", "no"}:
        return False

    try:
        proc = subprocess.run(
            ["launchctl", "managername"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0:
            mgr = (proc.stdout or "").strip().lower()
            if mgr == "aqua":
                return True
            if mgr in {"background", "system", "startup"}:
                return False
    except (OSError, subprocess.SubprocessError):
        pass

    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        try:
            console_stat = os.stat("/dev/console")
            return int(console_stat.st_uid) == int(getuid())
        except OSError:
            pass
    return False


def _has_linux_capture_backend(which_fn: Callable[[str], str | None] = shutil.which) -> bool:
    if _has_module("mss") or _has_module("PIL.ImageGrab"):
        return True
    for tool in ("import", "scrot", "gnome-screenshot"):
        if which_fn(tool):
            return True
    return False


def is_posix_gui_available(
    *,
    platform_name: str | None = None,
    environ: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> bool:
    """Return True only when a real macOS Aqua or Linux X11/Wayland GUI capture session is available."""
    plat = (platform_name if platform_name is not None else sys.platform).strip().lower()
    env = os.environ if environ is None else environ

    if plat == "darwin":
        has_screencapture = (
            _macos_screencapture_path() is not None
            if which_fn is shutil.which
            else which_fn("screencapture") is not None
        )
        if not has_screencapture:
            return False
        return _is_macos_gui_session_active(env)

    if plat.startswith("linux"):
        display = (env.get("DISPLAY") or "").strip()
        wayland = (env.get("WAYLAND_DISPLAY") or "").strip()
        if not display and not wayland:
            return False
        return _has_linux_capture_backend(which_fn=which_fn)

    return False


def normalize_quality_mode(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in {"sharp", "sharp_text"}:
        return "sharp"
    if val in {"smooth", "smooth_motion"}:
        return "smooth"
    return "auto"


def resolve_effective_quality(
    configured_mode: str,
    current_effective: str,
    rtt_ms: float | None,
) -> str:
    """Hysteresis quality selector for weak-network adaptation."""
    if configured_mode == "sharp":
        return "sharp"
    if configured_mode == "smooth":
        return "smooth"
    if rtt_ms is None:
        return current_effective if current_effective in {"sharp", "smooth"} else "sharp"
    if rtt_ms >= AUTO_DOWNGRADE_RTT_MS:
        return "smooth"
    if rtt_ms < AUTO_RECOVER_RTT_MS:
        return "sharp"
    return current_effective if current_effective in {"sharp", "smooth"} else "sharp"


def _probe_display_dimensions(platform_name: str, environ: Mapping[str, str]) -> tuple[int, int]:
    if platform_name == "darwin":
        try:
            proc = subprocess.run(
                [
                    "osascript",
                    "-l",
                    "JavaScript",
                    "-e",
                    "ObjC.import('AppKit'); var f = $.NSScreen.mainScreen.frame; JSON.stringify([Math.round(f.size.width), Math.round(f.size.height)]);",
                ],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                arr = json.loads(proc.stdout.strip())
                if isinstance(arr, list) and len(arr) == 2 and int(arr[0]) > 0 and int(arr[1]) > 0:
                    return int(arr[0]), int(arr[1])
        except Exception:  # noqa: BLE001
            pass
    elif platform_name.startswith("linux"):
        if shutil.which("xdpyinfo") and environ.get("DISPLAY"):
            try:
                proc = subprocess.run(
                    ["xdpyinfo"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                    env=dict(environ),
                )
                m = re.search(r"dimensions:\s+(\d+)x(\d+)\s+pixels", proc.stdout or "")
                if m:
                    return int(m.group(1)), int(m.group(2))
            except Exception:  # noqa: BLE001
                pass
    return 1920, 1080


def _try_load_pil():
    try:
        from PIL import Image  # type: ignore[import-not-found]

        return Image
    except Exception:  # noqa: BLE001
        return None


def _encode_pil_image(img: Any, *, use_png: bool, jpeg_quality: int) -> bytes:
    buf = io.BytesIO()
    if use_png:
        img.save(buf, format="PNG", optimize=False)
    else:
        rgb = img.convert("RGB") if getattr(img, "mode", "") != "RGB" else img
        rgb.save(buf, format="JPEG", quality=int(jpeg_quality))
    return buf.getvalue()


class _SystemScreenCapturer:
    def __init__(self, platform_name: str, environ: Mapping[str, str]) -> None:
        self.platform_name = platform_name
        self.environ = dict(environ)
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="agenthub-posix-screen-")
        self._tmp_path = Path(self._tmp_dir.name)
        self._pil_image_mod = _try_load_pil()
        self._mss_instance: Any = None
        if platform_name.startswith("linux") and _has_module("mss"):
            try:
                import mss  # type: ignore[import-not-found]

                self._mss_instance = mss.mss()
            except Exception:  # noqa: BLE001
                self._mss_instance = None

    def close(self) -> None:
        if self._mss_instance is not None:
            try:
                self._mss_instance.close()
            except Exception:  # noqa: BLE001
                pass
            self._mss_instance = None
        try:
            self._tmp_dir.cleanup()
        except Exception:  # noqa: BLE001
            pass

    def capture(self, fallback_w: int, fallback_h: int, *, scale: float, jpeg_quality: int) -> CapturedFrame | None:
        if self.platform_name == "darwin":
            return self._capture_macos(fallback_w, fallback_h, scale=scale, jpeg_quality=jpeg_quality)
        return self._capture_linux(fallback_w, fallback_h, scale=scale, jpeg_quality=jpeg_quality)

    def _capture_macos(self, fallback_w: int, fallback_h: int, *, scale: float, jpeg_quality: int) -> CapturedFrame | None:
        bin_path = _macos_screencapture_path()
        if not bin_path:
            return None
        use_pil = self._pil_image_mod is not None
        shot_ext = "png" if use_pil else "jpg"
        shot_file = self._tmp_path / f"frame.{shot_ext}"
        shot_file.unlink(missing_ok=True)
        proc = subprocess.run(
            [bin_path, "-x", "-t", shot_ext, str(shot_file)],
            capture_output=True,
            timeout=5.0,
            check=False,
            env=self.environ,
        )
        if proc.returncode != 0 or not shot_file.is_file():
            return None
        if use_pil:
            return self._load_with_pil(shot_file, scale=scale)
        if scale < 0.99 and shutil.which("sips"):
            target_w = max(64, int(round(fallback_w * scale)))
            subprocess.run(
                [
                    "sips",
                    "--resampleWidth",
                    str(target_w),
                    "-s",
                    "formatOptions",
                    str(int(jpeg_quality)),
                    str(shot_file),
                ],
                capture_output=True,
                timeout=4.0,
                check=False,
            )
            w = target_w
            h = max(64, int(round(fallback_h * scale)))
        else:
            w, h = fallback_w, fallback_h
        return CapturedFrame(width=w, height=h, jpeg_bytes=shot_file.read_bytes())

    def _capture_linux(self, fallback_w: int, fallback_h: int, *, scale: float, jpeg_quality: int) -> CapturedFrame | None:
        if self._mss_instance is not None and self._pil_image_mod is not None:
            try:
                monitors = self._mss_instance.monitors
                mon = monitors[1] if len(monitors) > 1 else monitors[0]
                raw = self._mss_instance.grab(mon)
                img = self._pil_image_mod.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                return self._prepare_pil_image(img, scale=scale)
            except Exception:  # noqa: BLE001
                pass

        if _has_module("PIL.ImageGrab") and self._pil_image_mod is not None:
            try:
                from PIL import ImageGrab  # type: ignore[import-not-found]

                grabbed = ImageGrab.grab()
                return self._prepare_pil_image(grabbed.convert("RGB"), scale=scale)
            except Exception:  # noqa: BLE001
                pass

        shot_jpg = self._tmp_path / "linux_frame.jpg"
        shot_png = self._tmp_path / "linux_frame.png"
        use_pil = self._pil_image_mod is not None
        target = shot_png if use_pil else shot_jpg
        target.unlink(missing_ok=True)

        commands: list[list[str]] = []
        if shutil.which("scrot"):
            commands.append(["scrot", "--overwrite", "--quality", str(int(jpeg_quality)), str(target)])
        if shutil.which("gnome-screenshot"):
            commands.append(["gnome-screenshot", "-f", str(target)])
        if shutil.which("import"):
            resize_args = ["-resize", f"{int(round(scale * 100))}%"] if (not use_pil and scale < 0.99) else []
            commands.append(["import", "-window", "root", *resize_args, "-quality", str(int(jpeg_quality)), str(target)])

        for cmd in commands:
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=5.0, check=False, env=self.environ)
                if res.returncode == 0 and target.is_file() and target.stat().st_size > 0:
                    if use_pil:
                        return self._load_with_pil(target, scale=scale)
                    w = max(64, int(round(fallback_w * scale))) if ("-resize" in cmd) else fallback_w
                    h = max(64, int(round(fallback_h * scale))) if ("-resize" in cmd) else fallback_h
                    return CapturedFrame(width=w, height=h, jpeg_bytes=target.read_bytes())
            except Exception:  # noqa: BLE001
                continue
        return None

    def _load_with_pil(self, path: Path, *, scale: float) -> CapturedFrame | None:
        if self._pil_image_mod is None:
            return None
        with self._pil_image_mod.open(path) as opened:
            rgb = opened.convert("RGB")
        return self._prepare_pil_image(rgb, scale=scale)

    def _prepare_pil_image(self, rgb_img: Any, *, scale: float) -> CapturedFrame:
        w, h = rgb_img.size
        if scale < 0.99:
            sw = max(64, int(round(w * scale)))
            sh = max(64, int(round(h * scale)))
            resample = getattr(getattr(self._pil_image_mod, "Resampling", self._pil_image_mod), "BILINEAR", 2)
            rgb_img = rgb_img.resize((sw, sh), resample)
            w, h = sw, sh
        return CapturedFrame(width=w, height=h, pil_image=rgb_img)


_VK_TO_X11_KEYSYM: dict[int, str] = {
    0x08: "BackSpace",
    0x09: "Tab",
    0x0D: "Return",
    0x10: "Shift_L",
    0x11: "Control_L",
    0x12: "Alt_L",
    0x1B: "Escape",
    0x20: "space",
    0x21: "Prior",
    0x22: "Next",
    0x23: "End",
    0x24: "Home",
    0x25: "Left",
    0x26: "Up",
    0x27: "Right",
    0x28: "Down",
    0x2D: "Insert",
    0x2E: "Delete",
    0x5B: "Super_L",
    0xA0: "Shift_L",
    0xA1: "Shift_R",
    0xA2: "Control_L",
    0xA3: "Control_R",
    0xA4: "Alt_L",
    0xA5: "Alt_R",
}

_VK_TO_MAC_KEYCODE: dict[int, int] = {
    0x08: 51,   # Delete / Backspace
    0x09: 48,   # Tab
    0x0D: 36,   # Return
    0x1B: 53,   # Escape
    0x20: 49,   # Space
    0x25: 123,  # Left
    0x26: 126,  # Up
    0x27: 124,  # Right
    0x28: 125,  # Down
    0x2E: 117,  # Forward Delete
}


class PosixInputInjector:
    """Injects mouse and keyboard events on Linux (xdotool) and macOS (Quartz / osascript)."""

    def __init__(
        self,
        *,
        platform_name: str,
        environ: Mapping[str, str] | None = None,
        run_cmd: Callable[[list[str]], Any] | None = None,
    ) -> None:
        self.platform_name = platform_name.strip().lower()
        self.environ = dict(os.environ if environ is None else environ)
        self._run_cmd = run_cmd or self._default_run_cmd
        self._xdotool = shutil.which("xdotool")
        self._osascript = shutil.which("osascript")

    def available(self) -> bool:
        if self.platform_name == "darwin":
            return bool(self._osascript)
        if self.platform_name.startswith("linux"):
            return bool(self._xdotool and self.environ.get("DISPLAY"))
        return False

    def _default_run_cmd(self, cmd: list[str]) -> None:
        is_text_type = (
            (len(cmd) >= 2 and cmd[0] == "xdotool" and cmd[1] == "type")
            or (len(cmd) >= 4 and cmd[0] == "osascript" and cmd[1] == "-e" and "on run argv" in cmd[2])
        )
        subprocess.run(
            cmd,
            capture_output=True,
            timeout=TEXT_INPUT_SUBPROCESS_TIMEOUT_SEC if is_text_type else 3.0,
            check=False,
            env=self.environ,
        )

    @staticmethod
    def map_normalized_to_physical(nx: float, ny: float, phys_w: int, phys_h: int) -> tuple[int, int]:
        fnx = _require_finite_float(nx)
        fny = _require_finite_float(ny)
        pw = _parse_optional_int(phys_w, 1)
        ph = _parse_optional_int(phys_h, 1)
        cx = max(0.0, min(1.0, fnx))
        cy = max(0.0, min(1.0, fny))
        px = int(round(cx * max(1, pw - 1)))
        py = int(round(cy * max(1, ph - 1)))
        return px, py

    def inject(self, event: dict[str, Any], *, phys_w: int, phys_h: int) -> bool:
        try:
            if not isinstance(event, Mapping):
                return False
            etype = str(event.get("type") or "").strip().lower()
            if not etype:
                return False
            if self.platform_name == "darwin":
                self._inject_macos(etype, event, phys_w, phys_h)
                return True
            if self.platform_name.startswith("linux"):
                self._inject_linux(etype, event, phys_w, phys_h)
                return True
            return False
        except (ValueError, TypeError, OverflowError, OSError, subprocess.SubprocessError):
            return False

    def _inject_linux(self, etype: str, event: Mapping[str, Any], phys_w: int, phys_h: int) -> None:
        if etype == "mouse_move":
            px, py = self.map_normalized_to_physical(
                _require_finite_float(event.get("nx", 0.5)),
                _require_finite_float(event.get("ny", 0.5)),
                phys_w,
                phys_h,
            )
            self._run_cmd(["xdotool", "mousemove", str(px), str(py)])
            return

        if etype == "mouse_button":
            px, py = self.map_normalized_to_physical(
                _require_finite_float(event.get("nx", 0.5)),
                _require_finite_float(event.get("ny", 0.5)),
                phys_w,
                phys_h,
            )
            btn_name = str(event.get("button") or "left").lower()
            btn_num = "3" if btn_name == "right" else ("2" if btn_name == "middle" else "1")
            action = str(event.get("action") or "down").lower()
            self._run_cmd(["xdotool", "mousemove", str(px), str(py)])
            if action == "dblclick":
                self._run_cmd(["xdotool", "click", "--repeat", "2", btn_num])
            elif action == "click":
                self._run_cmd(["xdotool", "click", btn_num])
            elif action == "up":
                self._run_cmd(["xdotool", "mouseup", btn_num])
            else:
                self._run_cmd(["xdotool", "mousedown", btn_num])
            return

        if etype == "mouse_wheel":
            px, py = self.map_normalized_to_physical(
                _require_finite_float(event.get("nx", 0.5)),
                _require_finite_float(event.get("ny", 0.5)),
                phys_w,
                phys_h,
            )
            dy = _parse_optional_int(event.get("delta_y"), 0)
            if dy != 0:
                self._run_cmd(["xdotool", "mousemove", str(px), str(py)])
                btn = "4" if dy > 0 else "5"
                steps = max(1, min(6, abs(dy) // 120 or 1))
                self._run_cmd(["xdotool", "click", "--repeat", str(steps), btn])
            return

        if etype == "key_event":
            vk = _parse_optional_int(event.get("vk"), 0)
            key_str = str(event.get("key") or "").replace("\x00", "")
            action = str(event.get("action") or "down").lower()
            keysym = _VK_TO_X11_KEYSYM.get(vk)
            if not keysym:
                if len(key_str) == 1 and key_str.isalnum():
                    keysym = key_str.lower()
                elif 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
                    keysym = chr(vk).lower()
            if keysym:
                subcmd = "keyup" if action == "up" else "keydown"
                self._run_cmd(["xdotool", subcmd, keysym])
            return

        if etype == "key_combo":
            combo = str(event.get("combo") or "").strip().lower()
            combo_map = {
                "alt_tab": "alt+Tab",
                "win": "Super_L",
                "win_d": "Super_L+d",
                "win_l": "Super_L+l",
                "ctrl_shift_esc": "ctrl+shift+Escape",
            }
            mapped = combo_map.get(combo)
            if mapped:
                self._run_cmd(["xdotool", "key", mapped])
            return

        if etype == "text_input":
            text = str(event.get("text") or "").replace("\x00", "")[:2000]
            for idx in range(0, len(text), TEXT_INPUT_CHUNK_SIZE):
                chunk = text[idx : idx + TEXT_INPUT_CHUNK_SIZE]
                if chunk:
                    self._run_cmd(["xdotool", "type", "--clearmodifiers", "--delay", "2", "--", chunk])

    def _inject_macos(self, etype: str, event: Mapping[str, Any], phys_w: int, phys_h: int) -> None:
        if etype in {"mouse_move", "mouse_button", "mouse_wheel"}:
            px, py = self.map_normalized_to_physical(
                _require_finite_float(event.get("nx", 0.5)),
                _require_finite_float(event.get("ny", 0.5)),
                phys_w,
                phys_h,
            )
            btn_name = str(event.get("button") or "left").lower()
            action = str(event.get("action") or "down").lower()
            dy = _parse_optional_int(event.get("delta_y"), 0)
            jxa = self._build_macos_quartz_mouse_jxa(etype, px, py, btn_name, action, dy)
            if jxa:
                self._run_cmd(["osascript", "-l", "JavaScript", "-e", jxa])
            return

        if etype == "key_event":
            action = str(event.get("action") or "down").lower()
            if action == "up":
                return
            vk = _parse_optional_int(event.get("vk"), 0)
            key_str = str(event.get("key") or "").replace("\x00", "")
            if vk in _VK_TO_MAC_KEYCODE:
                kc = _VK_TO_MAC_KEYCODE[vk]
                self._run_cmd(
                    ["osascript", "-e", f'tell application "System Events" to key code {kc}']
                )
            elif len(key_str) == 1 and ord(key_str) >= 32:
                self._run_cmd(
                    [
                        "osascript",
                        "-e",
                        'on run argv\ntell application "System Events" to keystroke (item 1 of argv)\nend run',
                        key_str,
                    ]
                )
            return

        if etype == "key_combo":
            combo = str(event.get("combo") or "").strip().lower()
            if combo == "alt_tab":
                self._run_cmd(
                    ["osascript", "-e", 'tell application "System Events" to key code 48 using {command down}']
                )
            elif combo == "win_l":
                self._run_cmd(
                    [
                        "osascript",
                        "-e",
                        'tell application "System Events" to keystroke "q" using {control down, command down}',
                    ]
                )
            return

        if etype == "text_input":
            text = str(event.get("text") or "").replace("\x00", "")[:2000]
            for idx in range(0, len(text), TEXT_INPUT_CHUNK_SIZE):
                chunk = text[idx : idx + TEXT_INPUT_CHUNK_SIZE]
                if chunk:
                    self._run_cmd(
                        [
                            "osascript",
                            "-e",
                            'on run argv\ntell application "System Events" to keystroke (item 1 of argv)\nend run',
                            chunk,
                        ]
                    )

    @staticmethod
    def _build_macos_quartz_mouse_jxa(
        etype: str,
        px: int,
        py: int,
        btn_name: str,
        action: str,
        dy: int,
    ) -> str:
        if etype == "mouse_move":
            return (
                "ObjC.import('ApplicationServices');"
                f"var pt={{x:{px},y:{py}}};"
                "var ev=$.CGEventCreateMouseEvent(null,$.kCGEventMouseMoved,pt,$.kCGMouseButtonLeft);"
                "$.CGEventPost($.kCGHIDEventTap,ev);"
            )
        if etype == "mouse_wheel" and dy != 0:
            ticks = max(-10, min(10, int(dy // 40) or (1 if dy > 0 else -1)))
            return (
                "ObjC.import('ApplicationServices');"
                f"var ev=$.CGEventCreateScrollWheelEvent(null,$.kCGScrollEventUnitLine,1,{ticks});"
                "$.CGEventPost($.kCGHIDEventTap,ev);"
            )
        is_right = btn_name == "right"
        down_const = "$.kCGEventRightMouseDown" if is_right else "$.kCGEventLeftMouseDown"
        up_const = "$.kCGEventRightMouseUp" if is_right else "$.kCGEventLeftMouseUp"
        btn_const = "$.kCGMouseButtonRight" if is_right else "$.kCGMouseButtonLeft"
        steps: list[str] = [
            "ObjC.import('ApplicationServices');",
            f"var pt={{x:{px},y:{py}}};",
        ]
        if action in {"down", "click", "dblclick"}:
            steps.append(
                f"$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,{down_const},pt,{btn_const}));"
            )
        if action in {"up", "click", "dblclick"}:
            steps.append(
                f"$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,{up_const},pt,{btn_const}));"
            )
        if action == "dblclick":
            steps.append(
                f"$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,{down_const},pt,{btn_const}));"
            )
            steps.append(
                f"$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,{up_const},pt,{btn_const}));"
            )
        return "".join(steps)


def _compute_pil_dirty_cells(curr_img: Any, prev_bytes: bytes | None) -> tuple[list[tuple[int, int, int, int]], bytes]:
    w, h = curr_img.size
    curr_bytes = curr_img.tobytes()
    if prev_bytes is None or len(prev_bytes) != len(curr_bytes):
        return [(0, 0, w, h)], curr_bytes
    if curr_bytes == prev_bytes:
        return [], curr_bytes

    cell_w = max(1, (w + GRID_COLS - 1) // GRID_COLS)
    cell_h = max(1, (h + GRID_ROWS - 1) // GRID_ROWS)
    stride = w * 3
    mv_cur = memoryview(curr_bytes)
    mv_prv = memoryview(prev_bytes)
    dirty_rects: list[tuple[int, int, int, int]] = []

    for gy in range(GRID_ROWS):
        y0 = gy * cell_h
        if y0 >= h:
            break
        y1 = min(h, y0 + cell_h)
        gx = 0
        while gx < GRID_COLS:
            x0 = gx * cell_w
            if x0 >= w:
                break
            x1 = min(w, x0 + cell_w)
            changed = False
            b0 = x0 * 3
            b1 = x1 * 3
            for row in range(y0, y1):
                base = row * stride
                if mv_cur[base + b0 : base + b1] != mv_prv[base + b0 : base + b1]:
                    changed = True
                    break
            if not changed:
                gx += 1
                continue
            start_gx = gx
            gx += 1
            while gx < GRID_COLS:
                nx0 = gx * cell_w
                if nx0 >= w:
                    break
                nx1 = min(w, nx0 + cell_w)
                nb0 = nx0 * 3
                nb1 = nx1 * 3
                n_changed = False
                for row in range(y0, y1):
                    base = row * stride
                    if mv_cur[base + nb0 : base + nb1] != mv_prv[base + nb0 : base + nb1]:
                        n_changed = True
                        break
                if not n_changed:
                    break
                gx += 1
            rx = start_gx * cell_w
            rw = min(w - rx, (gx - start_gx) * cell_w)
            dirty_rects.append((rx, y0, rw, y1 - y0))

    return dirty_rects, curr_bytes


class PosixDesktopAgent:
    """Event-driven zero-idle AHRF v1 session runner for macOS and Linux."""

    def __init__(
        self,
        *,
        ws: Any,
        mode: str,
        platform_name: str | None = None,
        environ: Mapping[str, str] | None = None,
        physical_size: tuple[int, int] | None = None,
        capture_fn: Callable[[int, int, float, int], CapturedFrame | None] | None = None,
        input_injector: PosixInputInjector | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.ws = ws
        self.mode = str(mode or "view").strip().lower()
        self.platform_name = (platform_name if platform_name is not None else sys.platform).strip().lower()
        self.environ = dict(os.environ if environ is None else environ)
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.phys_w, self.phys_h = (
            physical_size
            if physical_size is not None
            else _probe_display_dimensions(self.platform_name, self.environ)
        )
        self._sys_capturer: _SystemScreenCapturer | None = None
        if capture_fn is not None:
            self._capture_fn = capture_fn
        else:
            self._sys_capturer = _SystemScreenCapturer(self.platform_name, self.environ)
            self._capture_fn = lambda w, h, scale, q: self._sys_capturer.capture(  # type: ignore[union-attr]
                w, h, scale=scale, jpeg_quality=q
            )
        self.injector = input_injector or PosixInputInjector(
            platform_name=self.platform_name, environ=self.environ
        )

        self._state_lock = threading.Lock()
        self.quality_mode = "auto"
        self.effective_quality = "sharp"
        self.rtt_ms: float | None = None
        self.full_frame_tiles = False
        self.clipboard_enabled = False
        self.force_keyframe = True
        self.last_sent_seq = 0
        self.last_acked_seq = 0
        self.last_frame_sent_mono = 0.0
        self._sent_ts_by_seq: dict[int, int] = {}

    def close(self) -> None:
        self.stop_event.set()
        if self._sys_capturer is not None:
            self._sys_capturer.close()

    def _now_ms(self) -> int:
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def handle_control_message(self, msg: dict[str, Any]) -> None:
        mtype = str(msg.get("type") or "").strip().lower()
        if not mtype:
            return

        if mtype == "ping":
            self.ws.send_text(json.dumps({"type": "pong", "client_ts": msg.get("client_ts")}))
            return

        if mtype == "ack":
            raw_seq = msg.get("frame_seq")
            if isinstance(raw_seq, int) and not isinstance(raw_seq, bool):
                now_ms = self._now_ms()
                raw_cap_ts = msg.get("capture_ts_ms")
                with self._state_lock:
                    if raw_seq > self.last_acked_seq:
                        self.last_acked_seq = raw_seq
                    ref_ts = (
                        int(raw_cap_ts) & 0xFFFFFFFF
                        if isinstance(raw_cap_ts, (int, float)) and not isinstance(raw_cap_ts, bool)
                        else self._sent_ts_by_seq.pop(raw_seq, None)
                    )
                    self._sent_ts_by_seq.pop(raw_seq, None)
                    if ref_ts is not None:
                        sample = float((now_ms - ref_ts) & 0xFFFFFFFF)
                        if 0.0 <= sample <= 30_000.0:
                            self.rtt_ms = sample if self.rtt_ms is None else (self.rtt_ms * 0.65 + sample * 0.35)
                            next_eff = resolve_effective_quality(
                                self.quality_mode, self.effective_quality, self.rtt_ms
                            )
                            if next_eff != self.effective_quality:
                                self.effective_quality = next_eff
                                self.force_keyframe = True
            return

        if mtype == "request_keyframe":
            with self._state_lock:
                self.last_acked_seq = self.last_sent_seq
                self.force_keyframe = True
            return

        if mtype in {"quality_mode", "set_quality", "set_profile"}:
            raw_q = msg.get("mode") if mtype == "quality_mode" else (
                msg.get("profile") or msg.get("quality") or msg.get("mode")
            )
            norm_q = normalize_quality_mode(raw_q)
            with self._state_lock:
                self.quality_mode = norm_q
                next_eff = resolve_effective_quality(norm_q, self.effective_quality, self.rtt_ms)
                if next_eff != self.effective_quality:
                    self.effective_quality = next_eff
                    self.force_keyframe = True
            return

        if mtype == "client_profile":
            ff = msg.get("full_frame_tiles")
            if isinstance(ff, bool):
                with self._state_lock:
                    if self.full_frame_tiles != ff:
                        self.full_frame_tiles = ff
                        self.force_keyframe = True
            return

        # Strict defense-in-depth view-only input block
        if self.mode not in {"control", "unattended"}:
            return
        if not is_control_event_allowed(
            msg,
            mode=self.mode,
            is_secure_desktop=False,
            clipboard_enabled=self.clipboard_enabled,
        ):
            return
        self.injector.inject(msg, phys_w=self.phys_w, phys_h=self.phys_h)

    def _drain_inbound(self, wait_seconds: float) -> None:
        deadline = time.monotonic() + max(0.005, wait_seconds)
        while not self.stop_event.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            try:
                kind, payload = self.ws.recv(timeout=min(rem, 0.04))
            except WebSocketTimeoutError:
                continue
            except WebSocketError:
                self.stop_event.set()
                return
            if kind == "close":
                self.stop_event.set()
                return
            if kind == "text" and isinstance(payload, str):
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    try:
                        self.handle_control_message(parsed)
                    except WebSocketError:
                        self.stop_event.set()
                        return

    def run(self, *, max_frames: int | None = None) -> None:
        allow_input = self.mode in {"control", "unattended"} and self.injector.available()
        desktop_name = (
            "Aqua"
            if self.platform_name == "darwin"
            else ("Wayland" if self.environ.get("WAYLAND_DISPLAY") and not self.environ.get("DISPLAY") else "X11")
        )
        hello = {
            "type": "hello",
            "monitors": [
                {
                    "index": 0,
                    "name": f"{desktop_name}-0",
                    "width": self.phys_w,
                    "height": self.phys_h,
                    "primary": True,
                }
            ],
            "desktop_name": desktop_name,
            "is_secure_desktop": False,
            "capabilities": {
                "uac_secure_desktop": False,
                "send_sas": False,
                "input_control": allow_input,
                "laser_pointer": True,
                "clipboard": False,
            },
        }
        self.ws.send_text(json.dumps(hello))

        prev_rgb_bytes: bytes | None = None
        prev_jpeg_digest: bytes | None = None
        last_pil_img: Any = None
        pending_polish_rects: list[tuple[int, int, int, int]] = []
        last_motion_mono = 0.0
        active_tier = "sharp"
        emitted_frames = 0

        try:
            while not self.stop_event.is_set():
                if max_frames is not None and emitted_frames >= max_frames:
                    break

                now_mono = time.monotonic()
                with self._state_lock:
                    in_flight = self.last_sent_seq - self.last_acked_seq
                    last_sent_mono = self.last_frame_sent_mono
                    tier = resolve_effective_quality(self.quality_mode, self.effective_quality, self.rtt_ms)
                    self.effective_quality = tier
                    full_frame_only = self.full_frame_tiles
                    force_kf = self.force_keyframe

                if tier != active_tier:
                    active_tier = tier
                    force_kf = True
                    prev_rgb_bytes = None
                    prev_jpeg_digest = None
                    pending_polish_rects = []

                min_interval = (
                    SMOOTH_MIN_FRAME_INTERVAL_SEC
                    if tier == "smooth"
                    else (
                        MOBILE_FULL_FRAME_MIN_INTERVAL_SEC
                        if full_frame_only
                        else SHARP_MIN_FRAME_INTERVAL_SEC
                    )
                )
                elapsed_since_last = now_mono - last_sent_mono
                if elapsed_since_last < min_interval and not force_kf:
                    self._drain_inbound(min_interval - elapsed_since_last)
                    continue

                # 2-frame sliding window flow control
                if in_flight >= 2 and (now_mono - last_sent_mono) < 0.45:
                    self._drain_inbound(0.02)
                    continue

                scale = SMOOTH_SCALE_FACTOR if tier == "smooth" else 1.0
                jpeg_q = SMOOTH_JPEG_QUALITY if tier == "smooth" else SHARP_JPEG_QUALITY
                captured = self._capture_fn(self.phys_w, self.phys_h, scale, jpeg_q)
                if captured is None:
                    err_code = (
                        "MACOS_SCREEN_RECORDING_DENIED"
                        if self.platform_name == "darwin"
                        else "POSIX_SCREEN_CAPTURE_FAILED"
                    )
                    err_msg = (
                        "请在 macOS 系统设置 → 隐私与安全性 → 录屏 中允许 AgentHub Worker"
                        if self.platform_name == "darwin"
                        else "无法采集当前桌面画面，请确认图形会话与截屏组件已授权"
                    )
                    self.ws.send_text(json.dumps({"type": "error", "code": err_code, "message": err_msg}))
                    break

                stream_w = max(1, int(captured.width))
                stream_h = max(1, int(captured.height))
                flags = FLAG_CURSOR_VISIBLE | (FLAG_INPUT_ENABLED if self.mode in {"control", "unattended"} else 0)
                cap_ts_ms = self._now_ms()

                pkt: bytes | None = None
                if captured.pil_image is not None:
                    pil_img = captured.pil_image
                    last_pil_img = pil_img
                    if force_kf or full_frame_only:
                        dirty_rects, prev_rgb_bytes = _compute_pil_dirty_cells(
                            pil_img, None if force_kf else prev_rgb_bytes
                        )
                        if force_kf or dirty_rects:
                            with self._state_lock:
                                self.force_keyframe = False
                                self.last_sent_seq += 1
                                seq = self.last_sent_seq
                                self.last_frame_sent_mono = time.monotonic()
                                self._sent_ts_by_seq[seq] = cap_ts_ms
                                if len(self._sent_ts_by_seq) > 64:
                                    oldest = next(iter(self._sent_ts_by_seq))
                                    self._sent_ts_by_seq.pop(oldest, None)
                            jpg_data = _encode_pil_image(pil_img, use_png=False, jpeg_quality=jpeg_q)
                            pending_polish_rects = (
                                [(0, 0, stream_w, stream_h)]
                                if (tier == "sharp" and not full_frame_only)
                                else []
                            )
                            last_motion_mono = time.monotonic()
                            pkt = pack_ahrf_frame(
                                kind=KIND_KEYFRAME_FULL,
                                flags=flags,
                                monitor_index=0,
                                frame_seq=seq,
                                screen_w=stream_w,
                                screen_h=stream_h,
                                cursor_x=captured.cursor_x,
                                cursor_y=captured.cursor_y,
                                capture_ts_ms=cap_ts_ms,
                                tiles=[AhrfTile(x=0, y=0, w=stream_w, h=stream_h, codec=CODEC_JPEG, payload=jpg_data)],
                            )
                    else:
                        dirty_rects, prev_rgb_bytes = _compute_pil_dirty_cells(pil_img, prev_rgb_bytes)
                        if dirty_rects:
                            tiles: list[AhrfTile] = []
                            for rx, ry, rw, rh in dirty_rects:
                                crop = pil_img.crop((rx, ry, rx + rw, ry + rh))
                                jpg_tile = _encode_pil_image(crop, use_png=False, jpeg_quality=jpeg_q)
                                tiles.append(AhrfTile(x=rx, y=ry, w=rw, h=rh, codec=CODEC_JPEG, payload=jpg_tile))
                            if tier == "sharp":
                                pending_polish_rects = dirty_rects
                            else:
                                pending_polish_rects = []
                            last_motion_mono = time.monotonic()
                            with self._state_lock:
                                self.last_sent_seq += 1
                                seq = self.last_sent_seq
                                self.last_frame_sent_mono = time.monotonic()
                                self._sent_ts_by_seq[seq] = cap_ts_ms
                            pkt = pack_ahrf_frame(
                                kind=KIND_DIRTY_TILES,
                                flags=flags,
                                monitor_index=0,
                                frame_seq=seq,
                                screen_w=stream_w,
                                screen_h=stream_h,
                                cursor_x=captured.cursor_x,
                                cursor_y=captured.cursor_y,
                                capture_ts_ms=cap_ts_ms,
                                tiles=tiles,
                            )
                        elif (
                            tier == "sharp"
                            and pending_polish_rects
                            and last_pil_img is not None
                            and (time.monotonic() - last_motion_mono) * 1000.0 >= POLISH_DELAY_MS
                        ):
                            polish_tiles: list[AhrfTile] = []
                            for rx, ry, rw, rh in pending_polish_rects:
                                crop = last_pil_img.crop((rx, ry, rx + rw, ry + rh))
                                png_tile = _encode_pil_image(crop, use_png=True, jpeg_quality=100)
                                polish_tiles.append(
                                    AhrfTile(x=rx, y=ry, w=rw, h=rh, codec=CODEC_PNG, payload=png_tile)
                                )
                            pending_polish_rects = []
                            with self._state_lock:
                                self.last_sent_seq += 1
                                seq = self.last_sent_seq
                                self.last_frame_sent_mono = time.monotonic()
                                self._sent_ts_by_seq[seq] = cap_ts_ms
                            pkt = pack_ahrf_frame(
                                kind=KIND_LOSSLESS_POLISH,
                                flags=flags,
                                monitor_index=0,
                                frame_seq=seq,
                                screen_w=stream_w,
                                screen_h=stream_h,
                                cursor_x=captured.cursor_x,
                                cursor_y=captured.cursor_y,
                                capture_ts_ms=cap_ts_ms,
                                tiles=polish_tiles,
                            )
                else:
                    raw_payload = captured.jpeg_bytes or captured.png_bytes or b""
                    codec = CODEC_JPEG if captured.jpeg_bytes is not None else CODEC_PNG
                    if raw_payload and (force_kf or raw_payload != prev_jpeg_digest):
                        prev_jpeg_digest = raw_payload
                        with self._state_lock:
                            self.force_keyframe = False
                            self.last_sent_seq += 1
                            seq = self.last_sent_seq
                            self.last_frame_sent_mono = time.monotonic()
                            self._sent_ts_by_seq[seq] = cap_ts_ms
                        pkt = pack_ahrf_frame(
                            kind=KIND_KEYFRAME_FULL,
                            flags=flags,
                            monitor_index=0,
                            frame_seq=seq,
                            screen_w=stream_w,
                            screen_h=stream_h,
                            cursor_x=captured.cursor_x,
                            cursor_y=captured.cursor_y,
                            capture_ts_ms=cap_ts_ms,
                            tiles=[AhrfTile(x=0, y=0, w=stream_w, h=stream_h, codec=codec, payload=raw_payload)],
                        )

                if pkt is not None:
                    self.ws.send_binary(pkt)
                    emitted_frames += 1

                self._drain_inbound(0.025)
        finally:
            self.close()


def run_posix_desktop_session(
    ws_url: str,
    *,
    mode: str,
    stop_event: threading.Event,
    trust_env: bool = False,
    register_stop_cb: Callable[[Callable[[], None]], bool] | None = None,
) -> None:
    """Connect and run the on-demand POSIX AHRF v1 desktop agent until stopped."""
    ws = connect_websocket(ws_url, connect_timeout=10.0, trust_env=trust_env)
    agent = PosixDesktopAgent(ws=ws, mode=mode, stop_event=stop_event)

    def _stop_all() -> None:
        agent.close()
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass

    if register_stop_cb is not None and not register_stop_cb(_stop_all):
        _stop_all()
        return

    try:
        agent.run()
    finally:
        _stop_all()
