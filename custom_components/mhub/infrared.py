"""Native Home Assistant IR emitter per MHUB output (HA 2026.4+).

Each output with an IR port becomes an ``infrared`` emitter on that zone's
device (e.g. "Lounge IR emitter" = output A). Anything in Home Assistant that
asks for an infrared emitter -- LG/Samsung/Philips Infrared, AR Smart IR's
"Infrared" controller, and so on -- can then pick it.

Commands arrive as raw timings plus a carrier frequency. They are turned
straight into a Pronto code at that frequency and sent out of the output's IR
port, with the same request the custom IR buttons use. No Broadlink step.

The MHUB can't receive IR, so there is no receiver entity.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

try:  # HA 2026.6+
    from homeassistant.components.infrared import InfraredEmitterEntity
except ImportError:  # HA 2026.4 / 2026.5
    from homeassistant.components.infrared import InfraredEntity as InfraredEmitterEntity

from .const import DOMAIN
from .output_entity import MHUBOutputZoneMixin

_LOGGER = logging.getLogger(__name__)

DEFAULT_CARRIER_HZ = 38_000
FINAL_GAP_US = 100_000  # closes a code that ends on a pulse


async def async_setup_entry(hass, entry, async_add_entities):
    """One emitter for every output that has an IR port."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    outputs: list[str] = []
    for output_id in (coordinator.data.get("ir_port_to_output") or {}).values():
        output_id = str(output_id).lower()
        if output_id and output_id not in outputs:
            outputs.append(output_id)

    labels = coordinator.video_output_labels()
    async_add_entities(
        MHUBOutputEmitter(coordinator, entry.entry_id, oid, labels.get(oid, f"Output {oid.upper()}"))
        for oid in sorted(outputs)
    )


def _signed_timings(raw: Any) -> list[int]:
    """Raw timings as signed µs: +pulse, -space.

    Current infrared-protocols returns list[int] (+pulse / -space). The first
    release returned objects with ``high_us`` / ``low_us``. Both are accepted.
    """
    out: list[int] = []
    for item in raw or []:
        if hasattr(item, "high_us"):
            out.append(int(item.high_us))
            out.append(-int(getattr(item, "low_us", 0) or 0))
        else:
            out.append(int(item))
    return out


def timings_to_pronto(raw: Any, carrier_hz: int | None) -> str:
    """Raw timings + carrier -> a one-shot Pronto code the MHUB can send."""
    hz = int(carrier_hz) if carrier_hz and int(carrier_hz) > 0 else DEFAULT_CARRIER_HZ
    freq_word = max(1, min(0xFFFF, round(1_000_000 / (hz * 0.241246))))
    real_hz = 1_000_000 / (freq_word * 0.241246)

    # Merge same-sign neighbours and drop zeros, so it strictly alternates.
    merged: list[int] = []
    for value in _signed_timings(raw):
        if value == 0:
            continue
        if merged and (merged[-1] > 0) == (value > 0):
            merged[-1] += value
        else:
            merged.append(value)
    while merged and merged[0] < 0:  # Pronto starts with a pulse
        merged.pop(0)
    if not merged:
        raise HomeAssistantError("The IR command has no timings to send")
    if merged[-1] > 0:
        merged.append(-FINAL_GAP_US)

    cycles = [
        max(1, min(0xFFFF, round(abs(us) * real_hz / 1_000_000)))
        for us in merged
    ]
    words = [0x0000, freq_word, len(cycles) // 2, 0x0000, *cycles]
    return " ".join(f"{w:04X}" for w in words)


class MHUBOutputEmitter(MHUBOutputZoneMixin, CoordinatorEntity, InfraredEmitterEntity):
    """IR emitter out of one MHUB output's IR port."""

    _attr_icon = "mdi:remote"
    # With has_entity_name the friendly name becomes "<zone> IR emitter".
    _attr_name = "IR emitter"

    def __init__(self, coordinator, entry_id: str, output_id: str, output_label: str) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._entry_id = entry_id
        self._output_id = str(output_id).lower()
        self._output_label = output_label
        self._attr_unique_id = f"{entry_id}_ir_emitter_{self._output_id}"
        self._last_result: dict[str, Any] = {}

    @property
    def _port(self) -> int | None:
        # Same rule as the send_pronto_ir service and the IR remote: first port
        # mapped to this output (output A -> its AVR port).
        for port, out in (self.coordinator.data.get("ir_port_to_output") or {}).items():
            if str(out).lower() == self._output_id:
                try:
                    return int(port)
                except (TypeError, ValueError):
                    continue
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(super().extra_state_attributes)
        attrs["ir_port"] = self._port
        attrs.update(self._last_result)
        return attrs

    async def async_send_command(self, command: Any) -> None:
        port = self._port
        if port is None:
            raise HomeAssistantError(f"Output {self._output_id.upper()} has no IR port right now")

        pronto = timings_to_pronto(command.get_raw_timings(), getattr(command, "modulation", None))
        try:
            status, body = await self.coordinator.api.send_pronto_ir_checked(port, pronto)
        except HomeAssistantError as exc:
            self._last_result = {"last_port": port, "last_result": f"failed: {exc}"}
            _LOGGER.error("%s: IR on port %s failed: %s", self.entity_id, port, exc)
            raise

        reply = " ".join(str(body).split())[:200]
        self._last_result = {"last_port": port, "last_result": f"HTTP {status}: {reply}"}
        if status != 200:
            _LOGGER.error("%s: IR on port %s -> HTTP %s: %s", self.entity_id, port, status, reply)
            raise HomeAssistantError(f"MHUB refused the IR code on port {port} (HTTP {status}): {reply}")
        _LOGGER.info(
            "%s: sent %s (%s pairs, %s Hz) on IR port %s -> HTTP %s",
            self.entity_id, type(command).__name__, pronto.split()[2], getattr(command, "modulation", "?"),
            port, status,
        )
        _LOGGER.debug("%s: Pronto: %s", self.entity_id, pronto)
