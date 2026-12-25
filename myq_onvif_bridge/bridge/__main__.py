"""Start the bridge."""

import asyncio
import logging
import signal
import sys

import aiohttp
from aiohttp import web

from . import __version__, config, network
from .homeassistant import HomeAssistant
from .media import CameraFeed, RtspServer
from .onvif import Authenticator, Identity, OnvifCamera

status = logging.getLogger("status")


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("bridge").setLevel(level.upper())
    status.setLevel(logging.INFO)


async def _watch_links(endpoints: dict[str, network.Endpoint]) -> str:
    """Return once a camera's network interface has been gone for a while."""
    misses = dict.fromkeys(endpoints, 0)
    while True:
        await asyncio.sleep(20)
        for name, endpoint in endpoints.items():
            misses[name] = 0 if endpoint.is_up() else misses[name] + 1
            if misses[name] >= 3:
                return f"{name}: the network interface is gone"


async def _serve(settings: config.Config, endpoints: dict[str, network.Endpoint]) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    auth = Authenticator(settings.username, settings.password)
    rtsp = RtspServer(settings)
    runners: list[web.AppRunner] = []
    servers: list[asyncio.Server] = []
    async with aiohttp.ClientSession() as session:
        home_assistant = HomeAssistant.from_environment(session)
        feeds = []
        for camera in settings.cameras:
            endpoint = endpoints[camera.name]
            feed = CameraFeed(camera, home_assistant, rtsp.publish_url(camera))
            feeds.append(feed)
            onvif = OnvifCamera(
                Identity(camera, endpoint.mac, endpoint.prefix), auth, feed.snapshot
            )
            runner = web.AppRunner(onvif.application(), access_log=None)
            await runner.setup()
            await web.SockSite(runner, endpoint.onvif).start()
            runners.append(runner)
            servers.append(await asyncio.start_server(rtsp.relay, sock=endpoint.rtsp))
            status.info("%s: ready to adopt at %s", camera.name, camera.ip)

        server = asyncio.create_task(rtsp.run())
        links = asyncio.create_task(_watch_links(endpoints))
        stopping = asyncio.create_task(stop.wait())
        tasks = [server, links, stopping, *(asyncio.create_task(f.run()) for f in feeds)]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        code = 0
        if stopping not in done:
            code = 1
            for task in done:
                if task.exception():
                    status.error("Stopping after an error", exc_info=task.exception())
                else:
                    status.error("Stopping: %s", task.result() or "the RTSP server ended")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for item in servers:
            item.close()
        for runner in runners:
            await runner.cleanup()
    return code


def main() -> int:
    """Set up the network, give up all privileges, then run."""
    _setup_logging("warning")
    try:
        settings = config.load()
        _setup_logging(settings.log_level)
        status.info("myQ ONVIF Bridge %s", __version__)
        endpoints = {c.name: network.attach(c, settings.interface) for c in settings.cameras}
        for camera in settings.cameras:
            status.info("%s: %s with MAC %s", camera.name, camera.ip, endpoints[camera.name].mac)
        network.drop_privileges()
    except config.ConfigError as err:
        status.error("Configuration problem: %s", err)
        return 1
    except OSError as err:
        status.error("Could not set up the network: %s", err)
        return 1
    return asyncio.run(_serve(settings, endpoints))


if __name__ == "__main__":
    sys.exit(main())
