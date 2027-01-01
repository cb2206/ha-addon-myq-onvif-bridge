"""A small ONVIF server: just what UniFi Protect needs to adopt a camera."""

import base64
import datetime
import hashlib
import hmac
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from aiohttp import web

from . import __version__
from .config import AUDIO_HZ, AUDIO_KBPS, Camera, device_uuid

_SOAP = "http://www.w3.org/2003/05/soap-envelope"
_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
_REALM = "myq-onvif-bridge"
_MAX_CLOCK_SKEW = 600
_NONCE_LIFETIME = 300
_NO_MULTICAST = (
    "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type>"
    "<tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address><tt:Port>0</tt:Port>"
    "<tt:TTL>0</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
)
# ONVIF lets clients call these before they log in.
_PUBLIC = {"GetSystemDateAndTime", "GetCapabilities", "GetServices", "GetServiceCapabilities"}

log = logging.getLogger("bridge.onvif")


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


class Authenticator:
    """Check WS-Security tokens and HTTP Basic or Digest logins."""

    def __init__(self, username: str, password: str) -> None:
        self._username = username
        self._password = password
        self._key = secrets.token_bytes(16)

    def check_token(self, envelope: ElementTree.Element) -> bool | None:
        """Check a WS-Security UsernameToken. None means there is none."""
        token = envelope.find(f"{{{_SOAP}}}Header/{{{_WSSE}}}Security/{{{_WSSE}}}UsernameToken")
        if token is None:
            return None
        username = (token.findtext(f"{{{_WSSE}}}Username") or "").strip()
        element = token.find(f"{{{_WSSE}}}Password")
        password = (element.text or "").strip() if element is not None else ""
        if element is not None and element.get("Type", "").endswith("#PasswordDigest"):
            created = (token.findtext(f"{{{_WSU}}}Created") or "").strip()
            try:
                nonce = base64.b64decode(token.findtext(f"{{{_WSSE}}}Nonce") or "")
                when = datetime.datetime.fromisoformat(created)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=datetime.UTC)
                skew = abs(time.time() - when.timestamp())
            except ValueError:
                return False
            if skew > _MAX_CLOCK_SKEW:
                log.warning("Login refused: the client's clock is off by %d seconds", skew)
                return False
            digest = hashlib.sha1(nonce + created.encode() + self._password.encode()).digest()
            expected = base64.b64encode(digest).decode()
        else:
            expected = self._password
        return _same(username, self._username) and _same(password, expected)

    def check_http(self, method: str, header: str | None) -> bool | None:
        """Check an HTTP Authorization header. None means there is none."""
        if not header:
            return None
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "basic":
            try:
                login = base64.b64decode(value).decode()
            except ValueError:
                return False
            return _same(login, f"{self._username}:{self._password}")
        if scheme.lower() != "digest":
            return False
        fields = {
            k.lower(): quoted or plain
            for k, quoted, plain in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', value)
        }
        if not _same(fields.get("username", ""), self._username) or not self._fresh(
            fields.get("nonce", "")
        ):
            return False

        def md5(text: str) -> str:
            return hashlib.md5(text.encode()).hexdigest()

        ha1 = md5(f"{self._username}:{_REALM}:{self._password}")
        ha2 = md5(f"{method}:{fields.get('uri', '')}")
        middle = fields["nonce"]
        if fields.get("qop"):
            middle += f":{fields.get('nc', '')}:{fields.get('cnonce', '')}:{fields['qop']}"
        return _same(fields.get("response", ""), md5(f"{ha1}:{middle}:{ha2}"))

    def challenge(self) -> str:
        """Return the WWW-Authenticate header that asks for a login."""
        now = str(int(time.time()))
        return f'Digest realm="{_REALM}", qop="auth", nonce="{now}-{self._sign(now)}"'

    def _sign(self, text: str) -> str:
        return hmac.new(self._key, text.encode(), hashlib.sha256).hexdigest()[:32]

    def _fresh(self, nonce: str) -> bool:
        issued, _, signature = nonce.partition("-")
        return (
            issued.isdecimal()
            and _same(signature, self._sign(issued))
            and time.time() - int(issued) < _NONCE_LIFETIME
        )


@dataclass(frozen=True)
class Identity:
    """How a camera describes itself on the network."""

    camera: Camera
    mac: str
    prefix: int


class OnvifCamera:
    """The ONVIF device and media services of one camera."""

    def __init__(
        self,
        identity: Identity,
        auth: Authenticator,
        snapshot: Callable[[], Awaitable[bytes | None]],
    ) -> None:
        self._id = identity
        self._auth = auth
        self._snapshot = snapshot
        self._base = f"http://{identity.camera.ip}"
        self._refused = 0.0

    def application(self) -> web.Application:
        """Return the web application that serves this camera."""
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_post("/onvif/{service}", self._soap)
        app.router.add_get("/snapshot.jpg", self._image)
        return app

    async def _image(self, request: web.Request) -> web.Response:
        if not self._auth.check_http(request.method, request.headers.get("Authorization")):
            return web.Response(status=401, headers={"WWW-Authenticate": self._auth.challenge()})
        image = await self._snapshot()
        if image is None:
            return web.Response(status=503, headers={"Retry-After": "30"})
        return web.Response(body=image, content_type="image/jpeg")

    async def _soap(self, request: web.Request) -> web.Response:
        body = await request.read()
        try:
            if b"<!DOCTYPE" in body:
                raise ValueError("document types are not allowed")
            envelope = ElementTree.fromstring(body)
            action = envelope.find(f"{{{_SOAP}}}Body")[0]
        except (ElementTree.ParseError, ValueError, TypeError, IndexError):
            return self._fault("Sender", "ter:WellFormed", "Invalid request", 400)
        namespace, _, name = action.tag.lstrip("{").rpartition("}")
        name = name or action.tag

        if name not in _PUBLIC:
            allowed = self._auth.check_token(envelope)
            if allowed is None:
                allowed = self._auth.check_http(
                    request.method, request.headers.get("Authorization")
                )
            if not allowed:
                if allowed is False:
                    self._log_refused(request.remote)
                response = self._fault("Sender", "ter:NotAuthorized", "Not authorized", 401)
                response.headers["WWW-Authenticate"] = self._auth.challenge()
                return response

        prefix = {_DEVICE: "device", _MEDIA: "media"}.get(namespace)
        handler = getattr(self, f"_{prefix}_{name}", None) if prefix else None
        if handler is None:
            log.info("%s: unsupported ONVIF request %s", self._id.camera.name, name)
            return self._fault("Receiver", "ter:ActionNotSupported", "Not supported", 500)
        log.debug("%s: %s from %s", self._id.camera.name, name, request.remote)
        return self._envelope(handler(action), 200)

    def _log_refused(self, remote: str | None) -> None:
        if time.monotonic() - self._refused > 60 or not self._refused:
            self._refused = time.monotonic()
            log.warning("%s: wrong username or password from %s", self._id.camera.name, remote)

    @staticmethod
    def _envelope(body: str, status: int) -> web.Response:
        return web.Response(
            status=status,
            content_type="application/soap+xml",
            charset="utf-8",
            text=(
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<s:Envelope xmlns:s="{_SOAP}" xmlns:tds="{_DEVICE}" xmlns:trt="{_MEDIA}"'
                ' xmlns:tt="http://www.onvif.org/ver10/schema"'
                ' xmlns:ter="http://www.onvif.org/ver10/error">'
                f"<s:Body>{body}</s:Body></s:Envelope>"
            ),
        )

    def _fault(self, code: str, subcode: str, reason: str, status: int) -> web.Response:
        return self._envelope(
            f"<s:Fault><s:Code><s:Value>s:{code}</s:Value><s:Subcode><s:Value>{subcode}"
            "</s:Value></s:Subcode></s:Code><s:Reason>"
            f'<s:Text xml:lang="en">{reason}</s:Text></s:Reason></s:Fault>',
            status,
        )

    # ---- Device service ----------------------------------------------------

    def _device_GetSystemDateAndTime(self, _: ElementTree.Element) -> str:
        now = datetime.datetime.now(datetime.UTC)
        stamp = (
            f"<tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute>"
            f"<tt:Second>{now.second}</tt:Second></tt:Time><tt:Date><tt:Year>{now.year}</tt:Year>"
            f"<tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>"
        )
        return (
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime>"
            "<tt:DateTimeType>NTP</tt:DateTimeType><tt:DaylightSavings>false</tt:DaylightSavings>"
            f"<tt:TimeZone><tt:TZ>UTC0</tt:TZ></tt:TimeZone><tt:UTCDateTime>{stamp}"
            f"</tt:UTCDateTime><tt:LocalDateTime>{stamp}</tt:LocalDateTime>"
            "</tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>"
        )

    def _device_GetCapabilities(self, _: ElementTree.Element) -> str:
        return (
            "<tds:GetCapabilitiesResponse><tds:Capabilities>"
            f"<tt:Device><tt:XAddr>{self._base}/onvif/device_service</tt:XAddr></tt:Device>"
            f"<tt:Media><tt:XAddr>{self._base}/onvif/media_service</tt:XAddr>"
            "<tt:StreamingCapabilities><tt:RTPMulticast>false</tt:RTPMulticast>"
            "<tt:RTP_TCP>true</tt:RTP_TCP><tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP>"
            "</tt:StreamingCapabilities></tt:Media>"
            "</tds:Capabilities></tds:GetCapabilitiesResponse>"
        )

    def _device_GetServices(self, _: ElementTree.Element) -> str:
        services = "".join(
            f"<tds:Service><tds:Namespace>{namespace}</tds:Namespace>"
            f"<tds:XAddr>{self._base}/onvif/{path}</tds:XAddr><tds:Version>"
            "<tt:Major>2</tt:Major><tt:Minor>5</tt:Minor></tds:Version></tds:Service>"
            for namespace, path in ((_DEVICE, "device_service"), (_MEDIA, "media_service"))
        )
        return f"<tds:GetServicesResponse>{services}</tds:GetServicesResponse>"

    def _device_GetServiceCapabilities(self, _: ElementTree.Element) -> str:
        return (
            "<tds:GetServiceCapabilitiesResponse><tds:Capabilities><tds:Network/>"
            '<tds:Security UsernameToken="true" HttpDigest="true"/><tds:System/>'
            "</tds:Capabilities></tds:GetServiceCapabilitiesResponse>"
        )

    def _device_GetDeviceInformation(self, _: ElementTree.Element) -> str:
        return (
            "<tds:GetDeviceInformationResponse>"
            "<tds:Manufacturer>myQ ONVIF Bridge</tds:Manufacturer>"
            f"<tds:Model>{escape(self._id.camera.name)}</tds:Model>"
            f"<tds:FirmwareVersion>{__version__}</tds:FirmwareVersion>"
            f"<tds:SerialNumber>{self._id.mac.replace(':', '').upper()}</tds:SerialNumber>"
            f"<tds:HardwareId>{device_uuid(self._id.mac)}</tds:HardwareId>"
            "</tds:GetDeviceInformationResponse>"
        )

    def _device_GetScopes(self, _: ElementTree.Element) -> str:
        name = quote(self._id.camera.name, safe="")
        scopes = "".join(
            "<tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef>"
            f"<tt:ScopeItem>onvif://www.onvif.org/{scope}</tt:ScopeItem></tds:Scopes>"
            for scope in ("Profile/Streaming", "type/video_encoder", f"name/{name}")
        )
        return f"<tds:GetScopesResponse>{scopes}</tds:GetScopesResponse>"

    def _device_GetHostname(self, _: ElementTree.Element) -> str:
        host = self._id.camera.path.replace("_", "-")
        return (
            "<tds:GetHostnameResponse><tds:HostnameInformation><tt:FromDHCP>false</tt:FromDHCP>"
            f"<tt:Name>{host}</tt:Name></tds:HostnameInformation></tds:GetHostnameResponse>"
        )

    def _device_GetNetworkInterfaces(self, _: ElementTree.Element) -> str:
        return (
            '<tds:GetNetworkInterfacesResponse><tds:NetworkInterfaces token="eth0">'
            "<tt:Enabled>true</tt:Enabled><tt:Info><tt:Name>eth0</tt:Name>"
            f"<tt:HwAddress>{self._id.mac}</tt:HwAddress><tt:MTU>1500</tt:MTU></tt:Info>"
            "<tt:IPv4><tt:Enabled>true</tt:Enabled><tt:Config><tt:Manual>"
            f"<tt:Address>{self._id.camera.ip}</tt:Address>"
            f"<tt:PrefixLength>{self._id.prefix}</tt:PrefixLength></tt:Manual>"
            "<tt:DHCP>false</tt:DHCP></tt:Config></tt:IPv4>"
            "</tds:NetworkInterfaces></tds:GetNetworkInterfacesResponse>"
        )

    # ---- Media service -----------------------------------------------------

    def _resolution(self) -> str:
        camera = self._id.camera
        return f"<tt:Width>{camera.width}</tt:Width><tt:Height>{camera.height}</tt:Height>"

    def _source_configuration(self, tag: str) -> str:
        camera = self._id.camera
        return (
            f'<{tag} token="source_config"><tt:Name>Video source</tt:Name>'
            "<tt:UseCount>1</tt:UseCount><tt:SourceToken>source</tt:SourceToken>"
            f'<tt:Bounds x="0" y="0" width="{camera.width}" height="{camera.height}"/></{tag}>'
        )

    def _encoder_configuration(self, tag: str) -> str:
        fps = self._id.camera.fps
        return (
            f'<{tag} token="encoder_config"><tt:Name>Video encoder</tt:Name>'
            "<tt:UseCount>1</tt:UseCount><tt:Encoding>H264</tt:Encoding>"
            f"<tt:Resolution>{self._resolution()}</tt:Resolution><tt:Quality>4</tt:Quality>"
            f"<tt:RateControl><tt:FrameRateLimit>{fps}</tt:FrameRateLimit>"
            "<tt:EncodingInterval>1</tt:EncodingInterval><tt:BitrateLimit>2048</tt:BitrateLimit>"
            f"</tt:RateControl><tt:H264><tt:GovLength>{fps * 2}</tt:GovLength>"
            "<tt:H264Profile>Main</tt:H264Profile></tt:H264>"
            f"{_NO_MULTICAST}"
            f"<tt:SessionTimeout>PT60S</tt:SessionTimeout></{tag}>"
        )

    def _profile(self, tag: str) -> str:
        return (
            f'<trt:{tag} token="main" fixed="true"><tt:Name>Main</tt:Name>'
            f"{self._source_configuration('tt:VideoSourceConfiguration')}"
            f"{self._audio_source_configuration('tt:AudioSourceConfiguration')}"
            f"{self._encoder_configuration('tt:VideoEncoderConfiguration')}"
            f"{self._audio_encoder_configuration('tt:AudioEncoderConfiguration')}</trt:{tag}>"
        )

    def _audio_source_configuration(self, tag: str) -> str:
        if not self._id.camera.audio_entity_id:
            return ""
        return (
            f'<{tag} token="audio_source_config"><tt:Name>Audio source</tt:Name>'
            f"<tt:UseCount>1</tt:UseCount><tt:SourceToken>audio_source</tt:SourceToken></{tag}>"
        )

    def _audio_encoder_configuration(self, tag: str) -> str:
        if not self._id.camera.audio_entity_id:
            return ""
        return (
            f'<{tag} token="audio_encoder_config"><tt:Name>Audio encoder</tt:Name>'
            "<tt:UseCount>1</tt:UseCount><tt:Encoding>AAC</tt:Encoding>"
            f"<tt:Bitrate>{AUDIO_KBPS}</tt:Bitrate>"
            # ONVIF gives the sample rate in kHz.
            f"<tt:SampleRate>{AUDIO_HZ // 1000}</tt:SampleRate>{_NO_MULTICAST}"
            f"<tt:SessionTimeout>PT60S</tt:SessionTimeout></{tag}>"
        )

    @staticmethod
    def _uri(response: str, uri: str) -> str:
        return (
            f"<trt:{response}><trt:MediaUri><tt:Uri>{uri}</tt:Uri>"
            "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>"
            "<tt:InvalidAfterReboot>false</tt:InvalidAfterReboot><tt:Timeout>PT0S</tt:Timeout>"
            f"</trt:MediaUri></trt:{response}>"
        )

    def _media_GetServiceCapabilities(self, _: ElementTree.Element) -> str:
        return (
            '<trt:GetServiceCapabilitiesResponse><trt:Capabilities SnapshotUri="true">'
            '<trt:ProfileCapabilities MaximumNumberOfProfiles="1"/><trt:StreamingCapabilities'
            ' RTPMulticast="false" RTP_TCP="true" RTP_RTSP_TCP="true"/></trt:Capabilities>'
            "</trt:GetServiceCapabilitiesResponse>"
        )

    def _media_GetProfiles(self, _: ElementTree.Element) -> str:
        return f"<trt:GetProfilesResponse>{self._profile('Profiles')}</trt:GetProfilesResponse>"

    def _media_GetProfile(self, _: ElementTree.Element) -> str:
        return f"<trt:GetProfileResponse>{self._profile('Profile')}</trt:GetProfileResponse>"

    def _media_GetVideoSources(self, _: ElementTree.Element) -> str:
        return (
            '<trt:GetVideoSourcesResponse><trt:VideoSources token="source">'
            f"<tt:Framerate>{self._id.camera.fps}</tt:Framerate>"
            f"<tt:Resolution>{self._resolution()}</tt:Resolution>"
            "</trt:VideoSources></trt:GetVideoSourcesResponse>"
        )

    def _media_GetVideoSourceConfigurations(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetVideoSourceConfigurationsResponse>"
            f"{self._source_configuration('trt:Configurations')}"
            "</trt:GetVideoSourceConfigurationsResponse>"
        )

    def _media_GetVideoEncoderConfigurations(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetVideoEncoderConfigurationsResponse>"
            f"{self._encoder_configuration('trt:Configurations')}"
            "</trt:GetVideoEncoderConfigurationsResponse>"
        )

    def _media_GetVideoEncoderConfiguration(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetVideoEncoderConfigurationResponse>"
            f"{self._encoder_configuration('trt:Configuration')}"
            "</trt:GetVideoEncoderConfigurationResponse>"
        )

    def _media_GetVideoEncoderConfigurationOptions(self, _: ElementTree.Element) -> str:
        fps = self._id.camera.fps

        def span(tag: str, low: int, high: int) -> str:
            return f"<tt:{tag}><tt:Min>{low}</tt:Min><tt:Max>{high}</tt:Max></tt:{tag}>"

        return (
            "<trt:GetVideoEncoderConfigurationOptionsResponse><trt:Options>"
            f"{span('QualityRange', 4, 4)}<tt:H264><tt:ResolutionsAvailable>{self._resolution()}"
            f"</tt:ResolutionsAvailable>{span('GovLengthRange', fps * 2, fps * 2)}"
            f"{span('FrameRateRange', fps, fps)}{span('EncodingIntervalRange', 1, 1)}"
            "<tt:H264ProfilesSupported>Main</tt:H264ProfilesSupported></tt:H264>"
            "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>"
        )

    def _media_GetAudioSources(self, _: ElementTree.Element) -> str:
        source = (
            '<trt:AudioSources token="audio_source"><tt:Channels>1</tt:Channels></trt:AudioSources>'
            if self._id.camera.audio_entity_id
            else ""
        )
        return f"<trt:GetAudioSourcesResponse>{source}</trt:GetAudioSourcesResponse>"

    def _media_GetAudioSourceConfigurations(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetAudioSourceConfigurationsResponse>"
            f"{self._audio_source_configuration('trt:Configurations')}"
            "</trt:GetAudioSourceConfigurationsResponse>"
        )

    def _media_GetAudioSourceConfiguration(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetAudioSourceConfigurationResponse>"
            f"{self._audio_source_configuration('trt:Configuration')}"
            "</trt:GetAudioSourceConfigurationResponse>"
        )

    def _media_GetAudioEncoderConfiguration(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetAudioEncoderConfigurationResponse>"
            f"{self._audio_encoder_configuration('trt:Configuration')}"
            "</trt:GetAudioEncoderConfigurationResponse>"
        )

    def _media_GetAudioEncoderConfigurations(self, _: ElementTree.Element) -> str:
        return (
            "<trt:GetAudioEncoderConfigurationsResponse>"
            f"{self._audio_encoder_configuration('trt:Configurations')}"
            "</trt:GetAudioEncoderConfigurationsResponse>"
        )

    def _media_GetAudioEncoderConfigurationOptions(self, _: ElementTree.Element) -> str:
        options = (
            "<tt:Options><tt:Encoding>AAC</tt:Encoding>"
            f"<tt:BitrateList><tt:Items>{AUDIO_KBPS}</tt:Items></tt:BitrateList>"
            f"<tt:SampleRateList><tt:Items>{AUDIO_HZ // 1000}</tt:Items></tt:SampleRateList>"
            "</tt:Options>"
            if self._id.camera.audio_entity_id
            else ""
        )
        return (
            f"<trt:GetAudioEncoderConfigurationOptionsResponse><trt:Options>{options}"
            "</trt:Options></trt:GetAudioEncoderConfigurationOptionsResponse>"
        )

    def _media_GetStreamUri(self, _: ElementTree.Element) -> str:
        camera = self._id.camera
        return self._uri("GetStreamUriResponse", f"rtsp://{camera.ip}:554/{camera.path}")

    def _media_GetSnapshotUri(self, _: ElementTree.Element) -> str:
        return self._uri("GetSnapshotUriResponse", f"{self._base}/snapshot.jpg")
