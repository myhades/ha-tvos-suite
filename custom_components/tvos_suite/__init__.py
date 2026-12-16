"""Home Assistant companion for tvOS Suite."""
from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import logging
from pathlib import Path
import secrets
import ssl
from urllib.parse import unquote, urlsplit

import aiohttp
from aiohttp import web
import voluptuous as vol

from homeassistant.components import camera
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv, device_registry as dr, network
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event

DOMAIN = "tvos_suite"
DEFAULT_PORT = 47990
API = "/api/tvos_suite/cameras"
CAMERAS = "cameras"
MAX_CAMERAS = 9
SCENES = "scenes"
# Single actions with an entity target and no required user parameters.
# Never infer turn_on from a switch or accept a service name from the TV.
SCENE_ACTIONS = {
    "scene": "turn_on",
    "script": "turn_on",
    "button": "press",
    "input_button": "press",
    "automation": "trigger",
}
WEATHER = "weather"
NEARBY_ACCESSORIES = "nearby_accessories"
MAX_SNAPSHOT = 4 * 1024 * 1024
_LOGGER = logging.getLogger(__name__)
NO_POWER_STATE = {"", "unknown", "unavailable"}
OFF_STATES = {"off", "standby", "inactive", "disabled", "false", "0"}
POWER_FEATURES = {
    "media_player": MediaPlayerEntityFeature.TURN_ON | MediaPlayerEntityFeature.TURN_OFF,
    "climate": ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF,
}


def is_power_accessory(hass, state):
    """Include entities with readable power and both power actions."""
    if not all(hass.services.has_service(state.domain, service) for service in ("turn_on", "turn_off")):
        return False
    if state.state.strip().lower() in NO_POWER_STATE:
        return False
    power = POWER_FEATURES.get(state.domain)
    if power is not None:
        return state.attributes.get("supported_features", 0) & power == power
    # Event/command timestamps never give a current power state.
    if len(state.state) > 10:
        try:
            datetime.fromisoformat(state.state)
        except ValueError:
            pass
        else:
            return False
    return True


def accessory_power(hass, state):
    if state is None or not is_power_accessory(hass, state):
        return None
    return state.state.strip().lower() not in OFF_STATES


def accessory_type(state, entity_id):
    domain = entity_id.split(".", 1)[0]
    device_class = state.attributes.get("device_class") if state else None
    if domain == "media_player":
        return "television" if device_class in (None, "tv") else "speaker"
    if domain == "switch" and device_class == "outlet":
        return "outlet"
    return domain if domain in ("light", "fan", "humidifier", "air_purifier") else "switch"

NOTIFY = vol.Schema({
    vol.Required("title"): vol.All(cv.string, str.strip, vol.Length(min=1, max=128)),
    vol.Optional("content", default=""): vol.All(vol.DefaultTo(""), cv.string, str.strip, vol.Length(max=512)),
    vol.Optional("icon", default=""): vol.All(vol.DefaultTo(""), cv.string, str.strip, vol.Length(max=80)),
    vol.Optional("duration", default=10): vol.All(vol.Coerce(int), vol.Range(min=1, max=300)),
    vol.Optional("multiline", default=False): cv.boolean,
    vol.Optional("device_id"): cv.string,
})
DOORBELL = vol.Schema({
    vol.Required("camera_entity_id"): cv.entity_domain("camera"),
    vol.Optional("snapshot", default=""): vol.Any(None, cv.string),
    vol.Optional("duration", default=30): vol.All(vol.Coerce(int), vol.Range(min=1, max=300)),
    vol.Optional("device_id"): cv.string,
})


class DeviceError(Exception):
    """An error returned by the receiver."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


async def fingerprint(host, port):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    async with asyncio.timeout(5):
        _, writer = await asyncio.open_connection(host, port, ssl=context, server_hostname=host)
        try:
            return hashlib.sha256(writer.get_extra_info("ssl_object").getpeercert(binary_form=True)).hexdigest()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


class Receiver:
    def __init__(self, hass, host, port, pin, token=""):
        self.session = async_get_clientsession(hass)
        self.url = f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"
        self.pin = aiohttp.Fingerprint(bytes.fromhex(pin))
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def request(self, path, data=None, timeout=8):
        method = "GET" if data is None else "POST"
        async with self.session.request(method, self.url + "/v1/" + path, json=data,
                                        ssl=self.pin, headers=self.headers,
                                        timeout=aiohttp.ClientTimeout(total=timeout),
                                        allow_redirects=False) as response:
            if response.status >= 300:
                try:
                    result = await response.json()
                except (ValueError, aiohttp.ClientError):
                    result = {}
                raise DeviceError(response.status, result.get("error", "receiver_error"))
            return await response.json()


def environment(hass, weather_id):
    """Share only the condition, hemisphere and next solar events in Unix milliseconds."""
    data = {}
    latitude = getattr(hass.config, "latitude", None)
    if type(latitude) in (float, int) and -90 <= latitude <= 90:
        data["hemisphere"] = "south" if latitude < 0 else "north"
    weather = hass.states.get(weather_id) if weather_id else None
    if weather and weather.state not in ("unknown", "unavailable"):
        data["weather"] = weather.state
    sun = hass.states.get("sun.sun")
    if sun and sun.state in ("above_horizon", "below_horizon"):
        for key, attr in (("sunrise", "next_rising"), ("sunset", "next_setting")):
            with suppress(ValueError, TypeError, OverflowError, OSError):
                event = datetime.fromisoformat(sun.attributes.get(attr))
                if event.tzinfo:
                    data[key] = int(event.timestamp() * 1000)
    return data


@dataclass
class PairedDevice:
    entry: ConfigEntry
    receiver: Receiver
    ha_base: str
    device_id: str = ""
    catalog_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ring_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    config_changed: asyncio.Event = field(default_factory=asyncio.Event)
    retry_config: bool = False

    @property
    def exposed_cameras(self):
        return self.entry.options.get(CAMERAS, ())[:MAX_CAMERAS]

    @property
    def exposed_scenes(self):
        return self.entry.options.get(SCENES, ())

    def nearby(self, camera_id):
        if camera_id not in self.exposed_cameras:
            return ()
        return self.entry.options.get(NEARBY_ACCESSORIES, {}).get(camera_id, ())

    def describe_accessory(self, hass, entity_id, state):
        return {"id": entity_id, "title": state.name if state else entity_id,
                "type": accessory_type(state, entity_id), "on": accessory_power(hass, state)}

    @callback
    def watch_config(self, hass):
        entities = {entity for camera_id in self.exposed_cameras for entity in self.nearby(camera_id)}
        weather_id = self.entry.options.get(WEATHER)
        entities.update(self.exposed_cameras)
        entities.add("sun.sun")
        if weather_id:
            entities.add(weather_id)

        @callback
        def changed(event):
            entity_id = event.data["entity_id"]

            def relevant(state):
                if not state:
                    return None
                if entity_id in self.exposed_cameras:
                    return state.state == "unavailable", state.name
                if entity_id == "sun.sun":
                    return state.state, state.attributes.get("next_rising"), state.attributes.get("next_setting")
                if entity_id == weather_id:
                    return state.state
                return self.describe_accessory(hass, entity_id, state)

            if relevant(event.data["old_state"]) != relevant(event.data["new_state"]):
                self.config_changed.set()

        @callback
        def location_changed(event):
            self.config_changed.set()

        self.entry.async_on_unload(hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, location_changed))
        self.entry.async_on_unload(async_track_state_change_event(hass, entities, changed))
        self.entry.async_create_background_task(hass, self.publish_changes(hass),
                                                f"{DOMAIN}_config_{self.entry.entry_id}")

    async def publish_changes(self, hass):
        while True:
            await self.config_changed.wait()
            await asyncio.sleep(.1)
            self.config_changed.clear()
            try:
                await self.send_catalog(hass)
            except (DeviceError, aiohttp.ClientError, OSError, TimeoutError):
                # A dropped update can otherwise leave yesterday's weather until the next change.
                self.retry_config = True

    def fallback(self, entity_id):
        stream = self.entry.options.get("fallback_streams", {}).get(entity_id)
        return f"rtsp://127.0.0.1:8554/{stream}" if stream else None

    def urls(self, entity_id):
        path = f"{API}/{self.entry.data['camera_key']}/{entity_id}"
        return {
            "image": self.ha_base + path + "/snapshot",
            "stream": {"transport": "jpeg-websocket", "mjpeg": self.ha_base + path + "/live",
                       "url": "ws" + self.ha_base[4:] + path + "/live"},
        }

    async def send_catalog(self, hass):
        def describe(entity_id):
            state = hass.states.get(entity_id)
            result = {"id": entity_id, "title": state.name if state else entity_id}
            if entity_id.startswith("camera.") and (state is None or state.state == "unavailable"):
                result["available"] = False
            return result
        async with self.catalog_lock:
            await self.receiver.request("config", {
                "cameras": [describe(e) | self.urls(e) | {
                    "accessories": [self.describe_accessory(hass, entity, hass.states.get(entity))
                                    for entity in self.nearby(e)]
                } for e in self.exposed_cameras],
                "scenes": [describe(e) for e in self.exposed_scenes],
                "environment": environment(hass, self.entry.options.get(WEATHER)),
            })
            self.retry_config = False

    async def activate_scene(self, hass, action):
        entity_id = action.get("entity_id")
        request_id = action.get("request_id")
        ok = False
        try:
            if not isinstance(entity_id, str) or entity_id not in self.exposed_scenes:
                return
            domain = entity_id.partition(".")[0]
            service = SCENE_ACTIONS.get(domain)
            state = hass.states.get(entity_id)
            if not service or state is None or state.state == "unavailable":
                return
            data = {"entity_id": entity_id}
            if domain == "automation":
                data["skip_condition"] = False
            # Wait for the service, not for the end of a script started via script.turn_on.
            await hass.services.async_call(domain, service, data, blocking=True)
            ok = True
        except (HomeAssistantError, ValueError, OSError, TimeoutError) as error:
            _LOGGER.warning("Scene action failed for %s: %s", entity_id, error)
        finally:
            if request_id:
                with suppress(DeviceError, aiohttp.ClientError, OSError, TimeoutError):
                    await self.receiver.request("scene-result", {"request_id": request_id, "ok": ok})

    async def toggle_accessory(self, hass, action):
        entity_id = action.get("entity_id")
        if entity_id not in self.nearby(action.get("camera_id")):
            return
        state = hass.states.get(entity_id)
        power = accessory_power(hass, state)
        if power is not None:
            await hass.services.async_call(state.domain, "turn_off" if power else "turn_on",
                                           {"entity_id": entity_id}, blocking=True)

    async def listen(self, hass):
        delay = 1
        while True:
            try:
                await self.send_catalog(hass)
                while True:
                    events = await self.receiver.request("actions", timeout=25)
                    if self.retry_config:
                        self.config_changed.set()
                    delay = 1
                    for action in events.get("actions", ()):
                        entity = action.get("entity_id")
                        try:
                            if action.get("type") == "accessory":
                                await self.toggle_accessory(hass, action)
                            elif action.get("type") == "scene":
                                self.entry.async_create_background_task(
                                    hass, self.activate_scene(hass, action), f"{DOMAIN}_scene_{entity}"
                                )
                        except HomeAssistantError as error:
                            _LOGGER.warning("Could not activate exposed entity: %s", error)
            except DeviceError as error:
                if error.status == 401:
                    self.entry.async_start_reauth(hass)
                    return
            except aiohttp.ServerFingerprintMismatch:
                self.entry.async_start_reauth(hass)
                return
            except (aiohttp.ClientError, OSError, TimeoutError):
                pass
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)


@dataclass
class Runtime:
    devices: dict
    live_slots: asyncio.Semaphore


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    runtime = Runtime({}, asyncio.Semaphore(4))
    hass.data[DOMAIN] = runtime
    hass.http.register_view(CameraView(hass, runtime))

    def selected(call):
        device_id = call.data.get("device_id")
        choices = [item for item in runtime.devices.values()
                   if device_id is None or item.device_id == device_id]
        if len(choices) != 1:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="select_device")
        return choices[0]

    async def send(device, endpoint, payload):
        try:
            await device.receiver.request(endpoint, payload)
        except (DeviceError, aiohttp.ClientError, OSError, TimeoutError) as error:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="notification_rejected") from error

    async def notify(call: ServiceCall):
        await send(selected(call), "notify",
                   {key: call.data[key] for key in ("title", "content", "icon", "duration", "multiline")})

    async def doorbell(call: ServiceCall):
        device = selected(call)
        entity_id = call.data["camera_entity_id"]
        if entity_id not in device.exposed_cameras:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="camera_not_exposed")
        # Serialize bursts during the first snapshot. Only the receiver knows
        # whether the user has dismissed an earlier ring.
        async with device.ring_locks.setdefault(entity_id, asyncio.Lock()):
            payload = {"camera_id": entity_id, "duration": call.data["duration"]}
            try:
                reply = await device.receiver.request("doorbell/renew", payload)
                if reply.get("renewed"):
                    return
            except DeviceError as error:
                if error.status != 404:
                    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="notification_rejected") from error
            except (aiohttp.ClientError, OSError, TimeoutError) as error:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="notification_rejected") from error
            snapshot = await read_snapshot(hass, entity_id, call.data["snapshot"], device.fallback(entity_id))
            state = hass.states.get(entity_id)
            await send(device, "doorbell", {
                **payload,
                "name": state.name if state else entity_id,
                "snapshot": base64.b64encode(snapshot).decode("ascii"),
                "stream": device.urls(entity_id)["stream"],
            })

    hass.services.async_register(DOMAIN, "notify", notify, schema=NOTIFY)
    hass.services.async_register(DOMAIN, "doorbell", doorbell, schema=DOORBELL)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = entry.data
    device = PairedDevice(entry, Receiver(hass, data["host"], data["port"], data["fingerprint"],
                                         data["token"]), network.get_url(hass, allow_external=False))
    try:
        await device.send_catalog(hass)
    except DeviceError as error:
        if error.status == 401:
            raise ConfigEntryAuthFailed from error
        raise ConfigEntryNotReady from error
    except aiohttp.ServerFingerprintMismatch as error:
        raise ConfigEntryAuthFailed from error
    except (aiohttp.ClientError, OSError, TimeoutError) as error:
        raise ConfigEntryNotReady from error
    registered = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.unique_id)},
        name=entry.title, manufacturer="tvOS Suite",
    )
    device.device_id = registered.id
    hass.data[DOMAIN].devices[entry.entry_id] = device
    entry.async_on_unload(entry.add_update_listener(reload_entry))
    device.watch_config(hass)
    entry.async_create_background_task(hass, device.listen(hass), f"{DOMAIN}_{entry.entry_id}")
    return True


async def reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data[DOMAIN].devices.pop(entry.entry_id, None)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    data = entry.data
    receiver = Receiver(hass, data["host"], data["port"], data["fingerprint"], data["token"])
    with suppress(DeviceError, aiohttp.ClientError, OSError, TimeoutError):
        await receiver.request("unpair", {}, timeout=4)


async def read_snapshot(hass, entity_id, source, fallback=None):
    source = (source or "").strip()
    if not source or source == "camera":
        try:
            image = await camera.async_get_image(hass, entity_id, timeout=6, width=960)
            data = image.content
        except (HomeAssistantError, TimeoutError):
            if not fallback:
                raise
            data = b""
        if fallback and not data.startswith((b"\xff\xd8", b"\x89PNG")):
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-rtsp_transport", "tcp", "-timeout", "8000000",
                "-i", fallback, "-an", "-frames:v", "1", "-vf", "scale=960:-2",
                "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                data, _ = await asyncio.wait_for(process.communicate(), timeout=12)
            except TimeoutError:
                data = b""
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
    elif source.startswith(("data:image/jpeg;base64,", "data:image/png;base64,")):
        encoded = source.partition(",")[2]
        if len(encoded) > (MAX_SNAPSHOT * 4 // 3 + 8):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="snapshot_too_large")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="invalid_snapshot") from error
    else:
        def read_local():
            roots = [Path(hass.config.path("www")), *(Path(p) for p in hass.config.media_dirs.values())]
            url = urlsplit(source)
            path = Path(source)
            if url.scheme == "media-source" and url.netloc == "media_source":
                location = "/media" + unquote(url.path)
            elif not url.scheme and not url.netloc:
                location = unquote(url.path)
            else:
                raise ValueError("expected a local snapshot URL")
            if location.startswith("/local/"):
                path = roots[0] / location.removeprefix("/local/")
            elif location.startswith("/media/"):
                name, _, relative = location.removeprefix("/media/").partition("/")
                if name in hass.config.media_dirs:
                    path = Path(hass.config.media_dirs[name]) / relative
                else:
                    path = Path(location)
            path = path.resolve(strict=True)
            if not any(path.is_relative_to(root.resolve()) for root in roots):
                raise ValueError("snapshot is outside HA www and media folders")
            with path.open("rb") as file:
                return file.read(MAX_SNAPSHOT + 1)
        try:
            data = await hass.async_add_executor_job(read_local)
        except (OSError, ValueError) as error:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="snapshot_source") from error
    if len(data) > MAX_SNAPSHOT or not data.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="snapshot_format")
    return data


class CameraView(HomeAssistantView):
    """Device-scoped camera capability. Only opted-in entities are available."""

    url = API + "/{key}/{entity_id}/{mode}"
    name = "api:tvos_suite:camera"
    requires_auth = False

    def __init__(self, hass, runtime):
        self.hass = hass
        self.runtime = runtime

    async def get(self, request, key, entity_id, mode):
        device = next((d for d in self.runtime.devices.values()
                       if secrets.compare_digest(d.entry.data["camera_key"], key)), None)
        if device is None or entity_id not in device.exposed_cameras:
            raise web.HTTPNotFound
        hass = self.hass
        if mode == "snapshot":
            try:
                image = await camera.async_get_image(hass, entity_id, timeout=6, width=640)
            except (HomeAssistantError, TimeoutError):
                raise web.HTTPServiceUnavailable from None
            if not image.content.startswith((b"\xff\xd8", b"\x89PNG")):
                raise web.HTTPServiceUnavailable
            return web.Response(body=image.content, content_type=image.content_type,
                                headers={"Cache-Control": "no-store"})
        if mode != "live":
            raise web.HTTPNotFound
        if self.runtime.live_slots.locked():
            raise web.HTTPServiceUnavailable
        async with self.runtime.live_slots:
            return await self.live(hass, request, device, entity_id)

    async def live(self, hass, request, device, entity_id):
        try:
            async with asyncio.timeout(8):
                source = await camera.async_get_stream_source(hass, entity_id)
        except (TimeoutError, HomeAssistantError):
            source = None
        if not source or urlsplit(source).scheme not in ("rtsp", "rtsps", "rtmp", "rtmps", "http", "https"):
            source = device.fallback(entity_id)
        if not source:
            raise web.HTTPServiceUnavailable
        multipart = request.headers.get("Accept") == "multipart/x-mixed-replace"
        ws = (web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame",
                                          "Cache-Control": "no-store"}) if multipart
              else web.WebSocketResponse(heartbeat=15, max_msg_size=512))
        await ws.prepare(request)
        command = ["ffmpeg", "-nostdin", "-loglevel", "error"]
        if source.startswith(("rtsp://", "rtsps://")):
            command += ["-rtsp_transport", "tcp", "-timeout", "8000000"]
        else:
            command += ["-rw_timeout", "8000000"]
        command += ["-i", source, "-an", "-vf", "fps=8,scale=640:-2", "-c:v", "mjpeg",
                    "-q:v", "5", "-threads", "1", "-f", "image2pipe", "pipe:1"]
        process = None
        async def disconnected():
            while request.transport and not request.transport.is_closing():
                await asyncio.sleep(.25)

        listener = asyncio.create_task(disconnected() if multipart else ws.receive())
        next_frame = None
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            frames = jpeg_frames(process.stdout)
            while self.runtime.devices.get(device.entry.entry_id) is device:
                next_frame = asyncio.create_task(anext(frames))
                done, _ = await asyncio.wait((listener, next_frame), timeout=12,
                                             return_when=asyncio.FIRST_COMPLETED)
                if listener in done or next_frame not in done:
                    break
                frame = next_frame.result()
                if multipart:
                    header = f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n"
                    await ws.write(header.encode() + frame + b"\r\n")
                else:
                    await ws.send_bytes(frame)
                next_frame = None
        except (StopAsyncIteration, OSError, ConnectionError):
            pass
        finally:
            for task in (listener, next_frame):
                if task and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if process and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()
            if not multipart:
                await ws.close()
        return ws


async def jpeg_frames(reader):
    data = bytearray()
    while chunk := await reader.read(16384):
        data.extend(chunk)
        while True:
            start = data.find(b"\xff\xd8")
            if start < 0:
                del data[:-1]
                break
            if start:
                del data[:start]
            end = data.find(b"\xff\xd9", 2)
            if end < 0:
                if len(data) > MAX_SNAPSHOT:
                    return
                break
            yield bytes(data[:end + 2])
            del data[:end + 2]

