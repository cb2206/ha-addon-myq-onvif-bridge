# myQ ONVIF Bridge – Home Assistant add-on

Brings Home Assistant cameras, such as the ones built into LiftMaster and
Chamberlain myQ garage door openers, into **UniFi Protect** as third-party
ONVIF cameras.

> **Experimental.** It relies on an unofficial myQ integration, and myQ could
> stop that from working at any time. Do not use it as your only security
> camera.

```
myQ camera ──► Home Assistant (MyQ integration) ──► this add-on ──► UniFi Protect
```

- Every camera gets its own IP and MAC address, so Protect sees separate
  cameras and nothing collides with other add-ons on port 554.
- Video is passed through without re-encoding.
- It never sees your myQ login. The MyQ integration keeps handling that.

## Installation

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fcb2206%2Fha-addon-myq-onvif-bridge)

Read the [documentation](myq_onvif_bridge/DOCS.md) first. It covers setup, the
permissions the add-on needs and its limits.

## Development

```bash
pip install aiohttp pytest ruff
ruff check . && ruff format --check . && pytest
```

`tests/integration.sh` runs the built image against a virtual network. It needs
root, Docker and the macvlan kernel module.

## License

MIT. Not affiliated with or endorsed by Chamberlain Group, Ubiquiti or the
Home Assistant project.
