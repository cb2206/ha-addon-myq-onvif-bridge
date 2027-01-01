import pytest

from bridge.config import Camera, ConfigError, device_uuid, parse, remember_mac

GOOD = {
    "username": "protect",
    "password": "correct-horse",
    "cameras": [
        {"name": "Left", "entity_id": "camera.left", "ip_address": "192.0.2.21"},
        {"name": "Right", "entity_id": "camera.right", "ip_address": "192.0.2.22"},
    ],
}


def test_defaults():
    config = parse(GOOD)
    left = config.cameras[0]
    assert (left.width, left.height, left.fps, left.path) == (1280, 720, 20, "left")
    assert config.interface is None


def test_sound_keeps_the_address_and_stream_path():
    silent = parse(GOOD).cameras[0]
    raw = GOOD["cameras"][0] | {"audio_entity_id": "camera.left_with_audio"}
    sound = parse(GOOD | {"cameras": [raw]}).cameras[0]
    assert sound.audio_entity_id == "camera.left_with_audio"
    assert sound.path == silent.path
    assert sound.resolve_mac("02:00:00:00:00:09") == silent.resolve_mac("02:00:00:00:00:09")


@pytest.mark.parametrize(
    "change",
    [
        {"password": "short"},
        {"password": "has a space in it"},
        {"username": "a:b"},
        {"cameras": []},
        {"cameras": [GOOD["cameras"][0], GOOD["cameras"][0]]},
        {"cameras": [{"name": "L", "entity_id": "light.x", "ip_address": "192.0.2.1"}]},
        {"cameras": [{"name": "L", "entity_id": "camera.x", "ip_address": "nope"}]},
        {
            "cameras": [
                GOOD["cameras"][0] | {"mac_address": "01:00:00:00:00:01"},
            ]
        },
        {"cameras": [GOOD["cameras"][0] | {"audio_entity_id": "sensor.sound"}]},
    ],
)
def test_bad_options_are_refused(change):
    with pytest.raises(ConfigError):
        parse(GOOD | change)


def test_generated_mac_is_stable_unique_and_local():
    left = Camera("Left", "camera.left", "192.0.2.21")
    right = Camera("Right", "camera.right", "192.0.2.22")
    host = "00:00:5E:00:53:01"
    assert left.resolve_mac(host) == left.resolve_mac(host.lower())
    assert left.resolve_mac(host) != right.resolve_mac(host)
    assert int(left.resolve_mac(host)[:2], 16) & 3 == 2
    assert device_uuid("02:00:00:00:00:01") == device_uuid("02:00:00:00:00:01")


def test_generated_mac_survives_a_new_host_mac(tmp_path):
    path = str(tmp_path / "macs.json")
    left = Camera("Left", "camera.left", "192.0.2.21")
    first = remember_mac(left, "00:00:5e:00:53:01", path)
    assert remember_mac(left, "00:00:5e:00:53:02", path) == first
    fixed = Camera("Left", "camera.left", "192.0.2.21", mac="02:00:00:00:00:01")
    assert remember_mac(fixed, "00:00:5e:00:53:01", path) == "02:00:00:00:00:01"
