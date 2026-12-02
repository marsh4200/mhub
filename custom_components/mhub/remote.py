"""One IR remote per MHUB output, so other integrations can send IR through it.

Each output that has an IR port becomes ``remote.<zone>_ir`` on that zone's
device (e.g. "Lounge IR" = output A). It is found automatically from the hub's
IR port map -- the same map the Pronto pass-through and IR buttons use -- so
there is nothing to set up.

``remote.send_command`` accepts, per command:
  * a Pronto hex code ("0000 006D 0022 0002 ...")
  * a Broadlink IR code, with or without the "b64:" prefix (converted to Pronto)
  * the name of a command from this output's uControl IR pack ("Power", "Mute")
    or from a custom IR device in mhub_custom_ir_devices.yaml targeting this
    output

The MHUB can only send IR, not record it, so learning is not offered.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Iterable
import logging
from pathlib import Path
import re
from typing import Any

from homeassistant.components.remote import (
    ATTR_DELAY_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    RemoteEntity,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .output_entity import MHUBOutputZoneMixin

_LOGGER = logging.getLogger(__name__)

CUSTOM_IR_FILENAME = "mhub_custom_ir_devices.yaml"

# Broadlink stores IR timings in ticks of 269/8192 ms.
_BROADLINK_TICK_US = 269 / 8192 * 1000
_BROADLINK_IR = 0x26
# Pronto "learned" code at 38 kHz (the usual consumer IR carrier).
_PRONTO_FREQ_WORD = 0x006D
_PRONTO_FREQ_HZ = 1_000_000 / (_PRONTO_FREQ_WORD * 0.241246)
_PRONTO_WORD = re.compile(r"^[0-9a-fA-F]{4}$")

_POWER_ON_NAMES = ("power on", "on", "poweron")
_POWER_OFF_NAMES = ("power off", "off", "poweroff", "standby")


async def async_setup_entry(hass, entry, async_add_entities):
    """Create a remote for every output that has an IR port."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    output_ports: dict[str, int] = {}
    for port, output_id in (coordinator.data.get("ir_port_to_output") or {}).items():
        try:
            port_id = int(port)
        except (TypeError, ValueError):
            continue
        output_id = str(output_id).lower()
        # Keep the lowest port if a hub ever maps two ports to one output.
        if output_id and (output_id not in output_ports or port_id < output_ports[output_id]):
            output_ports[output_id] = port_id

    labels = coordinator.video_output_labels()
    entities = [
        MHUBOutputRemote(coordinator, hass, entry.entry_id, output_id, labels.get(output_id, f"Output {output_id.upper()}"))
        for output_id in sorted(output_ports)
    ]
    if entities:
        async_add_entities(entities)


# ── code conversion ─────────────────────────────────────────────────────


def _normalise_pronto(code: str) -> str | None:
    """Return a clean Pronto string, or None if ``code`` isn't Pronto hex."""
    words = code.replace(",", " ").split()
    if len(words) < 6 or words[0] != "0000" or not all(_PRONTO_WORD.match(w) for w in words):
        return None
    return " ".join(w.upper() for w in words)


def _broadlink_to_durations(data: bytes) -> tuple[list[float], int]:
    """Decode a Broadlink IR packet into (durations in µs, extra repeats)."""
    if len(data) < 4 or data[0] != _BROADLINK_IR:
        raise ValueError("not a Broadlink IR code (RF codes can't be sent over IR)")
    repeats = data[1]
    end = min(4 + int.from_bytes(data[2:4], "little"), len(data))
    index = 4
    durations: list[float] = []
    while index < end:
        value = data[index]
        index += 1
        if value == 0:
            value = int.from_bytes(data[index:index + 2], "big")
            index += 2
        durations.append(value * _BROADLINK_TICK_US)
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


def _load_custom_ir(path: str) -> dict[str, Any]:
    from homeassistant.util import yaml

    if not Path(path).exists():
        return {}
    return yaml.load_yaml(path) or {}


class MHUBOutputRemote(MHUBOutputZoneMixin, CoordinatorEntity, RemoteEntity):
    """IR pass-through out of one MHUB output's IR emitter."""

    _attr_icon = "mdi:remote"
    # With has_entity_name the friendly name becomes "<zone> IR".
    _attr_name = "IR"
    _attr_is_on = True

    def __init__(self, coordinator, hass, entry_id: str, output_id: str, output_label: str) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._entry_id = entry_id
        self._output_id = str(output_id).lower()
        self._output_label = output_label
        self._attr_unique_id = f"{entry_id}_ir_remote_{self._output_id}"

    # ── port + command lookup ────────────────────────────────────────
    @property
    def _port(self) -> int | None:
        ports = [
            int(port)
            for port, out in (self.coordinator.data.get("ir_port_to_output") or {}).items()
            if str(out).lower() == self._output_id and str(port).lstrip("-").isdigit()
        ]
        return min(ports) if ports else None

    def _pack_commands(self) -> dict[str, int]:
        """uControl IR pack on this port: {lowercase label: command id}."""
        port = self._port
        commands: dict[str, int] = {}
        for pack in (self.coordinator.data.get("ir_devices") or {}).values():
            if not isinstance(pack, dict) or pack.get("_port_id") != port:
                continue
            for cmd in pack.get("ir_pack") or pack.get("irpack") or []:
                cid = cmd.get("command_id") or cmd.get("id")
                label = cmd.get("label")
                if cid and label:
                    try:
                        commands.setdefault(str(label).strip().lower(), int(cid))
                    except (TypeError, ValueError):
                        continue
        return commands

    async def _custom_commands(self) -> dict[str, str]:
        """Custom IR buttons aimed at this output: {lowercase name: pronto}."""
        try:
            config = await self.hass.async_add_executor_job(
                _load_custom_ir, self.hass.config.path(CUSTOM_IR_FILENAME)
            )
        except Exception as exc:  # noqa: BLE001 - a bad file must not break sending
            _LOGGER.warning("Could not read %s: %s", CUSTOM_IR_FILENAME, exc)
            return {}

        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        commands: dict[str, str] = {}
        for device in (config or {}).get("custom_ir_devices", []) or []:
            if not isinstance(device, dict):
                continue
            if str(device.get("target", "")).lower() != f"output_{self._output_id}":
                continue
            if device.get("mhub") and entry and device.get("mhub") != entry.title:
                continue
            for button in device.get("buttons", []) or []:
                name, code = button.get("name"), button.get("pronto_code")
                if name and code:
                    commands.setdefault(str(name).strip().lower(), str(code))
                    if device.get("name"):
                        commands.setdefault(f"{device['name']} {name}".strip().lower(), str(code))
        return commands

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(super().extra_state_attributes)
        attrs["ir_port"] = self._port
        commands = sorted(self._pack_commands())
        if commands:
            attrs["ir_pack_commands"] = commands
        return attrs

    # ── sending ──────────────────────────────────────────────────────
    async def _resolve(self, command: str) -> list[tuple[str, Any]]:
        """Turn one command into one or more ("pronto"|"ir", payload) sends."""
        text = str(command).strip()
        if not text:
            raise HomeAssistantError("Empty IR command")

        pronto = _normalise_pronto(text)
        if pronto:
            return [("pronto", pronto)]

        broadlink = _decode_broadlink(text, require_prefix=True)
        if broadlink:
            code, repeats = broadlink
            return [("pronto", code)] * (repeats + 1)

        name = text.lower()
        pack = self._pack_commands()
        if name in pack:
            return [("ir", pack[name])]
        custom = await self._custom_commands()
        if name in custom:
            code = _normalise_pronto(custom[name]) or custom[name]
            return [("pronto", code)]

        broadlink = _decode_broadlink(text, require_prefix=False)
        if broadlink:
            code, repeats = broadlink
            return [("pronto", code)] * (repeats + 1)

        raise HomeAssistantError(
            f"{self.name or 'MHUB IR'}: '{text}' isn't a Pronto code, a Broadlink IR code, "
            "or a command name from this output's IR pack or custom IR file"
        )

    async def _send(self, kind: str, payload: Any) -> None:
        port = self._port
        if port is None:
            raise HomeAssistantError(f"Output {self._output_id.upper()} has no IR port right now")
        if kind == "ir":
            await self.coordinator.api.send_ir(port, payload)
            return
        result = await self.coordinator.api.send_pronto_ir(port, payload)
        if result is None:
            raise HomeAssistantError(f"MHUB didn't accept the IR code on port {port}")

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        if isinstance(command, str):
            command = [command]
        num_repeats = max(1, int(kwargs.get(ATTR_NUM_REPEATS) or 1))
        delay = float(kwargs.get(ATTR_DELAY_SECS) if kwargs.get(ATTR_DELAY_SECS) is not None else DEFAULT_DELAY_SECS)

        sends: list[tuple[str, Any]] = []
        for item in command:
            sends.extend(await self._resolve(item))

        first = True
        for _ in range(num_repeats):
            for kind, payload in sends:
                if not first and delay > 0:
                    await asyncio.sleep(delay)
                first = False
                await self._send(kind, payload)

    async def _send_power(self, names: tuple[str, ...], on: bool) -> None:
        pack = self._pack_commands()
        for name in names:
            if name.lower() in pack:
                await self._send("ir", pack[name.lower()])
                break
        else:
            _LOGGER.debug(
                "%s: no '%s' command in the IR pack, only updating state",
                self.entity_id, "power on" if on else "power off",
            )
        self._attr_is_on = on
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send_power(_POWER_ON_NAMES, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send_power(_POWER_OFF_NAMES, False)
