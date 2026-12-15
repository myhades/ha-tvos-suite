"""Pair a TV, then choose the Home Assistant entities it may access."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import ipaddress
import re
import secrets
from urllib.parse import urlsplit

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import ssdp
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import selector

from . import (
    CAMERAS, DEFAULT_PORT, DOMAIN, MAX_CAMERAS, NEARBY_ACCESSORIES, SCENES, SCENE_ACTIONS, WEATHER,
    DeviceError, Receiver, fingerprint, is_power_accessory,
)

NETWORK_ERRORS = (aiohttp.ClientError, OSError, TimeoutError, ValueError)
CODE = re.compile(r"[0-9]{6}")


def normalize_host(value):
    host = value.strip()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", host):
            raise ValueError("Enter a host name or IP address.") from None
        return host


class NearbyAccessorySteps:
    """Collect a separate, optional assignment for each camera."""

    async def start_accessories(self, user_input, current, step_id):
        self.entities = {key: list(dict.fromkeys(user_input.get(key, ()))) for key in (SCENES, CAMERAS)}
        if any(entity.partition(".")[0] not in SCENE_ACTIONS for entity in self.entities[SCENES]):
            return self.async_show_form(
                step_id=step_id, data_schema=entities_schema(user_input),
                errors={SCENES: "invalid_scene"},
            )
        if len(self.entities[CAMERAS]) > MAX_CAMERAS:
            return self.async_show_form(
                step_id=step_id, data_schema=entities_schema(user_input),
                errors={CAMERAS: "too_many_cameras"},
            )
        if user_input.get(WEATHER):
            self.entities[WEATHER] = user_input[WEATHER]
        self.previous_accessories = current.get(NEARBY_ACCESSORIES, {})
        self.assignments = {}
        self.previous_streams = current.get("fallback_streams", {})
        self.streams = {}
        self.camera_step = 0
        return await self.async_step_nearby_accessories()

    async def async_step_nearby_accessories(self, user_input=None):
        cameras = self.entities[CAMERAS]
        if self.camera_step == len(cameras):
            return self.finish_entities({**self.entities, NEARBY_ACCESSORIES: self.assignments, "fallback_streams": self.streams})
        camera_id = cameras[self.camera_step]
        previous = self.previous_accessories.get(camera_id, [])
        eligible = {state.entity_id for state in self.hass.states.async_all()
                    if is_power_accessory(self.hass, state)}
        eligible.update(previous)
        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input.get(NEARBY_ACCESSORIES, ())))
            stream = user_input.get("fallback_stream", "").strip()
            if stream and not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}", stream):
                errors["fallback_stream"] = "invalid_stream"
            elif all(entity_id in eligible for entity_id in selected):
                if stream:
                    self.streams[camera_id] = stream
                if selected:
                    self.assignments[camera_id] = selected
                self.camera_step += 1
                return await self.async_step_nearby_accessories()
            else:
                errors[NEARBY_ACCESSORIES] = "invalid_accessory"
        state = self.hass.states.get(camera_id)
        schema = {
            vol.Optional(NEARBY_ACCESSORIES, default=previous): selector.EntitySelector(
                selector.EntitySelectorConfig(include_entities=sorted(eligible), multiple=True)
            )
        } if eligible else {}
        schema[vol.Optional("fallback_stream", default=self.previous_streams.get(camera_id, ""))] = str
        return self.async_show_form(
            step_id="nearby_accessories", data_schema=vol.Schema(schema), errors=errors,
            description_placeholders={"camera": state.name if state else camera_id},
            last_step=self.camera_step == len(cameras) - 1,
        )


class TvOSSuiteConfigFlow(NearbyAccessorySteps, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self.target = None
        self.receiver = None
        self.pair_id = None
        self.device = None
        self.pin = None
        self.token = None

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input:
            try:
                self.target = normalize_host(user_input[CONF_HOST]), user_input[CONF_PORT]
                await self.identify()
                return await self.start_pairing()
            except DeviceError as error:
                errors["base"] = "pairing_busy" if error.code == "pairing_busy" else "cannot_connect"
            except NETWORK_ERRORS:
                errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="user", errors=errors, data_schema=vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        }))

    async def async_step_ssdp(self, discovery_info: ssdp.SsdpServiceInfo):
        try:
            address = urlsplit(discovery_info.ssdp_location or "")
            if not address.hostname or address.scheme not in ("http", "https"):
                return self.async_abort(reason="cannot_connect")
            self.target = normalize_host(address.hostname), address.port or DEFAULT_PORT
            await self.identify(check_existing=False)
            await self.async_set_unique_id(self.device["id"])
            existing = next((entry for entry in self._async_current_entries()
                             if entry.unique_id == self.device["id"]), None)
            updates = self.endpoint() if existing and existing.data["fingerprint"] == self.pin else None
            self._abort_if_unique_id_configured(updates=updates)
        except (DeviceError, *NETWORK_ERRORS):
            return self.async_abort(reason="cannot_connect")
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(self, user_input=None):
        if user_input is not None:
            try:
                return await self.start_pairing()
            except DeviceError as error:
                return self.async_abort(reason="pairing_busy" if error.code == "pairing_busy" else "cannot_connect")
            except NETWORK_ERRORS:
                return self.async_abort(reason="cannot_connect")
        return self.async_show_form(step_id="discovery_confirm",
                                    description_placeholders={"name": self.device["name"]})

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        entry = self._get_reauth_entry()
        if user_input is not None:
            self.target = entry.data[CONF_HOST], entry.data[CONF_PORT]
            try:
                await self.identify()
                if self.device["id"] != entry.unique_id:
                    return self.async_abort(reason="wrong_device")
                return await self.start_pairing()
            except (DeviceError, *NETWORK_ERRORS):
                return self.async_abort(reason="cannot_connect")
        return self.async_show_form(step_id="reauth_confirm", description_placeholders={"name": entry.title})

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            try:
                self.target = normalize_host(user_input[CONF_HOST]), user_input[CONF_PORT]
                await self.identify(check_existing=False)
                if self.device["id"] != entry.unique_id or self.pin != entry.data["fingerprint"]:
                    return self.async_abort(reason="wrong_device")
                return self.async_update_reload_and_abort(entry, data_updates=self.endpoint())
            except (DeviceError, *NETWORK_ERRORS):
                errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="reconfigure", errors=errors, data_schema=vol.Schema({
            vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
            vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): vol.All(vol.Coerce(int), vol.Range(min=1024, max=65535)),
        }))

    def endpoint(self):
        return {CONF_HOST: self.target[0], CONF_PORT: self.target[1]}

    async def identify(self, check_existing=True):
        host, port = self.target
        self.pin = await fingerprint(host, port)
        self.receiver = Receiver(self.hass, host, port, self.pin)
        self.device = await self.receiver.request("info")
        if self.device.get("protocol") != 1 or not self.device.get("id") or not self.device.get("name"):
            raise ValueError("Invalid discovery response")
        if check_existing and self.source != config_entries.SOURCE_REAUTH:
            await self.async_set_unique_id(self.device["id"])
            self._abort_if_unique_id_configured()

    async def start_pairing(self):
        reply = await self.receiver.request("pair", {})
        self.pair_id = reply["id"]
        expires_in = reply.get("expiresIn")
        lifetime = min(expires_in, 120) if type(expires_in) is int and expires_in > 0 else 60
        self.hass.async_create_background_task(
            self.watch_flow(lifetime), f"{DOMAIN}_pairing", eager_start=False,
        )
        return await self.async_step_code()

    async def watch_flow(self, lifetime):
        for _ in range(lifetime):
            await asyncio.sleep(1)
            if not self.pair_id:
                return
            if not any(row["flow_id"] == self.flow_id for row in
                       self.hass.config_entries.flow.async_progress_by_handler(DOMAIN)):
                await self.cancel_pairing()
                return

    async def cancel_pairing(self):
        pair_id, self.pair_id = self.pair_id, None
        if pair_id:
            with suppress(DeviceError, *NETWORK_ERRORS):
                await self.receiver.request("pair/cancel", {"id": pair_id})

    async def async_step_code(self, user_input=None):
        errors = {}
        if user_input is not None:
            code = user_input.get("code", "").strip()
            if not CODE.fullmatch(code):
                errors["code"] = "invalid_code"
            else:
                try:
                    reply = await self.receiver.request("pair/confirm", {"id": self.pair_id, "code": code})
                    self.token = reply["token"]
                    self.pair_id = None
                    if self.source == config_entries.SOURCE_REAUTH:
                        return self.async_update_reload_and_abort(
                            self._get_reauth_entry(), data_updates={
                                "fingerprint": self.pin, "token": self.token,
                            },
                        )
                    return await self.async_step_entities()
                except DeviceError as error:
                    if error.code == "pairing_expired":
                        self.pair_id = None
                        return self.async_abort(reason="pairing_expired")
                    errors["code"] = "invalid_code"
                except NETWORK_ERRORS:
                    errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="code", errors=errors,
                                    description_placeholders={"name": self.device["name"]},
                                    data_schema=vol.Schema({vol.Required("code"): str}))

    async def async_step_entities(self, user_input=None):
        if user_input is not None:
            return await self.start_accessories(user_input, {}, "entities")
        return self.async_show_form(step_id="entities", data_schema=entities_schema({}))

    def finish_entities(self, options):
        return self.async_create_entry(title=self.device["name"], data={
            **self.endpoint(), "fingerprint": self.pin, "token": self.token,
            "camera_key": secrets.token_urlsafe(32),
        }, options=options)

    @staticmethod
    def async_get_options_flow(config_entry):
        return TvOSSuiteOptionsFlow()


def entities_schema(current):
    return vol.Schema({
        vol.Optional(SCENES, default=current.get(SCENES, [])): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=list(SCENE_ACTIONS), multiple=True)),
        vol.Optional(CAMERAS, default=current.get(CAMERAS, [])): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="camera", multiple=True)),
        vol.Optional(WEATHER, description={"suggested_value": current[WEATHER]} if current.get(WEATHER) else {}):
            selector.EntitySelector(selector.EntitySelectorConfig(domain="weather", multiple=False)),
    })


class TvOSSuiteOptionsFlow(NearbyAccessorySteps, config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return await self.start_accessories(user_input, self.config_entry.options, "init")
        return self.async_show_form(step_id="init", data_schema=entities_schema(self.config_entry.options))

    def finish_entities(self, options):
        return self.async_create_entry(title="", data=options)

