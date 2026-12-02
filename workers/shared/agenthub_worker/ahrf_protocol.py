from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import struct
from typing import Any

AHRF_MAGIC = b"AHRF"
AHRF_VERSION = 1

KIND_KEYFRAME_FULL = 1
KIND_DIRTY_TILES = 2
KIND_LOSSLESS_POLISH = 3
KIND_CURSOR_ONLY = 4
VALID_FRAME_KINDS = frozenset(
    {
        KIND_KEYFRAME_FULL,
        KIND_DIRTY_TILES,
        KIND_LOSSLESS_POLISH,
        KIND_CURSOR_ONLY,
    }
)

FLAG_CURSOR_VISIBLE = 0x01
FLAG_IS_SECURE_DESKTOP = 0x02
FLAG_UAC_ELEVATION_NEEDED = 0x04
FLAG_INPUT_ENABLED = 0x08

CODEC_JPEG = 1
CODEC_PNG = 2
VALID_TILE_CODECS = frozenset({CODEC_JPEG, CODEC_PNG})

# 26-byte Big-Endian frame header:
# magic(4s) version(B) kind(B) flags(B) monitor_index(B)
# frame_seq(I) screen_w(H) screen_h(H) cursor_x(h) cursor_y(h) tile_count(H) capture_ts_ms(I)
AHRF_HEADER_STRUCT = struct.Struct(">4sBBBBIHHhhHI")
AHRF_HEADER_SIZE = AHRF_HEADER_STRUCT.size  # 26 bytes

# 14-byte Big-Endian tile header:
# x(H) y(H) w(H) h(H) codec(B) reserved(B) payload_len(I)
AHRF_TILE_STRUCT = struct.Struct(">HHHHBBI")
AHRF_TILE_HEADER_SIZE = AHRF_TILE_STRUCT.size  # 14 bytes

assert AHRF_HEADER_SIZE == 26
assert AHRF_TILE_HEADER_SIZE == 14

VIEW_ALLOWED_EVENTS = frozenset(
    {
        "ack",
        "ping",
        "pong",
        "request_keyframe",
        "select_monitor",
        "set_monitor",
        "set_quality",
        "set_profile",
        "quality_profile",
        "pointer_laser",
        "laser_pointer",
    }
)

INTERACTIVE_INPUT_EVENTS = frozenset(
    {
        "mouse_move",
        "mouse_button",
        "mouse_down",
        "mouse_up",
        "mouse_click",
        "mouse_dblclick",
        "mouse_wheel",
        "wheel",
        "key_event",
        "key_combo",
        "text_input",
        "send_sas",
        "set_clipboard_sync",
    }
)

CLIPBOARD_EVENTS = frozenset(
    {
        "clipboard_get",
        "clipboard_set",
        "clipboard_pull",
        "clipboard_push",
    }
)

VALID_ASSIST_MODES = frozenset({"view", "control", "unattended"})


@dataclass(frozen=True, slots=True)
class AhrfTile:
    x: int
    y: int
    w: int
    h: int
    codec: int
    payload: bytes
    reserved: int = 0


def _clamp_i16(value: int) -> int:
    ivalue = int(value)
    if ivalue < -32768:
        return -32768
    if ivalue > 32767:
        return 32767
    return ivalue


def _validate_u16(value: int, field_name: str) -> int:
    ivalue = int(value)
    if ivalue < 0 or ivalue > 0xFFFF:
        raise ValueError(f"{field_name} out of uint16 range: {value}")
    return ivalue


def _validate_u8(value: int, field_name: str) -> int:
    ivalue = int(value)
    if ivalue < 0 or ivalue > 0xFF:
        raise ValueError(f"{field_name} out of uint8 range: {value}")
    return ivalue


def _coerce_tile(raw: AhrfTile | Mapping[str, Any]) -> AhrfTile:
    if isinstance(raw, AhrfTile):
        payload = raw.payload if isinstance(raw.payload, bytes) else bytes(raw.payload)
        return AhrfTile(
            x=raw.x,
            y=raw.y,
            w=raw.w,
            h=raw.h,
            codec=raw.codec,
            payload=payload,
            reserved=raw.reserved,
        )
    if isinstance(raw, Mapping):
        raw_payload = raw["payload"]
        payload = raw_payload if isinstance(raw_payload, bytes) else bytes(raw_payload)
        return AhrfTile(
            x=int(raw["x"]),
            y=int(raw["y"]),
            w=int(raw["w"]),
            h=int(raw["h"]),
            codec=int(raw["codec"]),
            payload=payload,
            reserved=int(raw.get("reserved", 0)),
        )
    raise TypeError(f"Unsupported tile entry type: {type(raw).__name__}")


def pack_ahrf_frame(
    *,
    kind: int,
    flags: int = 0,
    monitor_index: int = 0,
    frame_seq: int = 0,
    screen_w: int,
    screen_h: int,
    cursor_x: int = 0,
    cursor_y: int = 0,
    capture_ts_ms: int = 0,
    tiles: Sequence[AhrfTile | Mapping[str, Any]] = (),
) -> bytes:
    """Pack an AHRF v1 Big-Endian binary frame."""
    ikind = _validate_u8(kind, "kind")
    if ikind not in VALID_FRAME_KINDS:
        raise ValueError(f"Invalid AHRF frame kind: {kind}")

    iflags = _validate_u8(flags, "flags")
    imonitor = _validate_u8(monitor_index, "monitor_index")
    iscreen_w = _validate_u16(screen_w, "screen_w")
    iscreen_h = _validate_u16(screen_h, "screen_h")
    icursor_x = _clamp_i16(cursor_x)
    icursor_y = _clamp_i16(cursor_y)
    iframe_seq = int(frame_seq) & 0xFFFFFFFF
    icapture_ts = int(capture_ts_ms) & 0xFFFFFFFF

    coerced_tiles = [_coerce_tile(item) for item in tiles]
    tile_count = _validate_u16(len(coerced_tiles), "tile_count")
    if ikind == KIND_CURSOR_ONLY and tile_count != 0:
        raise ValueError("CURSOR_ONLY frame must have tile_count == 0")

    parts: list[bytes] = [
        AHRF_HEADER_STRUCT.pack(
            AHRF_MAGIC,
            AHRF_VERSION,
            ikind,
            iflags,
            imonitor,
            iframe_seq,
            iscreen_w,
            iscreen_h,
            icursor_x,
            icursor_y,
            tile_count,
            icapture_ts,
        )
    ]

    for tile in coerced_tiles:
        tx = _validate_u16(tile.x, "tile.x")
        ty = _validate_u16(tile.y, "tile.y")
        tw = _validate_u16(tile.w, "tile.w")
        th = _validate_u16(tile.h, "tile.h")
        if tw == 0 or th == 0:
            raise ValueError("Tile width and height must be positive")
        tcodec = _validate_u8(tile.codec, "tile.codec")
        if tcodec not in VALID_TILE_CODECS:
            raise ValueError(f"Invalid AHRF tile codec: {tile.codec}")
        treserved = _validate_u8(tile.reserved, "tile.reserved")
        payload_len = len(tile.payload)
        if payload_len > 0xFFFFFFFF:
            raise ValueError("Tile payload exceeds uint32 maximum")
        parts.append(AHRF_TILE_STRUCT.pack(tx, ty, tw, th, tcodec, treserved, payload_len))
        parts.append(tile.payload)

    return b"".join(parts)


def unpack_ahrf_frame(data: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Unpack and validate an AHRF v1 Big-Endian binary frame."""
    view = memoryview(data)
    total_len = len(view)
    if total_len < AHRF_HEADER_SIZE:
        raise ValueError(f"AHRF frame truncated: {total_len} < {AHRF_HEADER_SIZE} bytes")

    (
        magic,
        version,
        kind,
        flags,
        monitor_index,
        frame_seq,
        screen_w,
        screen_h,
        cursor_x,
        cursor_y,
        tile_count,
        capture_ts_ms,
    ) = AHRF_HEADER_STRUCT.unpack_from(view, 0)

    if magic != AHRF_MAGIC:
        raise ValueError(f"Invalid AHRF magic: {magic!r}")
    if version != AHRF_VERSION:
        raise ValueError(f"Unsupported AHRF version: {version}")
    if kind not in VALID_FRAME_KINDS:
        raise ValueError(f"Invalid AHRF frame kind: {kind}")
    if kind == KIND_CURSOR_ONLY and tile_count != 0:
        raise ValueError("CURSOR_ONLY frame cannot carry tiles")

    offset = AHRF_HEADER_SIZE
    tiles: list[dict[str, Any]] = []
    for index in range(tile_count):
        if offset + AHRF_TILE_HEADER_SIZE > total_len:
            raise ValueError(f"AHRF tile #{index} header truncated at offset {offset}")
        tx, ty, tw, th, codec, reserved, payload_len = AHRF_TILE_STRUCT.unpack_from(view, offset)
        offset += AHRF_TILE_HEADER_SIZE
        if codec not in VALID_TILE_CODECS:
            raise ValueError(f"Invalid AHRF tile #{index} codec: {codec}")
        if tw == 0 or th == 0:
            raise ValueError(f"Invalid zero-sized AHRF tile #{index}: {tw}x{th}")
        end = offset + payload_len
        if end > total_len:
            raise ValueError(f"AHRF tile #{index} payload truncated: need {payload_len}, have {total_len - offset}")
        tiles.append(
            {
                "x": tx,
                "y": ty,
                "w": tw,
                "h": th,
                "codec": codec,
                "reserved": reserved,
                "payload_len": payload_len,
                "payload": bytes(view[offset:end]),
            }
        )
        offset = end

    if offset != total_len:
        raise ValueError(f"AHRF frame has {total_len - offset} unexpected trailing bytes")

    return {
        "magic": "AHRF",
        "version": version,
        "kind": kind,
        "flags": flags,
        "cursor_visible": bool(flags & FLAG_CURSOR_VISIBLE),
        "is_secure_desktop": bool(flags & FLAG_IS_SECURE_DESKTOP),
        "uac_elevation_needed": bool(flags & FLAG_UAC_ELEVATION_NEEDED),
        "input_enabled": bool(flags & FLAG_INPUT_ENABLED),
        "monitor_index": monitor_index,
        "frame_seq": frame_seq,
        "screen_w": screen_w,
        "screen_h": screen_h,
        "cursor_x": cursor_x,
        "cursor_y": cursor_y,
        "tile_count": tile_count,
        "capture_ts_ms": capture_ts_ms,
        "tiles": tiles,
    }


def is_control_event_allowed(
    event: dict[str, Any],
    *,
    mode: str,
    is_secure_desktop: bool,
    clipboard_enabled: bool,
) -> bool:
    """Defense-in-depth worker-side input and clipboard firewall."""
    if not isinstance(event, dict):
        return False
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in VALID_ASSIST_MODES:
        return False

    event_type = str(event.get("type") or "").strip().lower()
    if not event_type:
        return False

    if event_type in VIEW_ALLOWED_EVENTS:
        return True

    if normalized_mode == "view":
        return False

    if event_type in CLIPBOARD_EVENTS:
        return bool(clipboard_enabled and not is_secure_desktop)

    if event_type in INTERACTIVE_INPUT_EVENTS:
        return True

    return False
