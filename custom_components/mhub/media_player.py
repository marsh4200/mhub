from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up MHUB media_player entities from a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[MediaPlayerEntity] = []

    # ONLY create output players (A B C D)
    outputs = coordinator.video_output_labels()

    for output_id, output_label in outputs.items():
        entities.append(MHUBOutputEntity(coordinator, entry.entry_id, output_id, output_label))

    async_add_entities(entities, True)


class _BaseMHUBPlayer(CoordinatorEntity, MediaPlayerEntity):
    _attr_entity_registry_enabled_default = True

    _attr_supported_features = (
        MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
    )

    _attr_device_class = "tv"

    # 5% per volume up/down press (HA's default is 10%).
    _attr_volume_step = 0.05

    def _update_sources_from_coordinator(self) -> None:
        labels = self.coordinator.video_input_labels()

        if labels:
            self._source_list = list(labels.values())
        else:
            self._source_list = [f"Input {i}" for i in range(1, 9)]

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    def source_list(self) -> list[str]:
        self._update_sources_from_coordinator()
        return self._source_list

    def _find_state_for_output(self, output_id: str) -> dict[str, Any] | None:

        for zone in self.coordinator.zones():
            for state in zone.get("state", []) or []:
                if str(state.get("output_id")).lower() == str(output_id).lower():
                    return state

        return None

    def _get_current_source_for_output(self, output_id: str) -> str | None:

        block = self._find_state_for_output(output_id)

        if not block:
            return None

        input_id = str(block.get("input_id"))

        input_labels = self.coordinator.video_input_labels()

        return input_labels.get(input_id, f"Input {input_id}")

    async def _switch_output_to_source(self, output_id: str, source: str) -> None:

        input_labels = self.coordinator.video_input_labels()

        input_id: str | None = None

        for i_id, label in input_labels.items():
            if label == source:
                input_id = i_id
                break

        if input_id is None:
            digits = "".join(c for c in source if c.isdigit())
            input_id = digits or "1"

        url = f"{self.coordinator.base_url}/control/switch/{str(output_id).lower()}/{input_id}/"

        _LOGGER.info("MHUB: Switching output %s -> input %s", str(output_id).upper(), input_id)

        await self.coordinator.api.command(url, f"switch {str(output_id).upper()}")

        await self.coordinator.async_request_refresh()

    @property
    def state(self) -> MediaPlayerState | None:

        power = self.coordinator.power_state()

        if power is False:
            return MediaPlayerState.OFF

        return MediaPlayerState.ON


class MHUBOutputEntity(_BaseMHUBPlayer):

    def __init__(self, coordinator, entry_id: str, output_id: str, name: str) -> None:

        super().__init__(coordinator)

        self.coordinator = coordinator
        self._entry_id = entry_id
        self._output_id = str(output_id).lower()
        self._zone_id, self._zone_label = self._resolve_zone_for_output(self._output_id)

        # Store the raw output label as a fallback, but DO NOT set _attr_name —
        # the `name` property below derives the display name live so renames stick.
        self._output_label = name
        self._attr_unique_id = f"{entry_id}_mhub_output_{self._output_id}"

        self._source_list: list[str] = []

        self._update_sources_from_coordinator()

    def _resolve_zone_for_output(self, output_id: str) -> tuple[str | None, str | None]:
        for zone in self.coordinator.zones_config():
            zone_id = zone.get("zone_id")
            zone_label = zone.get("zone_label", zone_id)
            for output in zone.get("outputs", []) or []:
                current_output_id = str(output.get("output_id", "")).lower()
                if current_output_id == output_id:
                    return (str(zone_id), str(zone_label) if zone_label is not None else None)
        return (None, None)

    def _current_zone_label(self) -> str | None:
        """Re-resolve the zone label every time so renames flow through immediately."""
        _zone_id, zone_label = self._resolve_zone_for_output(self._output_id)
        # Keep the cached zone_id/label fresh too (used by device_info fallback).
        if _zone_id:
            self._zone_id = _zone_id
        if zone_label:
            self._zone_label = zone_label
        return zone_label

    @property
    def name(self) -> str:
        return self._current_zone_label() or self._output_label

    @property
    def device_info(self) -> DeviceInfo:
        info = self.coordinator.data.get("device_info", {})
        zone_id = self._zone_id or f"output_{self._output_id}"
        zone_name = self._current_zone_label() or self._output_label
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry_id}_{zone_id}")},
            name=zone_name,
            manufacturer="HDANYWHERE",
            model=info.get("model", "MHUB Zone"),
            serial_number=info.get("serial_number"),
            sw_version=info.get("firmware"),
            hw_version=info.get("unit_id"),
            configuration_url=f"http://{info.get('ip_address', self.coordinator.api.host)}",
            # NOTE: intentionally no `via_device=` here. entity_platform.py's
            # _async_add_entity() always forwards a DeviceInfo's `via_device`
            # to device_registry.async_get_or_create(via_device=...), which
            # newer HA core versions flag as deprecated (use via_device_id
            # instead) -- and when it can't attribute the call to an
            # integration frame it raises instead of just warning, which
            # aborts adding whichever entity hits it first. __init__.py
            # already links this zone device to the hub with the modern
            # via_device_id parameter when it pre-registers it, so this
            # entity doesn't need to (and must not) set via_device itself.
        )

    @property
    def source(self) -> str | None:
        return self._get_current_source_for_output(self._output_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:

        return {
            "output": self._output_id.upper(),
            "model": self.coordinator.model_info.get("model"),
            "firmware": self.coordinator.model_info.get("firmware"),
        }

    async def async_turn_on(self) -> None:
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self) -> None:
        await self.coordinator.async_request_refresh()

    async def async_select_source(self, source: str) -> None:
        await self._switch_output_to_source(self._output_id, source)

    # ── Volume / mute ───────────────────────────────────────────────────
    # Only offered when the hub actually reports volume/mute for this output,
    # so video-only MHUBs don't grow a slider that does nothing.

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = self._attr_supported_features
        state = self._find_state_for_output(self._output_id) or {}
        if state.get("volume") is not None:
            features |= MediaPlayerEntityFeature.VOLUME_SET | MediaPlayerEntityFeature.VOLUME_STEP
        if state.get("mute") is not None:
            features |= MediaPlayerEntityFeature.VOLUME_MUTE
        return features

    @property
    def volume_level(self) -> float | None:
        state = self._find_state_for_output(self._output_id) or {}
        try:
            return max(0.0, min(1.0, int(state["volume"]) / 100))
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def is_volume_muted(self) -> bool | None:
        state = self._find_state_for_output(self._output_id) or {}
        mute = state.get("mute")
        return None if mute is None else bool(mute)

    async def async_set_volume_level(self, volume: float) -> None:
        vol = int(round(max(0.0, min(1.0, volume)) * 100))
        url = f"{self.coordinator.base_url}/control/volume/{self._output_id}/{vol}/"
        await self.coordinator.api.command(url, f"volume {self._output_id.upper()} -> {vol}")
        await self.coordinator.async_request_refresh()

    async def async_volume_up(self) -> None:
        await self._step_volume(+1)

    async def async_volume_down(self) -> None:
        await self._step_volume(-1)

    async def _step_volume(self, direction: int) -> None:
        current = self.volume_level
        if current is None:
            return
        await self.async_set_volume_level(current + direction * self._attr_volume_step)

    async def async_mute_volume(self, mute: bool) -> None:
        state = "true" if mute else "false"
        url = f"{self.coordinator.base_url}/control/mute/{self._output_id}/{state}/"
        await self.coordinator.api.command(url, f"mute {self._output_id.upper()} {state}")
        await self.coordinator.async_request_refresh()
