"""One IR remote per MHUB output, so other integrations can send IR through it.

Each output that has an IR port becomes ``remote.<zone>_ir`` on that zone's
device (e.g. "Lounge IR" = output A). It is found automatically from the hub's
IR port map -- the same map the Pronto pass-through and IR buttons use -- so
there is nothing to set up.

``remote.send_command`` accepts, per command:
  * a Pronto hex code ("0000 006D 0022 0002 ...")
  * a Broadlink IR code, with or without the "b64:" prefix (converted to Pronto)
  * the name of a command from this output's uControl IR pack ("Power", "Mute")
    or from a custom IR command (Configure menu) sent from this output

The MHUB can only send IR, not record it, so learning is not offered.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
import logging
from typing import Any

from homeassistant.components.remote import (
    ATTR_DELAY_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    RemoteEntity,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .custom_ir import custom_ir_commands
from .ir_codes import _decode_broadlink, _normalise_pronto
from .output_entity import MHUBOutputZoneMixin

_LOGGER = logging.getLogger(__name__)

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
        # First port wins, matching the send_pronto_ir service.
        if output_id and output_id not in output_ports:
            output_ports[output_id] = port_id

    labels = coordinator.video_output_labels()
    entities = [
        MHUBOutputRemote(coordinator, hass, entry.entry_id, output_id, labels.get(output_id, f"Output {output_id.upper()}"))
        for output_id in sorted(output_ports)
    ]
    if entities:
        async_add_entities(entities)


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
        # Shown as attributes so you can see what was last sent and what the hub said.
        self._last_send: dict[str, Any] = {}

    # ── port + command lookup ────────────────────────────────────────
    @property
    def _port(self) -> int | None:
        # Same rule as the send_pronto_ir service (__init__._map_target_to_port):
        # first port mapped to this output. For output A that is the AVR port,
        # which is where output A's IR actually comes out.
        for port, out in (self.coordinator.data.get("ir_port_to_output") or {}).items():
            if str(out).lower() == self._output_id:
                try:
                    return int(port)
                except (TypeError, ValueError):
                    continue
        return None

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
        """Custom IR commands aimed at this output: {lowercase name: code}."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return {}
        commands: dict[str, str] = {}
        for cmd in custom_ir_commands(entry):
            if cmd["target"].lower() != f"output_{self._output_id}":
                continue
            commands.setdefault(cmd["name"].strip().lower(), cmd["code"])
            commands.setdefault(f"{cmd['device']} {cmd['name']}".strip().lower(), cmd["code"])
        return commands

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(super().extra_state_attributes)
        attrs["ir_port"] = self._port
        attrs.update(self._last_send)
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
            "or a command name from this output's IR pack or custom IR commands"
        )

    async def _send(self, kind: str, payload: Any, label: str = "") -> None:
        port = self._port
        if port is None:
            self._record(label, port, kind, "no IR port for this output")
            raise HomeAssistantError(f"Output {self._output_id.upper()} has no IR port right now")

        what = f"IR pack command {payload}" if kind == "ir" else f"Pronto ({len(str(payload).split())} words)"
        try:
            if kind == "ir":
                status, body = await self.coordinator.api.send_ir_checked(port, payload)
            else:
                status, body = await self.coordinator.api.send_pronto_ir_checked(port, payload)
        except HomeAssistantError as exc:
            self._record(label, port, kind, f"failed: {exc}")
            _LOGGER.error("%s: %s on IR port %s failed: %s", self.entity_id, what, port, exc)
            raise

        reply = " ".join(str(body).split())[:200]
        self._record(label, port, kind, f"HTTP {status}: {reply}")
        if status != 200:
            _LOGGER.error("%s: %s on IR port %s -> HTTP %s: %s", self.entity_id, what, port, status, reply)
            raise HomeAssistantError(f"MHUB refused the IR code on port {port} (HTTP {status}): {reply}")
        _LOGGER.info("%s: sent %s on IR port %s -> HTTP %s: %s", self.entity_id, what, port, status, reply)
        if kind == "pronto":
            _LOGGER.debug("%s: Pronto sent on port %s: %s", self.entity_id, port, payload)

    def _record(self, label: str, port: int | None, kind: str, result: str) -> None:
        self._last_send = {
            "last_command": label or kind,
            "last_sent_as": "IR pack command" if kind == "ir" else "Pronto",
            "last_port": port,
            "last_result": result,
            "last_sent_at": dt_util.now().isoformat(timespec="seconds"),
        }
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        if isinstance(command, str):
            command = [command]
        num_repeats = max(1, int(kwargs.get(ATTR_NUM_REPEATS) or 1))
        delay = float(kwargs.get(ATTR_DELAY_SECS) if kwargs.get(ATTR_DELAY_SECS) is not None else DEFAULT_DELAY_SECS)

        sends: list[tuple[str, Any, str]] = []
        for item in command:
            label = str(item).strip()
            if len(label) > 40:
                label = label[:37] + "..."
            sends.extend((kind, payload, label) for kind, payload in await self._resolve(item))

        first = True
        for _ in range(num_repeats):
            for kind, payload, label in sends:
                if not first and delay > 0:
                    await asyncio.sleep(delay)
                first = False
                await self._send(kind, payload, label)

    async def _send_power(self, names: tuple[str, ...], on: bool) -> None:
        pack = self._pack_commands()
        for name in names:
            if name.lower() in pack:
                await self._send("ir", pack[name.lower()], name)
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
