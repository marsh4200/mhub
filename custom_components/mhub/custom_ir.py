"""Custom IR commands: stored in Home Assistant, managed from the Configure menu.

Commands are added, tested, edited and removed in the integration's Configure
dialog (see config_flow.py). They live in this hub's config entry options under
``custom_ir`` -- nothing to edit by hand, and HACS updates never touch them.

The old ``mhub_custom_ir_devices.yaml`` is imported once, automatically, then
renamed to ``.imported`` so nothing is lost and nothing loads twice.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any
import uuid

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SERVICE_SEND_PRONTO_IR
from .ir_codes import _normalise_pronto

_LOGGER = logging.getLogger(__name__)

CUSTOM_IR_FILENAME = "mhub_custom_ir_devices.yaml"
OPT_CUSTOM_IR = "custom_ir"
OPT_IMPORTED = "custom_ir_imported"


def custom_ir_commands(entry: ConfigEntry) -> list[dict[str, Any]]:
    """This hub's custom IR commands: [{id, device, name, target, code}]."""
    return [
        c for c in entry.options.get(OPT_CUSTOM_IR, []) or []
        if isinstance(c, dict) and c.get("device") and c.get("name") and c.get("target") and c.get("code")
    ]


def new_command_id() -> str:
    return uuid.uuid4().hex[:12]


def _read_yaml_devices(config_path: str, bundled_path: str) -> list[dict[str, Any]]:
    """Old YAML custom IR devices (runs in executor)."""
    from homeassistant.util import yaml

    for path in (config_path, bundled_path):
        if not os.path.exists(path):
            continue
        try:
            data = yaml.load_yaml(path) or {}
        except Exception as exc:  # noqa: BLE001 - a broken file must not block setup
            _LOGGER.error("Could not read %s for import: %s", path, exc)
            continue
        devices = data.get("custom_ir_devices") if isinstance(data, dict) else None
        if devices:
            return [d for d in devices if isinstance(d, dict)]
    return []


def _rename_imported(config_path: str) -> None:
    if not os.path.exists(config_path):
        return
    target = config_path + ".imported"
    if os.path.exists(target):
        target = f"{config_path}.imported-{uuid.uuid4().hex[:6]}"
    os.rename(config_path, target)
    _LOGGER.info("Custom IR imported; old file kept as %s", target)


async def async_import_yaml(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """One-time move of the old YAML custom IR into this hub's options."""
    config_path = hass.config.path(CUSTOM_IR_FILENAME)

    if not entry.options.get(OPT_IMPORTED):
        bundled_path = str(Path(__file__).parent / "custom_ir_devices.yaml")
        devices = await hass.async_add_executor_job(_read_yaml_devices, config_path, bundled_path)

        commands = list(entry.options.get(OPT_CUSTOM_IR, []) or [])
        seen = {(c.get("device", "").lower(), c.get("name", "").lower()) for c in commands}
        added = 0
        for device in devices:
            device_name, target = device.get("name"), device.get("target")
            if not device_name or not target:
                continue
            if device.get("mhub") and device.get("mhub") != entry.title:
                continue
            for button in device.get("buttons", []) or []:
                name, code = button.get("name"), button.get("pronto_code")
                if not name or not code:
                    continue
                key = (str(device_name).lower(), str(name).lower())
                if key in seen:
                    continue
                seen.add(key)
                commands.append({
                    "id": new_command_id(),
                    "device": str(device_name),
                    "name": str(name),
                    "target": str(target).lower(),
                    "code": _normalise_pronto(str(code)) or str(code).strip(),
                })
                added += 1

        hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_CUSTOM_IR: commands, OPT_IMPORTED: True}
        )
        if added:
            _LOGGER.info("Imported %s custom IR command(s) from %s into %s", added, CUSTOM_IR_FILENAME, entry.title)

    # Retire the file once every MHUB has taken its share.
    entries = hass.config_entries.async_entries(DOMAIN)
    if entries and all(e.options.get(OPT_IMPORTED) for e in entries):
        try:
            await hass.async_add_executor_job(_rename_imported, config_path)
        except OSError as exc:
            _LOGGER.warning("Could not rename %s: %s", CUSTOM_IR_FILENAME, exc)


async def async_setup_custom_ir_buttons(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    coordinator,
) -> None:
    """One button per custom IR command, grouped by device."""
    entities: list[ButtonEntity] = []
    for command in custom_ir_commands(config_entry):
        device_name = command["device"]
        device_key = device_name.lower().replace(" ", "_").replace("/", "_")
        device_identifier = (DOMAIN, f"{config_entry.entry_id}_custom_ir_{device_key}")
        entities.append(
            CustomIRButton(
                coordinator,
                config_entry,
                device_identifier,
                device_name,
                command["target"],
                command["name"],
                command["code"],
            )
        )
    if entities:
        async_add_entities(entities)


class CustomIRButton(ButtonEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator,
        config_entry: ConfigEntry,
        device_identifier,
        device_name: str,
        target: str,
        button_name: str,
        pronto_code: str,
        via_device=None,
    ) -> None:
        self.coordinator = coordinator
        self._device_identifier = device_identifier
        self._device_name = device_name
        self._target = target
        self._pronto_code = pronto_code
        self._via_device = via_device

        button_key = button_name.lower().replace(" ", "_").replace("/", "_")
        device_key = device_name.lower().replace(" ", "_").replace("/", "_")
        self._attr_unique_id = f"{config_entry.entry_id}_custom_{device_key}_{button_key}"
        self._attr_name = button_name

    @property
    def device_info(self):
        # NOTE: intentionally not setting "via_device" (self._via_device is
        # kept only for backwards compatibility with callers). Newer Home
        # Assistant core versions can hard-crash adding whichever entity
        # first triggers device_registry.async_get_or_create's deprecated
        # via_device= parameter handling instead of just warning about it --
        # see the matching note in media_player.py's device_info. This
        # custom-IR device isn't pre-registered with via_device_id anywhere,
        # so the safest fix is to not set via_device at all; the device
        # still appears in the registry, just not nested under its zone.
        return {
            "identifiers": {self._device_identifier},
            "name": self._device_name,
            "manufacturer": "MHUB Custom",
            "model": "Custom IR Device",
        }

    async def async_press(self) -> None:
        await self.coordinator.hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_PRONTO_IR,
            {"target": self._target, "pronto_code": self._pronto_code},
            blocking=True,
        )
