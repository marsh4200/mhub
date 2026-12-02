from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant import config_entries
from homeassistant.const import CONF_HOST
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
import voluptuous as vol

try:  # HA 2025.x+ location
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # older HA fallback
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

from .const import CONTROL_METHOD_CEC, CONTROL_METHOD_IR, CONTROL_METHOD_NONE, DOMAIN

_LOGGER = logging.getLogger(__name__)


class MHUBConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle MHUB config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._title = ""
        self._data: dict[str, Any] = {}

    @staticmethod
    def async_get_options_flow(config_entry):
        return MHUBOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            validation_result = await self._validate_host(host)

            if validation_result["valid"]:
                unique_id = validation_result.get("serial_number", host)
                await self.async_set_unique_id(str(unique_id))
                self._abort_if_unique_id_configured()
                self._title = validation_result.get("mhub_name") or host
                self._data = {CONF_HOST: host}
                return self.async_create_entry(title=self._title, data=self._data)

            errors["base"] = validation_result.get("error", "cannot_connect")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_HOST): str}),
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo):
        """Handle an MHUB discovered on the network via mDNS / DNS-SD.

        MHUB systems announce themselves under _hda._tcp (OS 2.1+) or
        _http._tcp with an 'mhub*' instance name (older OS 2.0 units).
        We confirm the find by hitting /api/data/100/ before offering to add.
        """
        host = self._host_from_zeroconf(discovery_info)
        if not host:
            return self.async_abort(reason="cannot_connect")

        validation_result = await self._validate_host(host)
        if not validation_result["valid"]:
            return self.async_abort(reason="not_mhub")

        unique_id = validation_result.get("serial_number") or host
        await self.async_set_unique_id(str(unique_id))
        # If already configured, refresh the stored host in case DHCP moved it.
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        self._title = validation_result.get("mhub_name") or host
        self._data = {CONF_HOST: host}
        self.context["title_placeholders"] = {"name": self._title}

        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(self, user_input=None):
        """Confirm adding a discovered MHUB."""
        if user_input is not None:
            return self.async_create_entry(title=self._title, data=self._data)

        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                "name": self._title,
                "host": self._data.get(CONF_HOST, ""),
            },
        )

    @staticmethod
    def _host_from_zeroconf(discovery_info: ZeroconfServiceInfo) -> str | None:
        """Pull the IP address out of a Zeroconf discovery, version-safe."""
        ip_address = getattr(discovery_info, "ip_address", None)
        if ip_address is not None:
            return str(ip_address)
        host = getattr(discovery_info, "host", None)
        if host:
            return str(host)
        addresses = getattr(discovery_info, "ip_addresses", None)
        if addresses:
            return str(addresses[0])
        return None

    async def _validate_host(self, host: str) -> dict[str, Any]:
        if not host:
            return {"valid": False, "error": "invalid_host"}

        host = host.replace("http://", "").replace("https://", "").rstrip("/")

        ip_pattern = r"^(\d{1,3}\.){3}\d{1,3}$"
        hostname_pattern = (
            r"^[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?"
            r"(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)*$"
        )

        if not (re.match(ip_pattern, host) or re.match(hostname_pattern, host)):
            return {"valid": False, "error": "invalid_host"}

        try:
            session = async_get_clientsession(self.hass)
            async with session.get(f"http://{host}/api/data/100/", timeout=10) as response:
                if response.status != 200:
                    return {"valid": False, "error": "cannot_connect"}

                data = await response.json(content_type=None)
                inner = data.get("data", {}) if isinstance(data, dict) else {}
                mhub_data = inner.get("os") or inner.get("mhub")

                # Only treat this as an MHUB if the response carries the MHUB
                # system block. This lets network discovery probe any HTTP
                # responder safely and silently reject anything that isn't MHUB.
                if not isinstance(mhub_data, dict):
                    return {"valid": False, "error": "not_mhub"}

                return {
                    "valid": True,
                    "mhub_name": mhub_data.get("mhub_name") or mhub_data.get("mhub_official_name"),
                    "serial_number": mhub_data.get("serial_number"),
                }

        except TimeoutError:
            return {"valid": False, "error": "timeout_connect"}
        except Exception as exc:
            _LOGGER.debug("Config flow connection failed for %s: %s", host, exc)
            return {"valid": False, "error": "cannot_connect"}


class MHUBOptionsFlow(config_entries.OptionsFlow):
    """Configure per-zone IR/CEC exposure."""

    def __init__(self) -> None:
        self._zones: list[dict[str, Any]] = []
        self._zone_methods: dict[str, str] = {}
        self._zone_commands: dict[str, list[int] | None] = {}
        self._zone_key_map: dict[str, str] = {}
        self._zones_needing_commands: list[str] = []
        self._current_zone: str | None = None
        self._ir_commands: dict[str, list[dict[str, Any]]] = {}
        self._cec_commands: list[dict[str, Any]] = []
        self._ir_pending: dict[str, Any] | None = None
        self._ir_edit_id: str | None = None
        self._ir_reply = ""

    async def async_step_init(self, user_input=None):
        """Main Configure menu."""
        if not self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id):
            return self.async_abort(reason="not_loaded")
        return self.async_show_menu(
            step_id="init",
            menu_options=["zones", "custom_ir_add", "custom_ir_manage"],
        )

    async def async_step_zones(self, user_input=None):
        coordinator = self.hass.data[DOMAIN].get(self.config_entry.entry_id)
        if not coordinator:
            return self.async_abort(reason="not_loaded")

        self._zones = coordinator.zones_config()
        existing_zones = self.config_entry.options.get("zones", {})

        if user_input is not None:
            for field_key, zone_id in self._zone_key_map.items():
                self._zone_methods[zone_id] = user_input.get(field_key, CONTROL_METHOD_NONE)

            if any(method == CONTROL_METHOD_CEC for method in self._zone_methods.values()):
                self._cec_commands = coordinator.data.get("cec_commands", []) or []

            output_to_zone = coordinator.data.get("output_to_zone", {}) or {}
            zone_to_output = {zone_id: output_id for output_id, zone_id in output_to_zone.items()}
            output_to_ir_port = {
                output_id: port_id
                for port_id, output_id in (coordinator.data.get("ir_port_to_output", {}) or {}).items()
            }

            for zone in self._zones:
                zone_id = zone["zone_id"]
                if self._zone_methods.get(zone_id) != CONTROL_METHOD_IR:
                    continue

                output_id = zone_to_output.get(zone_id)
                ir_port = output_to_ir_port.get(output_id) if output_id else None
                if not ir_port:
                    self._ir_commands[zone_id] = []
                    continue

                self._ir_commands[zone_id] = _extract_ir_commands_for_port(coordinator, ir_port)

            self._zones_needing_commands = [
                zone["zone_id"]
                for zone in self._zones
                if self._zone_methods.get(zone["zone_id"]) in (CONTROL_METHOD_IR, CONTROL_METHOD_CEC)
            ]

            return await self._next_zone_step()

        schema_dict = {}
        self._zone_key_map = {}

        for zone in self._zones:
            zone_id = zone["zone_id"]
            zone_label = zone.get("zone_label", zone_id)
            current_method = existing_zones.get(zone_id, {}).get("control_method", CONTROL_METHOD_NONE)
            field_key = f"zone_{zone_label.lower().replace(' ', '_').replace('/', '_')}"
            self._zone_key_map[field_key] = zone_id
            schema_dict[vol.Optional(field_key, default=current_method)] = vol.In(
                {
                    CONTROL_METHOD_IR: "IR (uControl pack)",
                    CONTROL_METHOD_CEC: "CEC",
                    CONTROL_METHOD_NONE: "None",
                }
            )

        zone_list = "\n".join(f"- {zone.get('zone_label', zone['zone_id'])}" for zone in self._zones)

        return self.async_show_form(
            step_id="zones",
            data_schema=vol.Schema(schema_dict),
            description_placeholders={
                "zone_count": str(len(self._zones)),
                "zone_list": zone_list,
            },
        )

    async def async_step_zone_commands(self, user_input=None):
        if user_input is not None:
            selected = user_input.get("commands", [])
            self._zone_commands[self._current_zone] = [int(c) for c in selected]
            return await self._next_zone_step()

        zone_id = self._current_zone
        method = self._zone_methods.get(zone_id, CONTROL_METHOD_NONE)
        zone_label = next(
            (z.get("zone_label", zone_id) for z in self._zones if z["zone_id"] == zone_id),
            zone_id,
        )
        existing_zones = self.config_entry.options.get("zones", {})
        existing_commands = existing_zones.get(zone_id, {}).get("commands")

        commands = self._ir_commands.get(zone_id, []) if method == CONTROL_METHOD_IR else self._cec_commands
        if not commands:
            self._zone_commands[zone_id] = None
            return await self._next_zone_step()

        command_options = {
            str(cmd["id"]): cmd.get("label", str(cmd["id"]))
            for cmd in commands
            if cmd.get("id") is not None
        }

        if existing_commands is None:
            default_commands = list(command_options.keys())
        else:
            default_commands = [str(c) for c in existing_commands if str(c) in command_options]

        return self.async_show_form(
            step_id="zone_commands",
            data_schema=vol.Schema(
                {
                    vol.Optional("commands", default=default_commands): cv.multi_select(command_options)
                }
            ),
            description_placeholders={
                "zone_label": str(zone_label),
                "method": method.upper(),
                "command_count": str(len(commands)),
            },
        )

    async def _next_zone_step(self):
        if self._zones_needing_commands:
            self._current_zone = self._zones_needing_commands.pop(0)
            return await self.async_step_zone_commands()
        return self._save_options()

    def _save_options(self):
        zones_options: dict[str, dict[str, Any]] = {}
        for zone in self._zones:
            zone_id = zone["zone_id"]
            method = self._zone_methods.get(zone_id, CONTROL_METHOD_NONE)
            if method == CONTROL_METHOD_NONE:
                zones_options[zone_id] = {"control_method": CONTROL_METHOD_NONE}
            else:
                zones_options[zone_id] = {
                    "control_method": method,
                    "commands": self._zone_commands.get(zone_id),
                }

        # Keep every other option (custom IR, import flag) intact.
        return self.async_create_entry(
            title="", data={**self.config_entry.options, "zones": zones_options}
        )

    # ── Custom IR: add / test / edit / remove ───────────────────────────

    def _coordinator(self):
        return self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)

    def _ir_targets(self) -> dict[str, str]:
        """Every output and input that has an IR port: {target: label}."""
        coordinator = self._coordinator()
        targets: dict[str, str] = {}
        if not coordinator:
            return targets

        ir_outputs = {str(o).lower() for o in (coordinator.data.get("ir_port_to_output") or {}).values()}
        zone_labels = coordinator.output_to_zone_label()
        for output_id, output_label in coordinator.video_output_labels().items():
            if output_id in ir_outputs:
                name = zone_labels.get(output_id) or output_label
                targets[f"output_{output_id}"] = f"{name} (output {output_id.upper()})"

        info = coordinator.data.get("info", {}) or {}
        backwards = ((info.get("io_data", {}) or {}).get("ir", {}) or {}).get("backwards", {}) or {}
        try:
            input_ports = int(backwards.get("ports") or 0) if backwards.get("start_id") is not None else 0
        except (TypeError, ValueError):
            input_ports = 0
        sources = coordinator.video_input_labels()
        for number in range(1, input_ports + 1):
            name = sources.get(str(number)) or f"Input {number}"
            targets[f"input_{number}"] = f"{name} (input {number})"
        return targets

    def _ir_schema(self, editing: bool) -> vol.Schema:
        from .custom_ir import custom_ir_commands

        devices = sorted({c["device"] for c in custom_ir_commands(self.config_entry)}, key=str.lower)
        targets = self._ir_targets()
        current = (self._ir_pending or {}).get("target")
        if current and current not in targets:
            targets[current] = f"{current} (no IR port found)"

        fields: dict[Any, Any] = {
            vol.Required("device"): SelectSelector(
                SelectSelectorConfig(options=devices, custom_value=True, mode=SelectSelectorMode.DROPDOWN)
            ),
            vol.Required("name"): TextSelector(),
            vol.Required("target"): SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=k, label=v) for k, v in targets.items()],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("code"): TextSelector(TextSelectorConfig(multiline=True)),
            vol.Optional("test", default=True): BooleanSelector(),
        }
        if editing:
            fields[vol.Optional("delete", default=False)] = BooleanSelector()
        return vol.Schema(fields)

    def _ir_validate(self, user_input: dict[str, Any]) -> dict[str, str]:
        from .custom_ir import custom_ir_commands
        from .ir_codes import code_to_pronto

        errors: dict[str, str] = {}
        device = str(user_input.get("device") or "").strip()
        name = str(user_input.get("name") or "").strip()
        target = str(user_input.get("target") or "").strip().lower()
        code = str(user_input.get("code") or "").strip()

        if not device:
            errors["device"] = "required"
        if not name:
            errors["name"] = "required"
        if not target:
            errors["target"] = "required"

        pronto = None
        try:
            pronto = code_to_pronto(code)
        except ValueError as exc:
            errors["code"] = "broadlink_rf" if str(exc) == "rf" else "invalid_code"

        for cmd in custom_ir_commands(self.config_entry):
            if cmd.get("id") == self._ir_edit_id:
                continue
            if cmd["device"].lower() == device.lower() and cmd["name"].lower() == name.lower():
                errors["name"] = "duplicate"
                break

        self._ir_pending = {
            "device": device,
            "name": name,
            "target": target,
            "code": code,
            "pronto": pronto,
            "test": bool(user_input.get("test", True)),
        }
        return errors

    async def _ir_send_test(self) -> str | None:
        """Fire the pending code once. Returns an error key, or None if the hub took it."""
        from . import _map_target_to_port

        coordinator = self._coordinator()
        if not coordinator:
            return "not_loaded"
        port = _map_target_to_port(coordinator, self._ir_pending["target"])
        if port is None:
            return "no_ir_port"
        try:
            status, body = await coordinator.api.send_pronto_ir_checked(port, self._ir_pending["pronto"])
        except Exception as exc:  # noqa: BLE001 - shown to the user
            self._ir_reply = str(exc)
            return "send_failed"
        self._ir_reply = f"HTTP {status}: {' '.join(str(body).split())[:150]}"
        _LOGGER.info("Custom IR test on port %s -> %s", port, self._ir_reply)
        return None if status == 200 else "send_failed"

    async def _ir_form(self, editing: bool, errors: dict[str, str] | None = None):
        schema = self._ir_schema(editing)
        suggested = {k: v for k, v in (self._ir_pending or {}).items() if k in ("device", "name", "target", "code", "test")}
        return self.async_show_form(
            step_id="custom_ir_edit" if editing else "custom_ir_add",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors or {},
            description_placeholders={"reply": getattr(self, "_ir_reply", "")},
        )

    async def _ir_submit(self, user_input: dict[str, Any], editing: bool):
        if editing and user_input.get("delete"):
            return self._ir_save(delete=True)
        errors = self._ir_validate(user_input)
        if not errors and self._ir_pending["test"]:
            error = await self._ir_send_test()
            if error:
                errors["base"] = error
            else:
                return await self.async_step_custom_ir_test()
        if errors:
            return await self._ir_form(editing, errors)
        return self._ir_save()

    async def async_step_custom_ir_add(self, user_input=None):
        if user_input is None:
            self._ir_edit_id = None
            self._ir_pending = {"test": True}
            if not self._ir_targets():
                return self.async_abort(reason="no_ir_ports")
            return await self._ir_form(False)
        return await self._ir_submit(user_input, False)

    async def async_step_custom_ir_manage(self, user_input=None):
        from .custom_ir import custom_ir_commands

        commands = custom_ir_commands(self.config_entry)
        if not commands:
            return self.async_abort(reason="no_custom_ir")

        if user_input is not None:
            chosen = next((c for c in commands if c.get("id") == user_input.get("command")), None)
            if chosen:
                self._ir_edit_id = chosen["id"]
                self._ir_pending = {**chosen, "test": False}
                return await self._ir_form(True)

        targets = self._ir_targets()
        options = [
            SelectOptionDict(
                value=c["id"],
                label=f"{c['device']} – {c['name']} · {targets.get(c['target'], c['target'])}",
            )
            for c in sorted(commands, key=lambda c: (c["device"].lower(), c["name"].lower()))
        ]
        return self.async_show_form(
            step_id="custom_ir_manage",
            data_schema=vol.Schema(
                {vol.Required("command"): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
                )}
            ),
        )

    async def async_step_custom_ir_edit(self, user_input=None):
        if user_input is None:
            return await self._ir_form(True)
        return await self._ir_submit(user_input, True)

    async def async_step_custom_ir_test(self, user_input=None):
        pending = self._ir_pending
        return self.async_show_menu(
            step_id="custom_ir_test",
            menu_options=["custom_ir_save", "custom_ir_resend", "custom_ir_back"],
            description_placeholders={
                "name": pending["name"],
                "device": pending["device"],
                "target": self._ir_targets().get(pending["target"], pending["target"]),
                "reply": getattr(self, "_ir_reply", ""),
            },
        )

    async def async_step_custom_ir_save(self, user_input=None):
        return self._ir_save()

    async def async_step_custom_ir_resend(self, user_input=None):
        error = await self._ir_send_test()
        if error:
            return await self._ir_form(self._ir_edit_id is not None, {"base": error})
        return await self.async_step_custom_ir_test()

    async def async_step_custom_ir_back(self, user_input=None):
        return await self._ir_form(self._ir_edit_id is not None)

    def _ir_save(self, delete: bool = False):
        from .custom_ir import OPT_CUSTOM_IR, custom_ir_commands, new_command_id

        commands = [c for c in custom_ir_commands(self.config_entry) if c.get("id") != self._ir_edit_id]
        if not delete:
            pending = self._ir_pending
            commands.append({
                "id": self._ir_edit_id or new_command_id(),
                "device": pending["device"],
                "name": pending["name"],
                "target": pending["target"],
                "code": pending["pronto"],
            })
        return self.async_create_entry(
            title="", data={**self.config_entry.options, OPT_CUSTOM_IR: commands}
        )


def _extract_ir_commands_for_port(coordinator, port_id: int) -> list[dict[str, Any]]:
    for pack in (coordinator.data.get("ir_devices", {}) or {}).values():
        if pack.get("_port_id") != port_id:
            continue

        commands = pack.get("ir_pack") or pack.get("irpack") or []
        normalized = []
        for command in commands:
            command_id = command.get("command_id") or command.get("id")
            if command_id is None:
                continue
            normalized.append({"id": int(command_id), "label": command.get("label", str(command_id))})
        return normalized
    return []
