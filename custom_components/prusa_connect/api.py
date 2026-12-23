"""API client for the Prusa Connect app API.

Endpoints live under https://connect.prusa3d.com/app and are authenticated with
the Prusa Account access token as a bearer token. Collection responses are
wrapped in a single-key envelope (``{"printers": [...]}``) rather than returned
as bare lists. Cameras are the exception: they moved to a GraphQL API on another
host, authenticated with the same token.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
from yarl import URL

from .auth import AuthenticationError, refresh_access_token
from .webrtc_protocol import has_turn_server, trim_ice_servers
from .const import (
    API_BASE_URL,
    API_PREFIX,
    CAMERAS_QUERY,
    ENVIRONMENT_DEFAULTS,
    ENVIRONMENT_URL,
    CMD_CANCEL_READY,
    CMD_DIALOG_ACTION,
    CMD_PAUSE,
    CMD_RESUME,
    CMD_SET_READY,
    CMD_START_PRINT,
    CMD_STOP,
    TRUSTED_DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class PrusaConnectAPIError(Exception):
    """Connect answered, but not with what was asked for."""


def _is_trusted_url(url: str) -> bool:
    """Whether the access token may be sent to this URL.

    Parsed with yarl because aiohttp requests with it too, so the host checked
    is the host contacted. Redirects need no check: aiohttp drops the
    Authorization header when the origin changes.
    """
    try:
        parsed = URL(url)
        host = parsed.host or ""
        return (
            parsed.scheme == "https"
            and parsed.port == 443
            and parsed.user is None
            and (host == TRUSTED_DOMAIN or host.endswith(f".{TRUSTED_DOMAIN}"))
        )
    except (TypeError, ValueError):
        return False


class PrusaConnectAPI:
    """Client for the Prusa Connect app API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        access_token: str,
        refresh_token: str,
        token_update_callback: Any = None,
    ) -> None:
        """Initialize the API client."""
        self._session = session
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_update_callback = token_update_callback
        self._refresh_lock = asyncio.Lock()

    def update_tokens(self, access_token: str, refresh_token: str) -> None:
        """Update stored tokens."""
        self._access_token = access_token
        self._refresh_token = refresh_token

    @property
    def access_token(self) -> str:
        """The current access token.

        Camera signalling authenticates over a WebSocket rather than through
        this client, so it needs the token itself.
        """
        return self._access_token

    def _auth_headers(self, url: str) -> dict[str, str]:
        """Authorization for ``url``, refusing anywhere but Prusa's hosts."""
        if not _is_trusted_url(url):
            raise PrusaConnectAPIError(
                f"Refusing to send the access token to {url!r}"
            )
        return {"Authorization": f"Bearer {self._access_token}"}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
        envelope: str | None = None,
        retry_on_401: bool = True,
    ) -> Any:
        """Make an authenticated API request.

        Refreshes the token once on 401 and retries. When ``envelope`` is set,
        the matching key is unwrapped from the response body. ``path`` is
        relative to the app API unless it is a full URL.
        """
        url = path if "://" in path else f"{API_BASE_URL}{API_PREFIX}{path}"
        headers = self._auth_headers(url)

        async with self._session.request(
            method,
            url,
            headers=headers,
            json=json,
            params=params,
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            if resp.status == 401 and retry_on_401:
                await self._refresh_token_and_persist()
                return await self._request(
                    method,
                    path,
                    json=json,
                    params=params,
                    envelope=envelope,
                    retry_on_401=False,
                )

            if resp.status == 401:
                raise ConfigEntryAuthFailed(
                    "Authentication failed after token refresh"
                )

            if resp.status == 204:
                return None

            resp.raise_for_status()
            result = await resp.json()

            if envelope and isinstance(result, dict):
                return result.get(envelope) or []

            return result

    async def get_bytes(self, path: str) -> bytes | None:
        """Fetch a binary asset (file preview, camera snapshot) with auth.

        ``path`` is a full URL, or a site-relative path that already includes
        the /app prefix, such as the ``preview_url`` on a job's file.
        """
        url = path if path.startswith("http") else f"{API_BASE_URL}{path}"

        for attempt in (1, 2):
            headers = self._auth_headers(url)
            async with self._session.get(
                url, headers=headers, timeout=REQUEST_TIMEOUT
            ) as resp:
                if resp.status == 401 and attempt == 1:
                    await self._refresh_token_and_persist()
                    continue
                if resp.status != 200:
                    return None
                return await resp.read()

        return None

    async def _refresh_token_and_persist(self) -> None:
        """Refresh the access token and persist the new tokens."""
        async with self._refresh_lock:
            try:
                tokens = await refresh_access_token(
                    self._session, self._refresh_token
                )
                self._access_token = tokens["access_token"]
                self._refresh_token = tokens["refresh_token"]

                if self._token_update_callback:
                    await self._token_update_callback(tokens)
            except AuthenticationError as err:
                raise ConfigEntryAuthFailed(
                    "Token refresh failed — re-authentication required"
                ) from err

    # --- Printers ---

    async def get_printers(self) -> list[dict]:
        """Get all printers visible to the account."""
        return await self._request("GET", "/printers", envelope="printers")

    async def get_printer(self, uuid: str) -> dict:
        """Get the full detail document for a printer."""
        return await self._request("GET", f"/printers/{uuid}")

    async def get_telemetry(self, uuid: str) -> dict:
        """Get recent telemetry series for a printer."""
        return await self._request("GET", f"/printers/{uuid}/telemetry")

    async def get_supported_commands(self, uuid: str) -> list[dict]:
        """Get the commands this printer accepts and the states allowing them."""
        return await self._request(
            "GET", f"/printers/{uuid}/supported-commands", envelope="commands"
        )

    # --- Commands ---

    async def send_command(self, uuid: str, command: str, **kwargs: Any) -> Any:
        """Send a command to a printer.

        Connect takes the command name plus a ``kwargs`` object holding the
        arguments declared by supported-commands.
        """
        return await self._request(
            "POST",
            f"/printers/{uuid}/commands",
            json={"command": command, "kwargs": kwargs},
        )

    async def pause_print(self, uuid: str) -> None:
        """Pause the current print."""
        await self.send_command(uuid, CMD_PAUSE)

    async def resume_print(self, uuid: str) -> None:
        """Resume a paused print."""
        await self.send_command(uuid, CMD_RESUME)

    async def stop_print(self, uuid: str) -> None:
        """Stop the current print."""
        await self.send_command(uuid, CMD_STOP)

    async def set_ready(self, uuid: str) -> None:
        """Mark the printer as ready."""
        await self.send_command(uuid, CMD_SET_READY)

    async def set_unready(self, uuid: str) -> None:
        """Cancel the ready state."""
        await self.send_command(uuid, CMD_CANCEL_READY)

    async def start_print(
        self, uuid: str, path: str, tool_mapping: dict | None = None
    ) -> None:
        """Start printing a file already available to the printer."""
        kwargs: dict[str, Any] = {"path": path}
        if tool_mapping is not None:
            kwargs["tool_mapping"] = tool_mapping
        await self.send_command(uuid, CMD_START_PRINT, **kwargs)

    async def respond_to_dialog(
        self, uuid: str, dialog_id: int, button: str
    ) -> None:
        """Respond to a dialog shown on the printer."""
        await self.send_command(
            uuid, CMD_DIALOG_ACTION, dialog_id=dialog_id, button=button
        )

    async def get_pending_commands(self, uuid: str) -> list[dict]:
        """Get commands queued for a printer."""
        return await self._request(
            "GET", f"/printers/{uuid}/commands", envelope="commands"
        )

    # --- Jobs ---

    async def get_jobs(self, **params: Any) -> list[dict]:
        """Get jobs across all printers."""
        return await self._request(
            "GET", "/jobs", params=params or None, envelope="jobs"
        )

    async def get_printer_jobs(self, uuid: str) -> list[dict]:
        """Get jobs for a single printer."""
        return await self._request(
            "GET", f"/printers/{uuid}/jobs", envelope="jobs"
        )

    async def get_queue(self, uuid: str) -> list[dict]:
        """Get the planned job queue for a printer."""
        return await self._request(
            "GET", f"/printers/{uuid}/queue", envelope="planned_jobs"
        )

    # --- Files ---

    async def get_printer_files(self, uuid: str) -> list[dict]:
        """Get files available on the printer."""
        return await self._request(
            "GET", f"/printers/{uuid}/files", envelope="files"
        )

    # --- Cameras ---

    async def get_printer_cameras(self, uuid: str) -> list[dict]:
        """Get the registered cameras attached to a printer.

        A camera that was added but never registered has no name, features or
        snapshot, so it is left out.

        Raises rather than returning a partial list: migrating entity ids
        depends on knowing every camera a printer has.
        """
        url = (await self.get_environment())["GRAPHQL_API_URL"]
        cameras: list[dict] = []
        after: str | None = None

        while True:
            payload = await self._request(
                "POST",
                url,
                json={
                    "query": CAMERAS_QUERY,
                    "variables": {"printerUuid": uuid, "after": after},
                },
            )
            connection = _camera_connection(payload)
            cameras.extend(
                edge["node"]
                for edge in connection["edges"]
                if edge["node"].get("registeredAt") is not None
            )

            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                return cameras
            if not page["endCursor"] or page["endCursor"] == after:
                raise PrusaConnectAPIError("Camera list pagination did not advance")
            after = page["endCursor"]

    async def get_camera_snapshot(self, snapshot_url: str | None) -> bytes | None:
        """Get a camera's most recent snapshot, as JPEG bytes.

        ``snapshot_url`` is the ``lastSnapshotUrl`` from the camera list. None
        when the camera has no image.
        """
        if not snapshot_url:
            return None
        return await self.get_bytes(snapshot_url)

    async def get_environment(self) -> dict[str, str]:
        """Read Connect's runtime configuration.

        The camera hosts are published here rather than being fixed, so reading
        them keeps us pointed at whatever Prusa currently deploy. Falls back to
        the known defaults if the document cannot be read or parsed.
        """
        env: dict[str, str] = {}
        try:
            async with self._session.get(
                ENVIRONMENT_URL, timeout=REQUEST_TIMEOUT
            ) as resp:
                resp.raise_for_status()
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Could not read environment.js, using defaults: %s", err)
            return dict(ENVIRONMENT_DEFAULTS)

        for line in text.splitlines():
            if not line.startswith("window.") or "=" not in line:
                continue
            key, _, value = line[len("window.") :].partition("=")
            env[key.strip()] = value.strip().rstrip(";").strip().strip("'\"")

        # These hosts are sent the access token, so one outside Prusa's domain
        # falls back to the default. The signalling server is a bare host.
        for key in ENVIRONMENT_DEFAULTS:
            value = env.get(key)
            if value and not _is_trusted_url(
                value if "://" in value else f"https://{value}"
            ):
                _LOGGER.warning("Ignoring unexpected %s from Connect: %r", key, value)
                del env[key]

        return {**ENVIRONMENT_DEFAULTS, **{k: v for k, v in env.items() if v}}

    async def get_webrtc_config(self, url: str) -> dict:
        """Fetch ICE servers for a camera WebRTC session.

        Raises ``ConfigEntryAuthFailed`` when the response contains no TURN
        server. That is not a transient error: the camera service only issues
        TURN credentials for tokens carrying a ``connect_id`` claim, which
        requires the ``connect`` OAuth scope. Tokens minted before that scope
        was requested authenticate perfectly well for every other endpoint, so
        without this check the camera would simply never connect and give no
        clue why.
        """
        headers = self._auth_headers(url)

        for attempt in (1, 2):
            async with self._session.get(
                url, headers=headers, timeout=REQUEST_TIMEOUT
            ) as resp:
                if resp.status == 401 and attempt == 1:
                    await self._refresh_token_and_persist()
                    headers = self._auth_headers(url)
                    continue
                resp.raise_for_status()
                payload = await resp.json()
                break
        else:  # pragma: no cover - loop always breaks or raises
            raise ConfigEntryAuthFailed("Could not fetch WebRTC configuration")

        config = payload.get("configuration", payload)
        servers = config.get("iceServers") or []

        if not has_turn_server(servers):
            raise ConfigEntryAuthFailed(
                "Prusa Connect returned no TURN server for this account. The "
                "stored token predates the 'connect' OAuth scope; please "
                "reauthenticate to enable camera streaming."
            )

        return {
            "ice_servers": trim_ice_servers(servers),
            "policy": config.get("iceTransportPolicy"),
            "ttl": int(payload.get("ttl") or 0),
        }

    # --- Notifications / events ---

    async def get_notifications(self, **params: Any) -> list[dict]:
        """Get account notifications."""
        return await self._request(
            "GET", "/notifications", params=params or None, envelope="notifications"
        )

    async def get_events(self, uuid: str) -> list[dict]:
        """Get recent events for a printer."""
        return await self._request(
            "GET", f"/printers/{uuid}/events", envelope="events"
        )


def camera_snapshot_url(camera: dict) -> str | None:
    """Where a listed camera's latest snapshot is served."""
    return (camera.get("snapshots") or {}).get("lastSnapshotUrl")


def _camera_connection(payload: Any) -> dict:
    """Unwrap a camera list response, raising on any reported failure.

    GraphQL reports errors in the body, usually with HTTP 200.
    """
    if isinstance(payload, dict) and payload.get("errors"):
        messages = "; ".join(
            str(error.get("message") if isinstance(error, dict) else error)
            for error in payload["errors"]
        )
        raise PrusaConnectAPIError(f"GraphQL error: {messages}")

    try:
        connection = payload["data"]["camera"]["camerasConnection"]
        kind = connection["__typename"]
    except (KeyError, TypeError) as err:
        raise PrusaConnectAPIError("Unexpected camera list response") from err

    if kind != "CameraConnection":
        raise PrusaConnectAPIError(
            f"{kind}: {connection.get('errorCode')} {connection.get('message')}"
        )
    return connection
