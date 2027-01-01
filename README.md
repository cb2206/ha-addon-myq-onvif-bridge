# myQ ONVIF Bridge – Home Assistant add-on

[![CI](https://github.com/cb2206/ha-addon-myq-onvif-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/cb2206/ha-addon-myq-onvif-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

View and record the cameras built into LiftMaster and Chamberlain **myQ garage
door openers** in **UniFi Protect**, without a myQ video subscription.

The add-on takes camera streams that Home Assistant already has and presents
each one to Protect as a separate ONVIF camera. It should also work for other
Home Assistant cameras that stream H.264 video, but only myQ cameras have been
tried.

> [!WARNING]
> This is experimental. It depends on an unofficial myQ integration and on
> myQ's cloud, so there is no video during an internet outage, and myQ could
> stop it from working at any time. Do not use it as your only security camera.

## How it works

```mermaid
flowchart LR
  camera[myQ camera] -->|video| ha[Home Assistant<br>MyQ integration]
  cloud[myQ cloud] <-.->|login, stream setup| ha
  ha -->|video| bridge[myQ ONVIF Bridge]
  bridge -->|ONVIF + RTSP| protect[UniFi Protect]
```

- **Separate cameras.** Each camera gets its own IP and MAC address, because
  Protect tells cameras apart by MAC address. This also avoids port conflicts
  with other add-ons.
- **No video re-encoding.** Video is passed through as it is, so the load is low.
- **Recovers by itself** after camera dropouts and Home Assistant restarts.
- **No myQ login needed.** The MyQ integration keeps handling your account.

## Requirements

- Home Assistant OS or Supervised on a 64-bit Intel/AMD or ARM machine,
  connected to the network by cable.
- The [MyQ integration](https://github.com/bvdcode/home-assistant-myq), with
  live view of your camera working in Home Assistant.
- A myQ camera that supports live video: its camera entity in Home Assistant has
  a `camera_serial_prefix` attribute of `TC`. The serial number printed on the
  opener is a different one.
- One free IP address per camera, outside your router's DHCP range.
- UniFi Protect with third-party cameras allowed.

## Quick start

1. Add this repository to Home Assistant, then install **myQ ONVIF Bridge**:

   [![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fcb2206%2Fha-addon-myq-onvif-bridge)

2. On the **Configuration** tab, make up a password for Protect and add your
   cameras:

   ```yaml
   username: protect
   password: choose-your-own
   cameras:
     - name: Garage Left
       entity_id: camera.garage_left
       ip_address: 192.168.1.21
     - name: Garage Right
       entity_id: camera.garage_right
       ip_address: 192.168.1.22
   ```

3. Start the add-on.
4. In UniFi Protect, use **Advanced Adoption** with each camera's IP address and
   the username and password from step 2.

The [full documentation](myq_onvif_bridge/DOCS.md) explains every option and
has a troubleshooting section.

## Permissions

The add-on needs the host network and the `NET_ADMIN` and `SYS_ADMIN`
capabilities to give each camera its own network address. That is more than most
add-ons ask for. It uses them only while it sets up the network, then gives up
root and all capabilities before it accepts any connection.
[More about permissions](myq_onvif_bridge/DOCS.md#permissions).

## Limits

- Sound is optional, and off at first. It needs the MyQ integration's
  experimental **Camera with audio** entity.
  [How to turn it on](myq_onvif_bridge/DOCS.md#sound).
- Protect shows the video several seconds late.
- Opening a camera in the myQ app can interrupt the recording.
- The stream runs all the time, so do not use it with battery-powered cameras.

## Tested with

UniFi Protect 7.4, Home Assistant 2026.12 and MyQ integration 0.2.34, with two
opener-mounted `TC` cameras. Reports about other setups are welcome as
[issues](https://github.com/cb2206/ha-addon-myq-onvif-bridge/issues). Please
remove passwords, serial numbers and addresses from logs before you post them.

## Development

```bash
pip install aiohttp pytest ruff
ruff check . && ruff format --check . && pytest
```

| Path | Contents |
|---|---|
| `myq_onvif_bridge/bridge/network.py` | Per-camera network interfaces, dropping privileges |
| `myq_onvif_bridge/bridge/homeassistant.py` | Streams and snapshots from Home Assistant |
| `myq_onvif_bridge/bridge/media.py` | ffmpeg and the MediaMTX RTSP server |
| `myq_onvif_bridge/bridge/onvif.py` | The ONVIF server |
| `tests/integration.sh` | Runs the built image on a virtual network. Needs root, Docker and macvlan. |
| `tests/video_check.py` | Sends live test video through the built image |

GitHub Actions runs all of these on every push, and tests the image on both
Intel/AMD and ARM.

## Credits

Built on the [MyQ integration](https://github.com/bvdcode/home-assistant-myq),
[MediaMTX](https://github.com/bluenviron/mediamtx) and
[FFmpeg](https://ffmpeg.org).

## License

[MIT](LICENSE). Not affiliated with or endorsed by Chamberlain Group, Ubiquiti
or the Home Assistant project.
