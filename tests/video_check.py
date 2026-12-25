"""Run inside the built image: does its ffmpeg carry live HLS video to the RTSP server?

Uses the add-on's own feed and server, with a test pattern in place of Home Assistant.
"""

import asyncio
import functools
import http.server
import logging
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
        "cameras": [{"name": "Left", "entity_id": "camera.left", "ip_address": "192.0.2.21"}],
    }
)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class FakeHomeAssistant:
    token = "unused"
    starts = 0

    def __init__(self, url):
        self.url = url

    async def stream_url(self, entity_id):
        self.starts += 1
        return self.url


async def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    folder = tempfile.mkdtemp()
    source = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi"),
        *("-i", "testsrc2=size=1280x720:rate=20", "-c:v", "libx264", "-preset", "ultrafast"),
        *("-pix_fmt", "yuv420p", "-g", "40", "-f", "hls", "-hls_time", "2"),
        *("-hls_segment_type", "fmp4", "-hls_flags", "delete_segments", f"{folder}/live.m3u8"),
    )
    web = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=folder)
    )
    threading.Thread(target=web.serve_forever, daemon=True).start()
    while not Path(folder, "live.m3u8").exists():  # noqa: ASYNC110, ASYNC240
        await asyncio.sleep(0.5)

    camera = CONFIG.cameras[0]
    server = RtspServer(CONFIG)
    ha = FakeHomeAssistant(f"http://127.0.0.1:{web.server_port}/live.m3u8")
    feed = CameraFeed(camera, ha, server.publish_url(camera))
    tasks = [asyncio.create_task(server.run())]
    await asyncio.sleep(1)
    tasks.append(asyncio.create_task(feed.run()))
    # Longer than the stall limits, so a watchdog that misreads ffmpeg shows up as a restart.
    await asyncio.sleep(100)
    probe = await asyncio.create_subprocess_exec(
        *("ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-of", "csv=p=0"),
        *("-show_entries", "stream=codec_name,width,height"),
        f"rtsp://protect:test-only-login@127.0.0.1:{server.port}/left",
        stdout=asyncio.subprocess.PIPE,
    )
    out, _ = await asyncio.wait_for(probe.communicate(), 30)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    source.kill()
    print("stream:", out.decode().strip(), "| starts:", ha.starts)
    assert out.decode().strip() == "h264,1280,720"
    assert ha.starts == 1, "the stream was restarted although video was flowing"
    assert feed._last_frame, "the add-on never noticed the video"
    print("Video check passed")


asyncio.run(main())
