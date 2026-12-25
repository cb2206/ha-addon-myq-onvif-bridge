"""Ask Home Assistant for camera streams and snapshots through the Supervisor."""

import asyncio
import os

import aiohttp

DEFAULT_URL = "http://supervisor/core"


class HomeAssistantError(Exception):
    """Home Assistant could not provide what was asked for."""


class HomeAssistant:
    """The few Home Assistant calls the bridge needs."""

    def __init__(self, session: aiohttp.ClientSession, token: str, url: str = DEFAULT_URL) -> None:
        self._session = session
        self.token = token
        self.url = url.rstrip("/")

    @classmethod
    def from_environment(cls, session: aiohttp.ClientSession) -> "HomeAssistant":
        """Use the token the Supervisor gives to the add-on."""
        return cls(session, os.environ["SUPERVISOR_TOKEN"], os.environ.get("HA_URL") or DEFAULT_URL)

    async def stream_url(self, entity_id: str) -> str:
        """Start the camera's stream and return the URL of its HLS playlist."""
        # Home Assistant itself waits up to a minute for a camera to start.
        ws_url = f"{self.url.replace('http', 'ws', 1)}/websocket"
        try:
            async with asyncio.timeout(90), self._session.ws_connect(ws_url) as ws:
                hello = await ws.receive_json()
                if hello.get("type") == "auth_required":
                    await ws.send_json({"type": "auth", "access_token": self.token})
                    hello = await ws.receive_json()
                if hello.get("type") != "auth_ok":
                    raise HomeAssistantError("Home Assistant refused the add-on's login")
                await ws.send_json(
                    {"id": 1, "type": "camera/stream", "entity_id": entity_id, "format": "hls"}
                )
                while (reply := await ws.receive_json()).get("id") != 1:
                    pass
        except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as err:
            raise HomeAssistantError(f"Home Assistant is not reachable ({err!r})") from err
        if not reply.get("success"):
            raise HomeAssistantError(
                (reply.get("error") or {}).get("message") or "the stream could not be started"
            )
        return self.url + reply["result"]["url"]

    async def snapshot(self, entity_id: str) -> bytes:
        """Return the camera's current still image as JPEG."""
        try:
            async with self._session.get(
                f"{self.url}/api/camera_proxy/{entity_id}",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if response.status != 200:
                    raise HomeAssistantError(f"snapshot failed with HTTP {response.status}")
                return await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"snapshot failed ({err!r})") from err
