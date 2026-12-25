"""Give every camera its own interface, IP address and MAC address.

UniFi Protect identifies a camera by the MAC address it sees on the network, so
cameras that share Home Assistant's address cannot be told apart. Each camera
therefore gets a macvlan interface in a network namespace of its own. Keeping it
out of the host's namespace leaves the host's routing and ARP behaviour alone,
and the kernel removes the interface as soon as the add-on stops.

Only the listening sockets live in these namespaces. A socket stays in the
namespace it was created in, so the rest of the add-on can run normally and all
privileges can be dropped once the sockets are open.
"""

import contextlib
import ctypes
import fcntl
import ipaddress
import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .config import Camera, ConfigError, remember_mac

ONVIF_PORT = 80
RTSP_PORT = 554
_IFNAME = "eth0"
_SIOCGIFFLAGS = 0x8913
_IFF_UP_RUNNING = 0x1 | 0x40
_PR_CAPBSET_DROP = 24
_PR_SET_NO_NEW_PRIVS = 38

log = logging.getLogger("bridge.network")


@dataclass(frozen=True)
class Uplink:
    """The host interface that a camera is attached to."""

    device: str
    mac: str
    prefix: int
    gateway: str | None


@dataclass
class Endpoint:
    """A camera's presence on the network."""

    mac: str
    prefix: int
    onvif: socket.socket
    rtsp: socket.socket

    def is_up(self) -> bool:
        """Return whether the camera's interface still exists and has a link."""
        request = struct.pack("16sH14x", _IFNAME.encode(), 0)
        try:
            reply = fcntl.ioctl(self.onvif.fileno(), _SIOCGIFFLAGS, request)
        except OSError:
            return False
        return struct.unpack("16xH14x", reply)[0] & _IFF_UP_RUNNING == _IFF_UP_RUNNING


def _ip_json(*args: str) -> list[dict]:
    out = subprocess.run(["ip", "-j", *args], check=True, capture_output=True, text=True)
    return json.loads(out.stdout or "[]")


def select_uplink(
    camera_ip: str, addresses: list[dict], routes: list[dict], wanted: str | None = None
) -> Uplink:
    """Pick the host interface whose subnet contains the camera's address."""
    ip = ipaddress.IPv4Address(camera_ip)
    default = {r.get("dev"): r.get("gateway") for r in reversed(routes)}
    matches = []
    for link in addresses:
        name = link["ifname"]
        if (wanted and name != wanted) or "LOOPBACK" in link.get("flags", []):
            continue
        for info in link.get("addr_info", []):
            if info.get("family") != "inet":
                continue
            net = ipaddress.IPv4Interface(f"{info['local']}/{info['prefixlen']}").network
            if ip not in net:
                continue
            if info["local"] == camera_ip:
                raise ConfigError(f"{camera_ip} is Home Assistant's own address.")
            if net.prefixlen < 31 and ip in (net.network_address, net.broadcast_address):
                raise ConfigError(f"{camera_ip} is not a usable address in {net}.")
            gateway = default.get(name)
            if gateway and ipaddress.IPv4Address(gateway) not in net:
                gateway = None
            if gateway == camera_ip:
                raise ConfigError(f"{camera_ip} is the network's gateway.")
            matches.append(Uplink(name, link["address"], net.prefixlen, gateway))
    if not matches:
        where = f"interface {wanted}" if wanted else "any network Home Assistant is connected to"
        raise ConfigError(f"{camera_ip} does not belong to {where}.")
    # Prefer the interface with the default route.
    return max(matches, key=lambda u: u.device in default)


def _in_thread[T](func: Callable[[], T]) -> T:
    """Run func in a thread, so that a namespace change does not affect the process."""
    result: list[T] = []
    error: list[BaseException] = []

    def run() -> None:
        try:
            result.append(func())
        except BaseException as err:  # noqa: BLE001 - re-raised below
            error.append(err)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result[0]


def _new_namespace() -> int:
    def create() -> int:
        os.unshare(os.CLONE_NEWNET)
        return os.open("/proc/thread-self/ns/net", os.O_RDONLY | os.O_CLOEXEC)

    return _in_thread(create)


def _run(*args: str, pass_fds: tuple[int, ...] = ()) -> None:
    proc = subprocess.run(args, capture_output=True, text=True, pass_fds=pass_fds, check=False)
    if proc.returncode:
        raise OSError(f"'{' '.join(args)}' failed: {proc.stderr.strip() or proc.returncode}")


def _address_in_use(ip: str) -> bool:
    """Ask the network whether another device already answers for this address."""
    probe = subprocess.run(
        ["arping", "-D", "-q", "-c", "3", "-w", "4", "-I", _IFNAME, ip],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode > 1 or (probe.returncode and probe.stderr.strip()):
        log.warning("Could not check whether %s is free: %s", ip, probe.stderr.strip())
        return False
    return probe.returncode == 1


def _listen(ip: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((ip, port))
    sock.listen(64)
    sock.setblocking(False)
    return sock


def _wait_for_link(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            reply = fcntl.ioctl(sock, _SIOCGIFFLAGS, struct.pack("16sH14x", _IFNAME.encode(), 0))
        flags = struct.unpack("16xH14x", reply)[0]
        if flags & _IFF_UP_RUNNING == _IFF_UP_RUNNING:
            return
        time.sleep(0.1)
    raise OSError("the network link did not come up")


def attach(camera: Camera, interface: str | None) -> Endpoint:
    """Create the camera's interface and open its listening sockets."""
    uplink = select_uplink(
        camera.ip, _ip_json("addr", "show"), _ip_json("route", "show", "default"), interface
    )
    mac = remember_mac(camera, uplink.mac)
    namespace = _new_namespace()
    try:
        # Created directly in the new namespace, so it never shows up on the host.
        _run(
            *("ip", "link", "add", "link", uplink.device, "name", _IFNAME),
            *("netns", f"/proc/self/fd/{namespace}", "address", mac),
            *("type", "macvlan", "mode", "bridge"),
            pass_fds=(namespace,),
        )

        def configure() -> Endpoint:
            os.setns(namespace, os.CLONE_NEWNET)
            # No IPv6 address: the camera is IPv4 only. Fails if the host has no IPv6 at all.
            with contextlib.suppress(OSError):
                _run("ip", "link", "set", _IFNAME, "addrgenmode", "none")
            _run("ip", "link", "set", _IFNAME, "up")
            _wait_for_link()
            if _address_in_use(camera.ip):
                raise ConfigError(
                    f"{camera.name}: {camera.ip} is already used by another device. "
                    "Choose a free address outside your router's DHCP range."
                )
            _run("ip", "addr", "add", f"{camera.ip}/{uplink.prefix}", "dev", _IFNAME)
            if uplink.gateway:
                _run("ip", "route", "add", "default", "via", uplink.gateway)
            # Tell switches and neighbours about the address right away.
            subprocess.run(
                ["arping", "-U", "-q", "-c", "2", "-w", "2", "-I", _IFNAME, camera.ip],
                capture_output=True,
                check=False,
            )
            return Endpoint(
                mac, uplink.prefix, _listen(camera.ip, ONVIF_PORT), _listen(camera.ip, RTSP_PORT)
            )

        return _in_thread(configure)
    finally:
        # The open sockets keep the namespace alive.
        os.close(namespace)


def drop_privileges(uid: int = 1000, gid: int = 65534) -> None:
    """Give up root and every capability for the rest of the process's life."""
    libc = ctypes.CDLL(None, use_errno=True)
    with open("/proc/sys/kernel/cap_last_cap", encoding="ascii") as f:
        last = int(f.read())
    for cap in range(last + 1):
        if libc.prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "could not drop capabilities")
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "could not set no_new_privs")
    with open("/proc/self/status", encoding="ascii") as f:
        caps = [line.split()[1] for line in f if line.startswith(("CapEff", "CapPrm", "CapBnd"))]
    if any(int(value, 16) for value in caps):
        raise OSError("capabilities are still present after dropping them")
