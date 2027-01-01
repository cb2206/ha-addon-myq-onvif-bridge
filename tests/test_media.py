import asyncio
from dataclasses import replace

from bridge.config import Camera, parse
from bridge.homeassistant import HomeAssistantError
from bridge.media import CameraFeed, RtspServer

CAMERA = Camera("Left", "camera.left", "192.0.2.21")


class FakeHomeAssistant:
    token = "secret-token"

    def __init__(self):
        self.snapshots = 0

    async def stream_url(self, entity_id):
        raise HomeAssistantError("offline")

    async def snapshot(self, entity_id):
        self.snapshots += 1
        return b"jpeg"


def test_retries_slow_down():
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 7:
            raise asyncio.CancelledError

    async def run():
        feed = CameraFeed(CAMERA, FakeHomeAssistant(), "rtsp://x", sleep=sleep)
        try:
            await feed.run()
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert delays == [5, 10, 20, 40, 80, 120, 120]


def test_video_goes_on_without_sound():
    asked = []

    class NoSound(FakeHomeAssistant):
        async def stream_url(self, entity_id):
            asked.append(entity_id.removeprefix("camera."))
            raise HomeAssistantError("offline")

    async def sleep(seconds):
        if len(asked) == 6:
            raise asyncio.CancelledError

    async def run():
        camera = replace(CAMERA, audio_entity_id="camera.sound")
        try:
            await CameraFeed(camera, NoSound(), "rtsp://x", sleep=sleep).run()
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert asked == ["sound", "sound", "sound", "left", "sound", "left"]


def test_snapshots_are_shared():
    async def run():
        ha = FakeHomeAssistant()
        feed = CameraFeed(CAMERA, ha, "rtsp://x")
        images = await asyncio.gather(*(feed.snapshot() for _ in range(5)))
        assert images == [b"jpeg"] * 5
        assert ha.snapshots == 1

    asyncio.run(run())


def test_secrets_are_hidden_in_logs():
    feed = CameraFeed(CAMERA, FakeHomeAssistant(), "rtsp://x")
    text = feed._redact(
        "secret-token http://supervisor/core/api/hls/0a1b2c/playlist.m3u8 rtsp://u:p@127.0.0.1/x"
    )
    assert "secret-token" not in text
    assert "0a1b2c" not in text
    assert "u:p" not in text


def test_rtsp_server_only_listens_on_loopback():
    settings = RtspServer(
        parse(
            {
                "username": "protect",
                "password": "correct-horse",
                "cameras": [
                    {"name": "Left", "entity_id": "camera.left", "ip_address": "192.0.2.21"}
                ],
            }
        )
    ).settings()
    assert settings["rtspAddress"].startswith("127.0.0.1:")
    enabled = {k for k, v in settings.items() if v is True}
    assert enabled == {"rtsp"}
