import pytest

from bridge.config import ConfigError
from bridge.network import select_uplink


def link(name, address, prefix, mac="00:00:5e:00:53:01", flags=()):
    return {
        "ifname": name,
        "address": mac,
        "flags": list(flags),
        "addr_info": [{"family": "inet", "local": address, "prefixlen": prefix}],
    }


LINKS = [
    link("lo", "127.0.0.1", 8, flags=["LOOPBACK"]),
    link("eth0", "192.0.2.10", 24),
    link("eth0.30", "198.51.100.10", 24),
]
ROUTES = [{"dst": "default", "gateway": "192.0.2.1", "dev": "eth0"}]


def test_uses_the_interface_on_the_cameras_network():
    uplink = select_uplink("192.0.2.21", LINKS, ROUTES)
    assert (uplink.device, uplink.prefix, uplink.gateway) == ("eth0", 24, "192.0.2.1")
    assert select_uplink("198.51.100.21", LINKS, ROUTES).device == "eth0.30"
    assert select_uplink("198.51.100.21", LINKS, ROUTES).gateway is None


def test_prefers_the_default_route():
    links = [link("wlan0", "192.0.2.11", 24), *LINKS]
    assert select_uplink("192.0.2.21", links, ROUTES).device == "eth0"
    assert select_uplink("192.0.2.21", links, ROUTES, "wlan0").device == "wlan0"


@pytest.mark.parametrize(
    "ip", ["203.0.113.5", "192.0.2.10", "192.0.2.1", "192.0.2.0", "192.0.2.255", "127.0.0.5"]
)
def test_refuses_unusable_addresses(ip):
    with pytest.raises(ConfigError):
        select_uplink(ip, LINKS, ROUTES)
