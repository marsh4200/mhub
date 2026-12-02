"""IR code helpers shared by the IR remotes and the custom IR screens.

The MHUB sends Pronto hex. Broadlink codes (what most code libraries use) are
converted to Pronto here.
"""
from __future__ import annotations

import base64
import binascii
import re

from homeassistant.exceptions import HomeAssistantError

# Broadlink hardware timings: ticks of ~32.84 µs (python-broadlink's value).
_BROADLINK_TICK_US = 269 / 8192 * 1000
# SmartIR (and other LIRC/Pronto -> Broadlink converters) write ticks as
# int(µs * 269 / 8192), i.e. ~30.45 µs per tick, and put the 0x0D 0x05 trailer
# *after* the counted pulse data. Those packets are decoded with the exact
# inverse so the code file's original timings come back, not 7-8% longer.
_LIRC_TICK_US = 8192 / 269
_TRAILER = b"\x0d\x05"
_BROADLINK_IR = 0x26
# Pronto "learned" code at 38 kHz (the usual consumer IR carrier).
_PRONTO_FREQ_WORD = 0x006D
_PRONTO_FREQ_HZ = 1_000_000 / (_PRONTO_FREQ_WORD * 0.241246)
_PRONTO_WORD = re.compile(r"^[0-9a-fA-F]{4}$")

def _normalise_pronto(code: str) -> str | None:
    """Return a clean Pronto string, or None if ``code`` isn't Pronto hex."""
    words = code.replace(",", " ").split()
    if len(words) < 6 or words[0] != "0000" or not all(_PRONTO_WORD.match(w) for w in words):
        return None
    # Keep the code exactly as pasted (only tidy the spacing).
    return " ".join(words)


def _broadlink_to_durations(data: bytes) -> tuple[list[float], int]:
    """Decode a Broadlink IR packet into (durations in µs, extra repeats)."""
    if len(data) < 4 or data[0] != _BROADLINK_IR:
        raise ValueError("not a Broadlink IR code (RF codes can't be sent over IR)")
    repeats = data[1]
    length = int.from_bytes(data[2:4], "little")
    end = min(4 + length, len(data))
    converted = data[end:end + 2] == _TRAILER
    index = 4
    ticks: list[int] = []
    while index < end:
        value = data[index]
        index += 1
        if value == 0:
            value = int.from_bytes(data[index:index + 2], "big")
            index += 2
        ticks.append(value)
    if converted:
        # int() rounded each value down; add half a tick to land in the middle.
        durations = [(t + 0.5) * _LIRC_TICK_US for t in ticks]
    else:
        durations = [t * _BROADLINK_TICK_US for t in ticks]
    if len(durations) < 2:
        raise ValueError("Broadlink code has no timings")
    return durations, repeats


def _durations_to_pronto(durations: list[float]) -> str:
    """Encode on/off durations (µs) as a one-shot 38 kHz Pronto code."""
    cycles = [max(1, min(0xFFFF, round(us * _PRONTO_FREQ_HZ / 1_000_000))) for us in durations]
    if len(cycles) % 2:
        # Pronto needs on/off pairs; close with a 100 ms gap.
        cycles.append(round(100_000 * _PRONTO_FREQ_HZ / 1_000_000))
    words = [0x0000, _PRONTO_FREQ_WORD, len(cycles) // 2, 0x0000, *cycles]
    return " ".join(f"{w:04X}" for w in words)


def _decode_broadlink(code: str, require_prefix: bool) -> tuple[str, int] | None:
    """Broadlink base64 -> (Pronto, extra repeats), or None if it isn't one."""
    text = code.strip()
    if text.lower().startswith("b64:"):
        text = text[4:].strip()
    elif require_prefix:
        return None
    elif len(text) < 16:
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw or raw[0] != _BROADLINK_IR:
        if code.strip().lower().startswith("b64:"):
            raise HomeAssistantError("That Broadlink code isn't an IR code, so the MHUB can't send it")
        return None
    durations, repeats = _broadlink_to_durations(raw)
    return _durations_to_pronto(durations), repeats




def code_to_pronto(code: str) -> str:
    """Pronto or Broadlink IR code -> clean Pronto. Raises ValueError if neither."""
    pronto = _normalise_pronto(code)
    if pronto:
        return pronto
    try:
        broadlink = _decode_broadlink(code, require_prefix=False)
    except HomeAssistantError as exc:
        raise ValueError("rf") from exc
    if broadlink:
        return broadlink[0]
    raise ValueError("invalid")
