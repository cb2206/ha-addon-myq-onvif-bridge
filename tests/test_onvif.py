import asyncio
import base64
import datetime
import hashlib
import re
from dataclasses import replace
from xml.etree import ElementTree

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bridge.config import Camera
from bridge.onvif import Authenticator, Identity, OnvifCamera

DEVICE = "http://www.onvif.org/ver10/device/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"
CAMERA = Camera("Left & <Garage>", "camera.garage_left", "192.0.2.21")
SOUND = replace(CAMERA, audio_entity_id="camera.garage_left_with_audio")


def envelope(action, namespace=DEVICE, login=None, age=0):
    header = ""
    if login:
        nonce = b"0123456789abcdef"
        when = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=age)
        created = when.strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = hashlib.sha1(nonce + created.encode() + login[1].encode()).digest()
        base = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
        header = (
            f'<w:Security xmlns:w="{base}wssecurity-secext-1.0.xsd"'
            f' xmlns:u="{base}wssecurity-utility-1.0.xsd"><w:UsernameToken>'
            f"<w:Username>{login[0]}</w:Username>"
            f'<w:Password Type="{base}username-token-profile-1.0#PasswordDigest">'
            f"{base64.b64encode(digest).decode()}</w:Password>"
            f"<w:Nonce>{base64.b64encode(nonce).decode()}</w:Nonce>"
            f"<u:Created>{created}</u:Created></w:UsernameToken></w:Security>"
        )
    return (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        f'<s:Header>{header}</s:Header><s:Body><{action} xmlns="{namespace}"/></s:Body>'
        "</s:Envelope>"
    )


def with_client(test, camera=CAMERA):
    async def run():
        async def snapshot():
            return b"jpeg"

        server = OnvifCamera(
            Identity(camera, "02:00:00:00:00:01", 24),
            Authenticator("protect", "correct-horse"),
            snapshot,
        )
        async with TestClient(TestServer(server.application())) as client:
            await test(client)

    asyncio.run(run())


LOGIN = ("protect", "correct-horse")


@pytest.mark.parametrize(
    ("login", "age", "status"),
    [
        (LOGIN, 0, 200),
        (("protect", "wrong"), 0, 401),
        (("x", LOGIN[1]), 0, 401),
        (LOGIN, 3600, 401),
        (None, 0, 401),
    ],
)
def test_login(login, age, status):
    async def check(client):
        body = envelope("GetDeviceInformation", login=login, age=age)
        response = await client.post("/onvif/device_service", data=body)
        assert response.status == status

    with_client(check)


def test_clock_is_readable_before_login():
    async def check(client):
        response = await client.post("/onvif/device_service", data=envelope("GetSystemDateAndTime"))
        assert response.status == 200

    with_client(check)


def test_http_digest_and_basic():
    async def check(client):
        url = client.make_url("/snapshot.jpg")
        assert (await client.get("/snapshot.jpg")).status == 401
        for password, status in (("correct-horse", 200), ("wrong", 401)):
            digest = aiohttp.DigestAuthMiddleware("protect", password)
            async with aiohttp.ClientSession(middlewares=(digest,)) as session:
                assert (await session.get(url)).status == status
            basic = base64.b64encode(f"protect:{password}".encode()).decode()
            response = await client.get(
                "/snapshot.jpg", headers={"Authorization": f"Basic {basic}"}
            )
            assert response.status == status

    with_client(check)


@pytest.mark.parametrize("camera", [CAMERA, SOUND])
def test_every_answer_is_well_formed(camera):
    actions = re.findall(r"_(device|media)_(Get\w+)", " ".join(dir(OnvifCamera)))
    assert len(actions) > 15

    async def check(client):
        for service, action in actions:
            body = envelope(action, DEVICE if service == "device" else MEDIA, LOGIN)
            response = await client.post(f"/onvif/{service}_service", data=body)
            text = await response.text()
            assert response.status == 200, text
            root = ElementTree.fromstring(text)
            assert root[0][0].tag.endswith(f"{action}Response")

    with_client(check, camera)


@pytest.mark.parametrize(("camera", "sound"), [(CAMERA, False), (SOUND, True)])
def test_profile_announces_sound(camera, sound):
    async def check(client):
        body = envelope("GetProfiles", MEDIA, LOGIN)
        text = await (await client.post("/onvif/media_service", data=body)).text()
        # The order of the parts is fixed by the ONVIF schema.
        parts = re.findall(r"<tt:(\w+(?:Source|Encoder)Configuration) ", text)
        video = ["VideoSourceConfiguration", "VideoEncoderConfiguration"]
        audio = ["AudioSourceConfiguration", "AudioEncoderConfiguration"]
        assert parts == ([video[0], audio[0], video[1], audio[1]] if sound else video)
        assert ("<tt:SampleRate>16</tt:SampleRate>" in text) == sound

    with_client(check, camera)


def test_stream_address():
    async def check(client):
        body = envelope("GetStreamUri", MEDIA, LOGIN)
        response = await client.post("/onvif/media_service", data=body)
        assert "rtsp://192.0.2.21:554/garage_left<" in await response.text()

    with_client(check)


@pytest.mark.parametrize("body", ["", "junk", "<!DOCTYPE x><a/>", "<a/>"])
def test_malformed_requests(body):
    async def check(client):
        assert (await client.post("/onvif/device_service", data=body)).status == 400

    with_client(check)


def test_unknown_action():
    async def check(client):
        body = envelope("SystemReboot", login=LOGIN)
        assert (await client.post("/onvif/device_service", data=body)).status == 500

    with_client(check)
