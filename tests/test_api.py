"""API client behaviour: URLs, envelopes, command payloads and token refresh."""

from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.prusa_connect.api import PrusaConnectAPI, PrusaConnectAPIError
from custom_components.prusa_connect.const import API_BASE_URL, API_PREFIX


class _Response:
    """Minimal aiohttp-like response."""

    def __init__(self, status=200, payload=None, body=b""):
        self.status = status
        self._payload = payload
        self._body = body

    async def json(self):
        return self._payload

    async def read(self):
        return self._body

    async def text(self):
        return json.dumps(self._payload) if self._payload is not None else ""

    def raise_for_status(self):
        if self.status >= 400:
            raise AssertionError(f"unexpected HTTP {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """Records requests and replays queued responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.responses.pop(0)

    def get(self, url, **kwargs):
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self.responses.pop(0)


def _api(session, **kwargs):
    return PrusaConnectAPI(session, "ACCESS", "REFRESH", **kwargs)


def test_printers_url_and_envelope(printers):
    """Collections are unwrapped from their single-key envelope."""
    session = _Session(_Response(payload={"printers": printers}))
    result = asyncio.run(_api(session).get_printers())

    assert session.calls[0]["url"] == f"{API_BASE_URL}{API_PREFIX}/printers"
    assert result == printers


def test_missing_envelope_key_yields_empty_list():
    """An unexpected body shape must not raise."""
    session = _Session(_Response(payload={}))
    assert asyncio.run(_api(session).get_printers()) == []


def test_bearer_token_is_sent():
    """Requests authenticate with the Prusa Account access token."""
    session = _Session(_Response(payload={"printers": []}))
    asyncio.run(_api(session).get_printers())
    assert session.calls[0]["headers"]["Authorization"] == "Bearer ACCESS"


@pytest.mark.parametrize(
    ("method_name", "expected_command"),
    [
        ("pause_print", "PAUSE_PRINT"),
        ("resume_print", "RESUME_PRINT"),
        ("stop_print", "STOP_PRINT"),
        ("set_ready", "SET_PRINTER_READY"),
        ("set_unready", "CANCEL_PRINTER_READY"),
    ],
)
def test_commands_use_api_names(method_name, expected_command, supported_commands):
    """Command names must match what the printer advertises."""
    session = _Session(_Response(status=204))
    asyncio.run(getattr(_api(session), method_name)("UUID"))

    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/app/printers/UUID/commands")
    assert call["json"] == {"command": expected_command, "kwargs": {}}
    assert expected_command in {c["command"] for c in supported_commands}


def test_command_arguments_go_in_kwargs():
    """Arguments are nested under `kwargs`, as the web app sends them."""
    session = _Session(_Response(status=204))
    asyncio.run(_api(session).start_print("UUID", "/usb/A.BGC"))

    assert session.calls[0]["json"] == {
        "command": "START_PRINT",
        "kwargs": {"path": "/usb/A.BGC"},
    }


def test_dialog_response_payload():
    """Dialog replies carry both declared arguments."""
    session = _Session(_Response(status=204))
    asyncio.run(_api(session).respond_to_dialog("UUID", 7, "YES"))

    assert session.calls[0]["json"] == {
        "command": "DIALOG_ACTION",
        "kwargs": {"dialog_id": 7, "button": "YES"},
    }


def test_401_triggers_refresh_then_retries(monkeypatch):
    """An expired token is refreshed once and the request replayed."""
    session = _Session(
        _Response(status=401),
        _Response(payload={"printers": []}),
    )
    persisted = {}

    async def fake_refresh(_session, _refresh_token):
        return {"access_token": "NEW", "refresh_token": "NEWREFRESH"}

    monkeypatch.setattr(
        "custom_components.prusa_connect.api.refresh_access_token", fake_refresh
    )

    async def on_update(tokens):
        persisted.update(tokens)

    asyncio.run(_api(session, token_update_callback=on_update).get_printers())

    assert len(session.calls) == 2
    assert session.calls[1]["headers"]["Authorization"] == "Bearer NEW"
    assert persisted["access_token"] == "NEW"


def test_401_twice_raises_auth_failed(monkeypatch):
    """If the refreshed token is also rejected, reauth is required."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    session = _Session(_Response(status=401), _Response(status=401))

    async def fake_refresh(_session, _refresh_token):
        return {"access_token": "NEW", "refresh_token": "NEWREFRESH"}

    monkeypatch.setattr(
        "custom_components.prusa_connect.api.refresh_access_token", fake_refresh
    )

    with pytest.raises(ConfigEntryAuthFailed):
        asyncio.run(_api(session).get_printers())


def test_preview_url_is_fetched_verbatim(job):
    """The job's preview_url is already API-relative and includes /app."""
    session = _Session(_Response(body=b"\x89PNG"))
    url = job["file"]["preview_url"]
    data = asyncio.run(_api(session).get_bytes(url))

    assert session.calls[0]["url"] == f"{API_BASE_URL}{url}"
    assert data == b"\x89PNG"


def test_binary_fetch_returns_none_on_error():
    """A missing asset yields None rather than raising."""
    session = _Session(_Response(status=404))
    assert asyncio.run(_api(session).get_bytes("/app/preview.png")) is None


# --- Cameras ----------------------------------------------------------------

GRAPHQL_URL = "https://connect-api.prusa3d.com/graphql"
SNAPSHOT_URL = (
    "https://camera-service-snapshots.prusa3d.com/v1/snapshot/"
    "00000000-0000-4000-8000-00000000ca01"
)


def _node(**overrides):
    return {
        "id": "00000000-0000-4000-8000-00000000ca01",
        "name": "Buddy3D Camera",
        "token": "CAMERATOKEN000000000",
        "type": "BUDDY3D",
        "features": ["GetSnapshot", "WebRtc"],
        "registeredAt": "2026-01-01T00:00:00Z",
        "snapshots": {"lastSnapshotUrl": SNAPSHOT_URL},
        **overrides,
    }


UNREGISTERED = _node(
    id="00000000-0000-4000-8000-00000000ca02",
    name=None,
    type="WEB",
    features=[],
    registeredAt=None,
)


def _page(*nodes, cursor=None):
    return _Response(
        payload={
            "data": {
                "camera": {
                    "camerasConnection": {
                        "__typename": "CameraConnection",
                        "edges": [{"node": node} for node in nodes],
                        "pageInfo": {
                            "hasNextPage": cursor is not None,
                            "endCursor": cursor,
                        },
                    }
                }
            }
        }
    )


def _camera_session(*responses):
    """A session answering environment.js first, as every listing reads it."""
    return _Session(_Response(), *responses)


def _stub_refresh(monkeypatch):
    refreshes = []

    async def fake_refresh(_session, refresh_token):
        refreshes.append(refresh_token)
        return {"access_token": "NEW", "refresh_token": "NEWREFRESH"}

    monkeypatch.setattr(
        "custom_components.prusa_connect.api.refresh_access_token", fake_refresh
    )
    return refreshes


def test_cameras_are_listed_over_graphql():
    session = _camera_session(_page(_node()))
    cameras = asyncio.run(_api(session).get_printer_cameras("PRINTER"))

    assert cameras == [_node()]
    call = session.calls[1]
    assert (call["method"], call["url"]) == ("POST", GRAPHQL_URL)
    assert call["headers"]["Authorization"] == "Bearer ACCESS"
    assert call["json"]["variables"] == {"printerUuid": "PRINTER", "after": None}
    assert "mutation" not in call["json"]["query"]


def test_unregistered_cameras_are_skipped():
    session = _camera_session(_page(UNREGISTERED, _node()))
    cameras = asyncio.run(_api(session).get_printer_cameras("PRINTER"))
    assert [c["id"] for c in cameras] == [_node()["id"]]


def test_camera_listing_follows_pages():
    session = _camera_session(_page(_node(), cursor="C1"), _page(_node(id="second")))
    cameras = asyncio.run(_api(session).get_printer_cameras("PRINTER"))

    assert [c["id"] for c in cameras] == [_node()["id"], "second"]
    assert session.calls[2]["json"]["variables"]["after"] == "C1"


def test_a_cursor_that_does_not_advance_is_an_error():
    """Looping forever would hang setup; a partial list could mis-migrate."""
    session = _camera_session(_page(_node(), cursor="C1"), _page(_node(), cursor="C1"))
    with pytest.raises(PrusaConnectAPIError, match="pag"):
        asyncio.run(_api(session).get_printer_cameras("PRINTER"))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {"errors": [{"message": "Cannot query field"}], "data": None},
            "Cannot query field",
        ),
        (
            {
                "data": {
                    "camera": {
                        "camerasConnection": {
                            "__typename": "CameraServiceError",
                            "errorCode": "FORBIDDEN",
                            "message": "no access",
                        }
                    }
                }
            },
            "FORBIDDEN.*no access",
        ),
        ({"data": {"camera": None}}, "[Uu]nexpected"),
        ([], "[Uu]nexpected"),
    ],
    ids=["graphql-errors", "camera-service-error", "null-camera", "not-an-object"],
)
def test_failures_reported_with_http_200_raise(payload, message):
    session = _camera_session(_Response(payload=payload))
    with pytest.raises(PrusaConnectAPIError, match=message):
        asyncio.run(_api(session).get_printer_cameras("PRINTER"))


def test_camera_listing_refreshes_once_on_401(monkeypatch):
    refreshes = _stub_refresh(monkeypatch)
    session = _camera_session(_Response(status=401), _page(_node()))
    cameras = asyncio.run(_api(session).get_printer_cameras("PRINTER"))

    assert len(cameras) == 1
    assert refreshes == ["REFRESH"]
    assert session.calls[2]["headers"]["Authorization"] == "Bearer NEW"


def test_snapshot_is_fetched_with_the_bearer_token():
    session = _Session(_Response(body=b"\xff\xd8jpeg"))
    data = asyncio.run(_api(session).get_camera_snapshot(SNAPSHOT_URL))

    assert data == b"\xff\xd8jpeg"
    assert session.calls[0]["url"] == SNAPSHOT_URL
    assert session.calls[0]["headers"]["Authorization"] == "Bearer ACCESS"


def test_snapshot_not_found_is_none():
    session = _Session(_Response(status=404))
    assert asyncio.run(_api(session).get_camera_snapshot(SNAPSHOT_URL)) is None


def test_snapshot_refreshes_once_on_401(monkeypatch):
    refreshes = _stub_refresh(monkeypatch)
    session = _Session(_Response(status=401), _Response(body=b"jpeg"))
    assert asyncio.run(_api(session).get_camera_snapshot(SNAPSHOT_URL)) == b"jpeg"
    assert refreshes == ["REFRESH"]
    assert session.calls[1]["headers"]["Authorization"] == "Bearer NEW"


def test_camera_without_a_snapshot_url_has_no_image():
    session = _Session()
    assert asyncio.run(_api(session).get_camera_snapshot(None)) is None
    assert session.calls == []


UNTRUSTED_URLS = [
    "http://camera-service-snapshots.prusa3d.com/v1/snapshot/x",
    "https://evil.example/v1/snapshot/x",
    "https://evilprusa3d.com/x",
    "https://prusa3d.com.evil.example/x",
    "https://connect.prusa3d.com@evil.example/x",
    "https://user:pw@connect.prusa3d.com/x",
    "https://connect.prusa3d.com:8443/x",
    "https://[broken",
]


@pytest.mark.parametrize("url", UNTRUSTED_URLS)
def test_token_is_never_sent_to_an_untrusted_url(url):
    session = _Session()
    with pytest.raises(PrusaConnectAPIError, match="[Rr]efusing"):
        asyncio.run(_api(session).get_camera_snapshot(url))
    assert session.calls == []


def test_webrtc_config_refuses_an_untrusted_url():
    session = _Session()
    with pytest.raises(PrusaConnectAPIError, match="[Rr]efusing"):
        asyncio.run(_api(session).get_webrtc_config("https://evil.example/x"))
    assert session.calls == []


# --- Camera WebRTC configuration ---------------------------------------------

WEBRTC_URL = "https://camera-service-api.prusa3d.com/v1/camera-webrtc-config"

_TURN_SERVER = {
    "urls": [
        "turns:coturn.prusa3d.com:5349",
        "turn:coturn.prusa3d.com:3478?transport=udp",
    ],
    "username": "1700000000:000000",
    "credential": "EXAMPLETURNCREDENTIALAAAAAA=",
}
_STUN_SERVER = {
    "urls": [f"stun:stun{n}.l.google.com:3478" for n in range(1, 10)]
}


def test_webrtc_config_trims_stun_and_keeps_turn():
    """The camera is embedded; the web app never sends it more than two STUN URLs."""
    session = _Session(
        _Response(
            payload={
                "configuration": {
                    "iceServers": [_STUN_SERVER, _TURN_SERVER],
                    "iceTransportPolicy": "all",
                },
                "ttl": 300,
            }
        )
    )
    config = asyncio.run(_api(session).get_webrtc_config(WEBRTC_URL))

    assert config["ttl"] == 300
    assert config["policy"] == "all"
    assert len(config["ice_servers"]) == 2
    assert config["ice_servers"][0]["username"] == "1700000000:000000"
    assert len(config["ice_servers"][1]["urls"]) == 2


def test_webrtc_config_without_turn_demands_reauth():
    """A STUN-only response means the token predates the 'connect' scope.

    Without this the camera would simply never connect, giving the user no
    indication that reauthenticating is what fixes it.
    """
    from homeassistant.exceptions import ConfigEntryAuthFailed

    session = _Session(
        _Response(payload={"configuration": {"iceServers": [_STUN_SERVER]}, "ttl": 300})
    )
    with pytest.raises(ConfigEntryAuthFailed, match="reauthenticate"):
        asyncio.run(_api(session).get_webrtc_config(WEBRTC_URL))


def test_webrtc_config_sends_bearer_token():
    session = _Session(
        _Response(payload={"configuration": {"iceServers": [_TURN_SERVER]}, "ttl": 300})
    )
    asyncio.run(_api(session).get_webrtc_config(WEBRTC_URL))
    assert session.calls[0]["headers"]["Authorization"] == "Bearer ACCESS"


def test_environment_is_parsed_from_javascript():
    """Camera hosts are published in a runtime document, not fixed in code."""
    body = (
        "window.CAMERA_SIGNALING_SERVER = 'signal.prusa3d.com'\n"
        "window.CAMERA_WEBRTC_CONFIG_URL = 'https://cfg.prusa3d.com/v1/x'\n"
        "window.MAINTENANCE_MODE = ''\n"
        "const global = window\n"
    )
    session = _Session(_Response(body=body.encode()))
    session.responses[0].text = lambda: _text(body)

    env = asyncio.run(_api(session).get_environment())
    assert env["CAMERA_SIGNALING_SERVER"] == "signal.prusa3d.com"
    assert env["CAMERA_WEBRTC_CONFIG_URL"] == "https://cfg.prusa3d.com/v1/x"


async def _text(value):
    return value


def test_environment_falls_back_to_defaults_when_empty():
    """Blank values must not override the known-good defaults."""
    from custom_components.prusa_connect.const import ENVIRONMENT_DEFAULTS

    body = "window.CAMERA_SIGNALING_SERVER = ''\n"
    session = _Session(_Response())
    session.responses[0].text = lambda: _text(body)

    env = asyncio.run(_api(session).get_environment())
    assert env["CAMERA_SIGNALING_SERVER"] == (
        ENVIRONMENT_DEFAULTS["CAMERA_SIGNALING_SERVER"]
    )


def test_environment_ignores_hosts_outside_prusa():
    """These hosts receive the access token, so the document is not trusted blindly."""
    from custom_components.prusa_connect.const import ENVIRONMENT_DEFAULTS

    body = (
        "window.CAMERA_SIGNALING_SERVER = 'evil.example'\n"
        "window.CAMERA_WEBRTC_CONFIG_URL = 'http://camera-service-api.prusa3d.com/x'\n"
        "window.GRAPHQL_API_URL = 'https://evil.example/graphql'\n"
    )
    session = _Session(_Response())
    session.responses[0].text = lambda: _text(body)

    env = asyncio.run(_api(session).get_environment())
    assert {k: env[k] for k in ENVIRONMENT_DEFAULTS} == ENVIRONMENT_DEFAULTS
    assert env["GRAPHQL_API_URL"] == GRAPHQL_URL
