"""Shared bits for per-output entities (volume, mute) so they sit on the zone device."""
from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


class MHUBOutputZoneMixin:
    """Attach an output-based entity to the same zone device as its media_player.

    Expects ``self.coordinator``, ``self._entry_id``, ``self._output_id`` and
    ``self._output_label``. The identifier scheme must stay identical to
    media_player.py / sensor.py / __init__._preregister_zone_devices.
    """

    _attr_has_entity_name = True

    def _resolve_zone(self) -> tuple[str | None, str | None]:
        for zone in self.coordinator.zones_config():
            zone_id = zone.get("zone_id")
            zone_label = zone.get("zone_label", zone_id)
            for output in zone.get("outputs", []) or []:
                if str(output.get("output_id", "")).lower() == self._output_id:
                    return (str(zone_id), str(zone_label) if zone_label is not None else None)
        return (None, None)

    def _find_output_state(self) -> dict[str, Any] | None:
        for zone in self.coordinator.zones():
            for state in zone.get("state", []) or []:
                if str(state.get("output_id", "")).lower() == self._output_id:
                    return state
        return None

    @property
    def device_info(self) -> DeviceInfo:
        info = self.coordinator.data.get("device_info", {})
        zone_id, zone_label = self._resolve_zone()
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry_id}_{zone_id or f'output_{self._output_id}'}")},
            name=zone_label or self._output_label,
            manufacturer="HDANYWHERE",
            model=info.get("model", "MHUB Zone"),
            serial_number=info.get("serial_number"),
            sw_version=info.get("firmware"),
            hw_version=info.get("unit_id"),
            configuration_url=f"http://{info.get('ip_address', self.coordinator.api.host)}",
            # No via_device= on purpose: see the note in media_player.py.
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Lets the bundled card pair this entity with its output even when the
        # entity_id does not follow the media_player's slug.
        return {"output": self._output_id.upper()}


def migrate_unique_ids(hass, entry, platform: str, pairs: list[tuple[str, str]]) -> None:
    """Move old (not per-hub) unique_ids to new ones, keeping entity_ids intact."""
    from homeassistant.helpers import entity_registry as er

    from .const import DOMAIN as _DOMAIN

    registry = er.async_get(hass)
    for old, new in pairs:
        if old == new:
            continue
        entity_id = registry.async_get_entity_id(platform, _DOMAIN, old)
        if not entity_id or registry.async_get_entity_id(platform, _DOMAIN, new):
            continue
        reg_entry = registry.async_get(entity_id)
        if reg_entry and reg_entry.config_entry_id == entry.entry_id:
            registry.async_update_entity(entity_id, new_unique_id=new)
