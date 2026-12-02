from __future__ import annotations

import logging

from homeassistant.components.number import NumberEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN
from .output_entity import MHUBOutputZoneMixin, migrate_unique_ids

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up MHUB number entities (volumes)."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[NumberEntity] = []

    # Per-output volume. Keep these exposed whenever the device reports outputs,
    # even if model detection is conservative.
    outputs = coordinator.video_output_labels()
    for output_id, output_label in outputs.items():
        entities.append(MHUBZoneVolume(coordinator, entry.entry_id, output_id, output_label))

    # Group volume (new, AUDIO/MZMA)
    if coordinator.groups():
        for g in coordinator.groups():
            gid = g.get("group_id")
            label = g.get("group_label") or g.get("label") or f"Group {gid}"
            if gid is not None:
                entities.append(MHUBGroupVolume(coordinator, entry.entry_id, str(gid), str(label)))

    # Older versions used unique_ids without the hub's entry_id; move them over
    # so existing entity_ids, names and history are kept.
    migrate_unique_ids(
        hass, entry, "number",
        [(e.legacy_unique_id, e.unique_id) for e in entities],
    )

    if entities:
        async_add_entities(entities, True)


class MHUBZoneVolume(MHUBOutputZoneMixin, CoordinatorEntity, NumberEntity):
    """Output volume slider, shown on its zone's device."""

    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = "slider"
    _attr_icon = "mdi:volume-high"
    # With has_entity_name the friendly name becomes "<zone> Volume".
    _attr_name = "Volume"

    def __init__(self, coordinator, entry_id: str, output_id: str, name: str) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._entry_id = entry_id
        self._output_id = str(output_id).lower()
        self._output_label = name
        self.legacy_unique_id = f"mhub_volume_{self._output_id}"
        self._attr_unique_id = f"{entry_id}_volume_{self._output_id}"

    @property
    def native_value(self) -> float | None:
        state = self._find_output_state()
        if not state:
            return 0
        try:
            return int(state.get("volume", 0))
        except Exception:
            return 0

    async def async_set_native_value(self, value: float) -> None:
        vol = int(value)

        url = f"{self.coordinator.base_url}/control/volume/{self._output_id}/{vol}/"
        await self.coordinator.api.command(url, f"volume {self._output_id.upper()} -> {vol}")

        await self.coordinator.async_request_refresh()


class MHUBGroupVolume(CoordinatorEntity, NumberEntity):
    """Group volume slider for MHUB AUDIO / MZMA groups."""

    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = "slider"
    _attr_icon = "mdi:volume-high"

    def __init__(self, coordinator, entry_id: str, group_id: str, label: str) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._gid = str(group_id)
        self._label = label

        self._attr_name = f"{label} Group Volume"
        self.legacy_unique_id = f"mhub_group_volume_{slugify(self._gid + '_' + label)}"
        self._attr_unique_id = f"{entry_id}_group_volume_{slugify(self._gid + '_' + label)}"
        # Groups span zones, so they live on the hub device itself.
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})

    @property
    def native_value(self) -> float | None:
        for g in self.coordinator.groups():
            if str(g.get("group_id")) == self._gid:
                try:
                    return int(g.get("group_volume", 0))
                except Exception:
                    return 0
        return 0

    async def async_set_native_value(self, value: float) -> None:
        vol = int(value)

        url = f"{self.coordinator.base_url}/control/group/volume/set/{self._gid}/{vol}/"
        await self.coordinator.api.command(url, f"group volume {self._gid} -> {vol}")

        await self.coordinator.async_request_refresh()
