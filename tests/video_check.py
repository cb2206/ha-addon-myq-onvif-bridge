"""Run inside the built image: does its ffmpeg carry live HLS video to the RTSP server?

Uses the add-on's own feed and server, with a test pattern in place of Home Assistant.
"""

import asyncio
import functools
import http.server
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, "/app")

from bridge.config import parse  # noqa: E402
from bridge.media import CameraFeed, RtspServer  # noqa: E402

CONFIG = parse(
    {
        "username": "protect",
        "password": "test-only-login",
        "cameras": [
            {"name": "Silent", "entity_id": "camera.silent", "ip_address": "192.0.2.21"},
            {
                "name": "Sound",
                "entity_id": "camera.sound",
                "audio_entity_id": "camera.sound_with_audio",
                "ip_address": "192.0.2.22",
            },
            # Set up for sound, but its stream has none: the video must still arrive.
            {
                "name": "Mute",
                "entity_id": "camera.mute",
                "audio_entity_id": "camera.mute_with_audio",
                "ip_address": "192.0.2.23",
            },
        ],
    }
)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


EXPECTED = {
    "silent": ["h264,1280,720"],
    "sound": ["aac,16000,1", "h264,1280,720"],
    "mute": ["h264,1280,720"],
}


class FakeHomeAssistant:
    token = "unused"

    def __init__(self, url):
        self.url = url
        self.starts = []

    async def stream_url(self, entity_id):
        self.starts.append(entity_id)
        # Only this entity's stream has sound, as with the MyQ integration.
        name = "sound" if entity_id == "camera.sound_with_audio" else "silent"
        return f"{self.url}/{name}/live.m3u8"


async def start_source(folder: str, name: str, audio: list[str]) -> asyncio.subprocess.Process:
    os.mkdir(f"{folder}/{name}")
    return await asyncio.create_subprocess_exec(
        *("ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi"),
        *("-i", "testsrc2=size=1280x720:rate=20", *audio),
        *("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "40"),
        *("-f", "hls", "-hls_time", "2", "-hls_segment_type", "fmp4"),
        *("-hls_flags", "delete_segments", f"{folder}/{name}/live.m3u8"),
    )


async def probe(url: str) -> list[str]:
    process = await asyncio.create_subprocess_exec(
        *("ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-of", "csv=p=0"),
        *("-show_entries", "stream=codec_name,width,height,sample_rate,channels", url),
        stdout=asyncio.subprocess.PIPE,
    )
    out, _ = await asyncio.wait_for(process.communicate(), 30)
    return sorted(out.decode().split())


async def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    folder = tempfile.mkdtemp()
    tone = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000", "-c:a", "aac"]
    sources = [
        await start_source(folder, "silent", []),
        await start_source(folder, "sound", tone),
    ]
    web = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=folder)
    )
    threading.Thread(target=web.serve_forever, daemon=True).start()
    while len(list(Path(folder).glob("*/live.m3u8"))) < 2:  # noqa: ASYNC110, ASYNC240
        await asyncio.sleep(0.5)

    server = RtspServer(CONFIG)
    ha = FakeHomeAssistant(f"http://127.0.0.1:{web.server_port}")
    feeds = [CameraFeed(camera, ha, server.publish_url(camera)) for camera in CONFIG.cameras]
    tasks = [asyncio.create_task(server.run())]
    while True:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", server.port)
        except ConnectionRefusedError:
            await asyncio.sleep(0.2)
        else:
            writer.close()
            break
    tasks += [asyncio.create_task(feed.run()) for feed in feeds]
    # Longer than the stall limits, so a watchdog that misreads ffmpeg shows up as a restart.
    await asyncio.sleep(100)
    base = f"rtsp://protect:test-only-login@127.0.0.1:{server.port}"
    found = dict(
        zip(EXPECTED, await asyncio.gather(*(probe(f"{base}/{p}") for p in EXPECTED)), strict=True)
    )
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for source in sources:
        source.kill()
    print("streams:", found, "| starts:", ha.starts)
    assert found == EXPECTED
    # Every stream was asked for once, and the one with sound where there is one.
    audio = [camera.audio_entity_id or camera.entity_id for camera in CONFIG.cameras]
    assert sorted(ha.starts) == sorted(audio)
    assert all(feed._last_frame for feed in feeds), "the add-on never noticed the video"
    print("Video check passed")


asyncio.run(main())
