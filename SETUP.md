# tvOS Suite for Home Assistant

Pair Home Assistant with a tvOS Suite television or desktop preview. Each television has its own list of scenes, scripts, and cameras. Scenes and scripts both appear under Home in Control Center.

## Installation

Add this repository to HACS as an **Integration**, install it and restart Home Assistant. For a local checkout, copy `custom_components/tvos_suite` into Home Assistant's `custom_components` directory.

Use **Settings → Devices & services → Add integration → tvOS Suite**. Enter the television's address and the six-digit code it displays. Home Assistant can also discover it by SSDP on the local network. TCP 47990 is the default pairing and command port. UDP 1900 carries discovery and advertises the current TCP port. If discovery is off and the port changes, use Reconfigure on the Home Assistant device entry. Repeat for each television. Edit a device's integration options to change its exposed entities.

The receiver uses HTTPS and pins the television's certificate after identification. Confirm the code on the intended television during first-time pairing. The launcher only receives links to the exposed camera endpoints. It does not receive a Home Assistant login token. Home Assistant needs an internal URL reachable from the television, with HTTPS recommended when available.

The desktop preview can run the same receiver with:

```powershell
uv run --gui-script tools/preview/preview.py --home-assistant --windowed
```

## Automation actions

```yaml
action: tvos_suite.notify
data:
  content: The laundry is done.
  icon: checkmark.circle.fill
  duration: 10
```

The icon and duration are optional. The default is a bell and 10 seconds. Supported icons include `bell.fill`, `house.fill`, `heart.fill`, `checkmark.circle.fill`, `exclamationmark.triangle.fill` and Unicode pictographs.

```yaml
action: tvos_suite.doorbell
data:
  camera_entity_id: camera.front_door
  snapshot: /local/front-door.jpg
```

Expose the camera to that television first. Send a JPEG or PNG from Home Assistant's `www` or configured media folders, a JPEG/PNG data URL, or `camera` to request a fresh still. An already captured event snapshot avoids waiting for a camera round trip.

When several televisions are paired, select a device in the action editor or include its `device_id` in the action data. A camera connection opens only when the television needs the feed. The live view uses a stream source provided by the HA camera integration and FFmpeg on the Home Assistant host. If live video is unavailable, the launcher retains the snapshot.

