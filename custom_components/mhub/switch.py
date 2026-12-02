
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN
from .output_entity import MHUBOutputZoneMixin, migrate_unique_ids

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up MHUB switches: per-output mute, group mute, and global power."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    outputs = coordinator.video_output_labels()

    entities: list[SwitchEntity] = []

    # Per-output mute
    for output_id, output_label in outputs.items():
        entities.append(MHUBZoneMute(coordinator, entry.entry_id, output_id, output_label))

    # Group mute (AUDIO/MZMA)
    for g in coordinator.groups():
        gid = g.get("group_id")
        label = g.get("group_label") or g.get("label") or f"Group {gid}"
        if gid is not None:
            entities.append(MHUBGroupMute(coordinator, entry.entry_id, str(gid), str(label)))

    # Older versions used unique_ids without the hub's entry_id; move them over
    # so existing entity_ids, names and history are kept.
    migrate_unique_ids(
        hass, entry, "switch",
        [(e.legacy_unique_id, e.unique_id) for e in entities],
    )

    # Global system power (if API is supported)
    if coordinator.model_info.get("supports_power_api", False):
        entities.append(MHUBSystemPower(coordinator))

    async_add_entities(entities, True)


class MHUBZoneMute(MHUBOutputZoneMixin, CoordinatorEntity, SwitchEntity):
    """Per-output mute switch, shown on its zone's device."""

    # With has_entity_name the friendly name becomes "<zone> Mute".
    _attr_name = "Mute"

    def __init__(self, coordinator, entry_id: str, output_id: str, name: str) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._entry_id = entry_id
        self._output_id = str(output_id).lower()
        self._output_label = name
        self.legacy_unique_id = f"mhub_mute_{self._output_id}"
        self._attr_unique_id = f"{entry_id}_mute_{self._output_id}"
        self._attr_icon = "mdi:volume-off"

    @property
    def is_on(self) -> bool:
        state = self._find_output_state()
        return bool(state.get("mute", False)) if state else False

    async def async_turn_on(self, **kwargs) -> None:
        await self._set_mute(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set_mute(False)

    async def _set_mute(self, mute: bool) -> None:
        state = "true" if mute else "false"
        url = f"{self.coordinator.base_url}/control/mute/{self._output_id}/{state}/"
        await self.coordinator.api.command(url, f"mute {self._output_id.upper()} {state}")

        await self.coordinator.async_request_refresh()


class MHUBGroupMute(CoordinatorEntity, SwitchEntity):
    """Mute a group (MHUB AUDIO / MZMA)."""

    _attr_icon = "mdi:volume-mute"

    def __init__(self, coordinator, entry_id: str, group_id: str, label: str) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._gid = str(group_id)
        self._label = label
        self._attr_name = f"{label} Group Mute"
        self.legacy_unique_id = f"mhub_group_mute_{slugify(self._gid + '_' + label)}"
        self._attr_unique_id = f"{entry_id}_group_mute_{slugify(self._gid + '_' + label)}"
        # Groups span zones, so they live on the hub device itself.
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})

    @property
    def is_on(self) -> bool:
        for g in self.coordinator.groups():
            if str(g.get("group_id")) == self._gid:
                return bool(g.get("group_mute", False))
        return False

    async def async_turn_on(self, **kwargs) -> None:
        await self._set_mute(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set_mute(False)

    async def _set_mute(self, mute: bool) -> None:
        state = "true" if mute else "false"
        url = f"{self.coordinator.base_url}/control/mutegroup/{self._gid}/{state}/"
        await self.coordinator.api.command(url, f"group mute {self._gid} {state}")

        await self.coordinator.async_request_refresh()


class MHUBSystemPower(CoordinatorEntity, SwitchEntity):
    """Global standby control for the entire MHUB chassis.

    Uses:
      GET /api/power/0/ -> Standby ON (turn off)
      GET /api/power/1/ -> Standby OFF (turn on)
    and reads /api/data/0/ via coordinator to show state.
    """

    _attr_name = "MHUB System Power"
    _attr_icon = "mdi:power"
    _attr_unique_id = "mhub_system_power"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator

    @property
    def is_on(self) -> bool:
        power = self.coordinator.power_state()
        if power is None:
            return True
        return bool(power)

    async def async_turn_on(self, **kwargs) -> None:
        await self._send_power_command(1)

    async def async_turn_off(self, **kwargs) -> None:
        await self._send_power_command(0)

    async def _send_power_command(self, value: int) -> None:
        url = f"{self.coordinator.base_url}/power/{value}/"
        await self.coordinator.api.command(url, f"system power {'ON' if value else 'OFF'}")

        await self.coordinator.async_request_refresh()
