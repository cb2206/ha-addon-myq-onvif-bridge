"""Move video from Home Assistant to the RTSP server that UniFi Protect reads."""

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
from collections.abc import Awaitable, Callable

from .config import AUDIO_HZ, AUDIO_KBPS, Camera, Config
from .homeassistant import HomeAssistant, HomeAssistantError

_PUBLISHER = "bridge-publisher"
_STALL_SECONDS = 30
_START_SECONDS = 60
_HEALTHY_SECONDS = 60
_RETRY_MIN = 5
_RETRY_MAX = 120
_SOUND_TRIES = 3
_SILENT_SECONDS = 3600
_SUMMARY_SECONDS = 300
_SNAPSHOT_SECONDS = 30

log = logging.getLogger("bridge.media")


def _child_environment() -> dict[str, str]:
    """Keep the Supervisor token out of the environment of child processes."""
    return {k: v for k, v in os.environ.items() if k in ("PATH", "TZ", "LANG")} | {"HOME": "/tmp"}


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        process.kill()
        await process.wait()
    except ProcessLookupError:
        pass


class RtspServer:
    """MediaMTX, reachable only from inside the add-on's host."""

    def __init__(self, config: Config, binary: str = "mediamtx") -> None:
        self._config = config
        self._binary = binary
        self._password = secrets.token_hex(16)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port: int = sock.getsockname()[1]

    def settings(self) -> dict:
        """Return the MediaMTX configuration: RTSP over TCP on loopback, nothing else."""
        return {
            "logLevel": "debug" if self._config.log_level == "debug" else "warn",
            "api": False,
            "metrics": False,
            "pprof": False,
            "playback": False,
            "rtmp": False,
            "hls": False,
            "webrtc": False,
            "srt": False,
            "moq": False,
            "ui": False,
            "rtsp": True,
            "rtspAddress": f"127.0.0.1:{self.port}",
            "rtspTransports": ["tcp"],
            "rtspEncryption": "no",
            "rtspAuthMethods": ["digest", "basic"],
            "authMethod": "internal",
            "authInternalUsers": [
                {
                    "user": _PUBLISHER,
                    "pass": self._password,
                    "permissions": [{"action": "publish"}],
                },
                {
                    "user": self._config.username,
                    "pass": self._config.password,
                    "permissions": [{"action": "read"}],
                },
            ],
            "paths": {camera.path: {} for camera in self._config.cameras},
        }

    def publish_url(self, camera: Camera) -> str:
        """Return the URL that ffmpeg sends a camera's video to."""
        return f"rtsp://{_PUBLISHER}:{self._password}@127.0.0.1:{self.port}/{camera.path}"

    async def run(self) -> None:
        """Run the server; returning means it stopped unexpectedly."""
        with tempfile.NamedTemporaryFile("w", suffix=".yml", encoding="utf-8") as f:
            json.dump(self.settings(), f)  # JSON is valid YAML.
            f.flush()
            process = await asyncio.create_subprocess_exec(
                self._binary, f.name, env=_child_environment()
            )
            try:
                await process.wait()
            finally:
                await _stop(process)

    async def relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Connect one client on a camera's own address to the server."""
        try:
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.port)
        except OSError:
            writer.close()
            return
        pumps = [
            asyncio.create_task(_pump(reader, up_writer)),
            asyncio.create_task(_pump(up_reader, writer)),
        ]
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            up_writer.close()
            writer.close()


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass


class CameraFeed:
    """Keep one camera's video flowing into the RTSP server."""

    def __init__(
        self,
        camera: Camera,
        home_assistant: HomeAssistant,
        publish_url: str,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._camera = camera
        self._ha = home_assistant
        self._publish_url = publish_url
        self._sleep = sleep
        self._down_since: float | None = None
        self._last_summary = 0.0
        self._last_frame = 0.0
        self._image: bytes | None = None
        self._image_at = 0.0
        self._image_lock = asyncio.Lock()

    async def run(self) -> None:
        """Start the stream, and start it again whenever it ends."""
        delay, failures = _RETRY_MIN, 0
        while True:
            started = time.monotonic()
            # If the stream with sound keeps failing, try the one without in between.
            sound = self._camera.audio_entity_id is not None
            silent = sound and failures >= _SOUND_TRIES and (failures - _SOUND_TRIES) % 2 == 0
            if silent:
                log.warning("%s: trying the video without sound", self._camera.name)
            entity_id = self._camera.audio_entity_id if sound and not silent else None
            try:
                url = await self._ha.stream_url(entity_id or self._camera.entity_id)
                reason = await self._play(url, _SILENT_SECONDS if silent else None)
            except HomeAssistantError as err:
                reason = str(err)
            if time.monotonic() - started > _HEALTHY_SECONDS + _START_SECONDS:
                delay, failures = _RETRY_MIN, 0
            else:
                failures += 1
            self._report_down(reason)
            # Every start goes through the camera vendor's cloud, so do not hurry.
            await self._sleep(delay)
            delay = min(delay * 2, _RETRY_MAX)

    def _command(self, url: str) -> list[str]:
        audio = ["-an"]
        if self._camera.audio_entity_id:
            # The "?" keeps the video going if the stream has no sound after all.
            audio = [
                *("-map", "0:a:0?", "-c:a", "aac", "-af", "aresample=async=1"),
                # Do not hold back the video for long when the sound has a gap.
                *("-max_interleave_delta", "1000000"),
                *("-ar", str(AUDIO_HZ), "-ac", "1", "-b:a", f"{AUDIO_KBPS}k"),
            ]
        return [
            *("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning"),
            *("-progress", "pipe:1", "-stats_period", "2"),
            *("-headers", f"Authorization: Bearer {self._ha.token}\r\n"),
            # HLS arrives in bursts of a few seconds; -re evens them out.
            *("-rw_timeout", "20000000", "-re", "-i", url),
            *("-map", "0:v:0", "-c:v", "copy"),
            *audio,
            *("-f", "rtsp", "-rtsp_transport", "tcp", self._publish_url),
        ]

    async def _play(self, url: str, seconds: float | None = None) -> str:
        """Run ffmpeg until the video ends or the time is up, and return why it ended."""
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *self._command(url),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_environment(),
        )
        errors: list[str] = []
        stderr = asyncio.create_task(self._collect_errors(process, errors))
        try:
            frames, last_change, limit = 0, time.monotonic(), _START_SECONDS
            while True:
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), 5)
                except TimeoutError:
                    line = b"\n"
                if not line:
                    break
                key, _, value = line.decode(errors="replace").strip().partition("=")
                if key == "frame" and value.strip().isdecimal() and int(value) > frames:
                    frames, last_change, limit = int(value), time.monotonic(), _STALL_SECONDS
                    self._report_up()
                if seconds and time.monotonic() - started > seconds:
                    return "restarting to try the sound again"
                if time.monotonic() - last_change > limit:
                    return f"no new video for {limit} seconds"
            await process.wait()
            await stderr
            return errors[-1] if errors else f"ffmpeg stopped with code {process.returncode}"
        finally:
            await _stop(process)
            stderr.cancel()
            await asyncio.gather(stderr, return_exceptions=True)

    async def _collect_errors(self, process: asyncio.subprocess.Process, errors: list[str]) -> None:
        while line := await process.stderr.readline():
            text = self._redact(line.decode(errors="replace").strip())
            log.debug("%s: ffmpeg: %s", self._camera.name, text)
            errors[:] = [*errors[-4:], text]

    def _redact(self, text: str) -> str:
        """Hide the stream token and logins that ffmpeg may print."""
        text = text.replace(self._ha.token, "***")
        text = re.sub(r"(/api/hls/)[0-9a-f]+", r"\1***", text)
        return re.sub(r"(rtsp://)[^@\s]+@", r"\1***@", text)

    def _report_down(self, reason: str) -> None:
        now = time.monotonic()
        if self._down_since is None:
            self._down_since = self._last_summary = now
            log.warning("%s: no video (%s). Trying again.", self._camera.name, reason)
        elif now - self._last_summary >= _SUMMARY_SECONDS:
            self._last_summary = now
            minutes = int(now - self._down_since) // 60
            log.warning("%s: no video for %d minutes (%s)", self._camera.name, minutes, reason)
        else:
            log.info("%s: no video (%s)", self._camera.name, reason)

    def _report_up(self) -> None:
        if self._down_since is not None:
            seconds = int(time.monotonic() - self._down_since)
            log.warning("%s: video is back after %d seconds", self._camera.name, seconds)
            self._down_since = None
        elif not self._last_frame:
            logging.getLogger("status").info("%s: video is running", self._camera.name)
        self._last_frame = time.monotonic()

    async def snapshot(self) -> bytes | None:
        """Return a still image, asking Home Assistant at most every 30 seconds."""
        async with self._image_lock:
            if self._image_at and time.monotonic() - self._image_at < _SNAPSHOT_SECONDS:
                return self._image
            try:
                self._image = await self._ha.snapshot(self._camera.entity_id)
            except HomeAssistantError as err:
                log.info("%s: %s", self._camera.name, err)
                self._image = None
            self._image_at = time.monotonic()
            return self._image
