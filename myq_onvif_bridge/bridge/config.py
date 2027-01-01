"""Read and validate the add-on options."""

import hashlib
import ipaddress
import json
import re
import uuid
from dataclasses import dataclass

OPTIONS_FILE = "/data/options.json"
MAC_FILE = "/data/mac_addresses.json"

# The sound that Protect is told about and ffmpeg produces.
AUDIO_HZ = 16000
AUDIO_KBPS = 32

# Characters MediaMTX accepts in a password.
_PASSWORD = re.compile(r"[A-Za-z0-9!$()*+.;<=>\[\]^_\-{}@#&]+")
_USERNAME = re.compile(r"[A-Za-z0-9._-]{1,32}")
_ENTITY = re.compile(r"camera\.[a-z0-9_]+")
_MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")


class ConfigError(Exception):
    """The options cannot be used; the message is shown to the user."""


@dataclass(frozen=True)
class Camera:
    """One camera as it is presented on the network."""

    name: str
    entity_id: str
    ip: str
    mac: str | None = None
    width: int = 1280
    height: int = 720
    fps: int = 20
    # The entity whose stream has sound. The MAC address and the stream's path
    # still come from entity_id, so that Protect keeps the camera it knows.
    audio_entity_id: str | None = None

    @property
    def path(self) -> str:
        """Name of the stream in the RTSP URL."""
        return self.entity_id.partition(".")[2]

    def resolve_mac(self, host_mac: str) -> str:
        """Return the configured MAC, or one that stays the same across reinstalls."""
        if self.mac:
            return self.mac
        digest = hashlib.sha256(f"{host_mac.lower()}|{self.entity_id}".encode()).digest()
        # Unicast, locally administered.
        return ":".join(f"{b:02x}" for b in (digest[0] & 0xFC | 0x02, *digest[1:6]))


@dataclass(frozen=True)
class Config:
    """All add-on options."""

    username: str
    password: str
    cameras: tuple[Camera, ...]
    interface: str | None = None
    log_level: str = "warning"


def remember_mac(camera: Camera, host_mac: str, path: str = MAC_FILE) -> str:
    """Return the camera's MAC, keeping a generated one even if the host's MAC changes.

    UniFi Protect would treat a camera with a different MAC as a new camera.
    """
    if camera.mac:
        return camera.mac
    try:
        with open(path, encoding="utf-8") as f:
            known = json.load(f)
    except (OSError, ValueError):
        known = {}
    if not isinstance(known, dict):
        known = {}
    if not _MAC.fullmatch(str(known.get(camera.entity_id))):
        known[camera.entity_id] = camera.resolve_mac(host_mac)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(known, f)
    return known[camera.entity_id]


def device_uuid(mac: str) -> str:
    """Return the stable ONVIF device id that belongs to a MAC address."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, mac))


def _camera(raw: dict) -> Camera:
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ConfigError("Every camera needs a name.")
    entity_id = str(raw.get("entity_id") or "").strip()
    if not _ENTITY.fullmatch(entity_id):
        raise ConfigError(f"{name}: entity_id must look like camera.garage_left.")
    audio_entity_id = str(raw.get("audio_entity_id") or "").strip() or None
    if audio_entity_id and not _ENTITY.fullmatch(audio_entity_id):
        raise ConfigError(f"{name}: audio_entity_id must look like camera.garage_left_with_audio.")
    try:
        ip = str(ipaddress.IPv4Address(str(raw.get("ip_address") or "").strip()))
    except ValueError:
        raise ConfigError(f"{name}: ip_address must be an IPv4 address.") from None
    mac = str(raw.get("mac_address") or "").strip().lower().replace("-", ":") or None
    if mac and (not _MAC.fullmatch(mac) or int(mac[:2], 16) & 1):
        raise ConfigError(f"{name}: mac_address is not a valid unicast MAC address.")
    sizes = {k: int(raw[k]) for k in ("width", "height", "fps") if raw.get(k)}
    return Camera(
        name=name,
        entity_id=entity_id,
        ip=ip,
        mac=mac,
        audio_entity_id=audio_entity_id,
        **sizes,
    )


def parse(raw: dict) -> Config:
    """Turn the raw options into a Config, or raise ConfigError."""
    username = str(raw.get("username") or "")
    password = str(raw.get("password") or "")
    if not _USERNAME.fullmatch(username):
        raise ConfigError("username may only contain letters, digits, '.', '_' and '-'.")
    if len(password) < 8 or not _PASSWORD.fullmatch(password):
        raise ConfigError(
            "password needs at least 8 characters: letters, digits and !$()*+.;<=>[]^_-{}@#&"
        )
    cameras = tuple(_camera(c) for c in raw.get("cameras") or [])
    if not cameras:
        raise ConfigError("No cameras are configured yet.")
    for what, values in (
        ("name", [c.name for c in cameras]),
        ("ip_address", [c.ip for c in cameras]),
        ("entity_id", [c.entity_id for c in cameras]),
        ("audio_entity_id", [c.audio_entity_id for c in cameras if c.audio_entity_id]),
        ("mac_address", [c.mac for c in cameras if c.mac]),
    ):
        if len(set(values)) != len(values):
            raise ConfigError(f"Two cameras use the same {what}.")
    return Config(
        username=username,
        password=password,
        cameras=cameras,
        interface=str(raw.get("interface") or "").strip() or None,
        log_level=str(raw.get("log_level") or "warning"),
    )


def load(path: str = OPTIONS_FILE) -> Config:
    """Read the options file written by the Supervisor."""
    with open(path, encoding="utf-8") as f:
        return parse(json.load(f))
