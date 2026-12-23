"""Camera entity behaviour: capability gating and WebRTC session lifecycle.

The lifecycle matters more than it looks. A session holds a WebRTC connection
open through Prusa's TURN relay, so one that outlives its viewer keeps
consuming somebody else's bandwidth. Every exit path — success, failure, the
viewer leaving, the entity being removed — has to close it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.camera import CameraEntityFeature, WebRTCAnswer
from homeassistant.exceptions import HomeAssistantError
from homeassistant.requirements import RequirementsNotFound

from custom_components.prusa_connect import camera as camera_platform
from custom_components.prusa_connect.camera import PrusaConnectCamera
from custom_components.prusa_connect.signaling import SignalingError

CAMERA_UUID = "00000000-0000-4000-8000-00000000ca01"
SNAPSHOT_URL = f"https://camera-service-snapshots.prusa3d.com/v1/snapshot/{CAMERA_UUID}"
CAMERA = {
    "id": CAMERA_UUID,
    "snapshots": {"lastSnapshotUrl": SNAPSHOT_URL},
    "name": "Buddy3D Camera",
    "token": "CAMERATOKEN000000000",
    "features": ["GetSnapshot", "VideoStream", "WebRtc"],
}
CAMERA_NO_WEBRTC = {
    "id": "00000000-0000-4000-8000-00000000ca02",
    "name": "Old Camera",
    "token": "CAMERATOKEN000000001",
    "features": ["GetSnapshot"],
}
PRINTER_UUID = "00000000-0000-4000-8000-0000000000a1"


class _Api:
    """Minimal stand-in for the API client."""

    access_token = "ACCESS"

    def __init__(self, snapshot: bytes | None = b"jpeg") -> None:
        self._snapshot = snapshot
        self.environment_calls = 0

    async def get_camera_snapshot(self, snapshot_url):  # noqa: ANN001, ANN201
        self.last_snapshot_url = snapshot_url
        return self._snapshot

    async def get_environment(self):  # noqa: ANN201
        self.environment_calls += 1
        return {
            "CAMERA_SIGNALING_SERVER": "signal.example.com",
            "CAMERA_WEBRTC_CONFIG_URL": "https://cfg.example.com/v1/x",
        }


class _Session:
    """Records what the entity does with a stream session."""

    instances: list["_Session"] = []

    def __init__(self, *_args, on_closed=None, **_kwargs) -> None:  # noqa: ANN001
        self.started_with: str | None = None
        self.closed = False
        self.candidates: list[tuple[str, str | None]] = []
        self.error: Exception | None = None
        self.on_closed = on_closed
        _Session.instances.append(self)

    async def start(self, offer_sdp: str) -> str:
        self.started_with = offer_sdp
        if self.error is not None:
            raise self.error
        return "v=0\r\nANSWER\r\n"

    async def add_viewer_candidate(self, candidate: str, mid) -> None:  # noqa: ANN001
        self.candidates.append((candidate, mid))

    async def close(self) -> None:
        self.closed = True


class _Hass:
    """Just enough HomeAssistant to schedule the teardown task."""

    def __init__(self) -> None:
        self.tasks: list = []

    def async_create_task(self, coro):  # noqa: ANN001, ANN201
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


@pytest.fixture(autouse=True)
def _fresh_sessions(monkeypatch: pytest.MonkeyPatch):
    """Substitute the stream session and reset the recorder."""
    _Session.instances = []
    monkeypatch.setattr(
        "custom_components.prusa_connect.camera.CameraStreamSession", _Session
    )
    return _Session


ENTRY_ID = "entry-1"


class _Registry:
    """The parts of HA's entity registry the migration touches."""

    def __init__(self, *entries: SimpleNamespace) -> None:
        self.entries = {e.entity_id: e for e in entries}
        self.updates = 0

    def async_get_entity_id(self, domain, platform, unique_id):  # noqa: ANN001, ANN201
        for entry in self.entries.values():
            if (entry.domain, entry.platform, entry.unique_id) == (
                domain,
                platform,
                unique_id,
            ):
                return entry.entity_id
        return None

    def async_update_entity(self, entity_id, *, new_unique_id):  # noqa: ANN001, ANN201
        entry = self.entries[entity_id]
        if self.async_get_entity_id(entry.domain, entry.platform, new_unique_id):
            raise ValueError("already in use")
        entry.unique_id = new_unique_id
        self.updates += 1


class _Coordinator:
    """A printer coordinator holding one online printer."""

    def __init__(self, connect_state: str = "PRINTING") -> None:
        self.last_update_success = True
        self.data = {
            PRINTER_UUID: {
                "name": "Core One",
                "printer_state": "PRINTING",
                "connect_state": connect_state,
            }
        }


def make_camera(
    camera: dict = CAMERA,
    api: _Api | None = None,
    coordinator: _Coordinator | None = None,
) -> PrusaConnectCamera:
    """Build an entity with its Home Assistant wiring stubbed out."""
    entity = PrusaConnectCamera(
        coordinator or _Coordinator(), api or _Api(), PRINTER_UUID, camera
    )
    entity.hass = _Hass()
    entity.async_write_ha_state = lambda: entity.state_writes.append(entity.is_streaming)
    entity.state_writes = []
    return entity


class TestCapabilities:
    """What the entity claims it can do."""

    def test_streaming_camera_advertises_stream_feature(self) -> None:
        entity = make_camera()
        assert entity.supported_features == CameraEntityFeature.STREAM

    def test_idle_until_someone_watches(self) -> None:
        """`supported_features` says it can stream; `is_streaming` says it is.

        Reporting "streaming" while nobody is watching makes the state useless
        for automations and misrepresents what the camera is doing.
        """
        assert make_camera().is_streaming is False

    def test_camera_without_webrtc_does_not_advertise_streaming(self) -> None:
        """Only some cameras can stream; the rest stay snapshot-only."""
        entity = make_camera(CAMERA_NO_WEBRTC)
        assert not getattr(entity, "_attr_supported_features", 0)
        assert entity.is_streaming is False

    def test_camera_without_a_token_cannot_stream(self) -> None:
        """The token authenticates signalling; without it streaming is impossible."""
        entity = make_camera({**CAMERA, "token": None})
        assert entity.is_streaming is False

    def test_unique_id_is_stable(self) -> None:
        assert make_camera().unique_id == f"{PRINTER_UUID}_camera_{CAMERA_UUID}"


class TestAvailability:
    """A camera that cannot take a picture must not look ready.

    The camera is its own device on its own wifi. It was dead for days —
    Connect answering 404 to every snapshot, signalling ignored — while this
    entity reported "idle", which reads as ready to use.
    """

    @pytest.mark.asyncio
    async def test_available_while_snapshots_work(self) -> None:
        entity = make_camera()
        await entity.async_camera_image()
        assert entity.available is True

    @pytest.mark.asyncio
    async def test_one_miss_is_not_enough(self) -> None:
        """The camera uploads every 30s, so a single miss can be timing."""
        entity = make_camera(api=_Api(snapshot=None))
        await entity.async_camera_image()
        assert entity.available is True

    @pytest.mark.asyncio
    async def test_repeated_misses_mark_it_unavailable(self) -> None:
        entity = make_camera(api=_Api(snapshot=None))
        for _ in range(3):
            await entity.async_camera_image()
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_it_recovers_when_the_camera_returns(self) -> None:
        api = _Api(snapshot=None)
        entity = make_camera(api=api)
        for _ in range(3):
            await entity.async_camera_image()
        assert entity.available is False

        api._snapshot = b"jpeg"
        await entity.async_camera_image()
        assert entity.available is True

    @pytest.mark.asyncio
    async def test_an_offline_printer_takes_its_camera_with_it(self) -> None:
        """Connect reports the link separately from the print state."""
        entity = make_camera(coordinator=_Coordinator(connect_state="OFFLINE"))
        await entity.async_camera_image()
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_the_run_must_be_consecutive(self) -> None:
        api = _Api(snapshot=None)
        entity = make_camera(api=api)
        await entity.async_camera_image()
        await entity.async_camera_image()

        api._snapshot = b"jpeg"
        await entity.async_camera_image()
        api._snapshot = None
        await entity.async_camera_image()

        assert entity.available is True, "the run was broken by a good frame"


class TestSnapshots:
    """The snapshot path, which every camera supports."""

    @pytest.mark.asyncio
    async def test_snapshot_comes_from_the_api(self) -> None:
        api = _Api(b"image-bytes")
        entity = make_camera(api=api)
        assert await entity.async_camera_image() == b"image-bytes"
        assert api.last_snapshot_url == SNAPSHOT_URL

    @pytest.mark.asyncio
    async def test_camera_without_snapshots_still_loads(self) -> None:
        api = _Api(None)
        entity = make_camera({**CAMERA, "snapshots": None}, api=api)
        assert await entity.async_camera_image() is None
        assert api.last_snapshot_url is None


class TestWebRTCOffer:
    """Answering a viewer."""

    @pytest.mark.asyncio
    async def test_answers_the_viewer(self) -> None:
        entity = make_camera()
        sent = []
        await entity.async_handle_async_webrtc_offer("v=0\r\nOFFER\r\n", "s1", sent.append)

        assert sent == [WebRTCAnswer("v=0\r\nANSWER\r\n")]
        assert _Session.instances[0].started_with == "v=0\r\nOFFER\r\n"

    @pytest.mark.asyncio
    async def test_rejects_cameras_that_cannot_stream(self) -> None:
        entity = make_camera(CAMERA_NO_WEBRTC)
        with pytest.raises(HomeAssistantError, match="does not support"):
            await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        assert not _Session.instances

    @pytest.mark.asyncio
    async def test_environment_is_read_once_per_entity(self) -> None:
        """The runtime config is stable; refetching it per viewer is waste."""
        api = _Api()
        entity = make_camera(api=api)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)
        assert api.environment_calls == 1

    @pytest.mark.asyncio
    async def test_failed_session_is_closed_and_forgotten(self) -> None:
        """A session that never started must not linger holding a TURN allocation."""
        entity = make_camera()

        original_init = _Session.__init__

        def failing_init(self, *args, **kwargs) -> None:
            original_init(self, *args, **kwargs)
            self.error = SignalingError("camera offline")

        _Session.__init__ = failing_init
        try:
            with pytest.raises(HomeAssistantError, match="Could not start"):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s1", lambda _m: None
                )
        finally:
            _Session.__init__ = original_init

        assert _Session.instances[0].closed is True
        assert entity._sessions == {}

    @pytest.mark.asyncio
    async def test_unexpected_errors_are_also_cleaned_up(self) -> None:
        entity = make_camera()

        original_init = _Session.__init__

        def failing_init(self, *args, **kwargs) -> None:
            original_init(self, *args, **kwargs)
            self.error = RuntimeError("boom")

        _Session.__init__ = failing_init
        try:
            with pytest.raises(HomeAssistantError):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s1", lambda _m: None
                )
        finally:
            _Session.__init__ = original_init

        assert _Session.instances[0].closed is True


class TestSessionLifecycle:
    """Sessions must not outlive their viewer."""

    @pytest.mark.asyncio
    async def test_candidates_reach_the_right_session(self) -> None:
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)

        candidate = type("C", (), {"candidate": "candidate:1 1 UDP", "sdp_mid": "0"})()
        await entity.async_on_webrtc_candidate("s2", candidate)

        assert _Session.instances[0].candidates == []
        assert _Session.instances[1].candidates == [("candidate:1 1 UDP", "0")]

    @pytest.mark.asyncio
    async def test_candidate_for_unknown_session_is_ignored(self) -> None:
        """Candidates can arrive after teardown; that must not raise."""
        entity = make_camera()
        candidate = type("C", (), {"candidate": "candidate:1", "sdp_mid": "0"})()
        await entity.async_on_webrtc_candidate("never-existed", candidate)

    @pytest.mark.asyncio
    async def test_closing_a_session_releases_it(self) -> None:
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)

        entity.close_webrtc_session("s1")
        await asyncio.gather(*entity.hass.tasks)

        assert _Session.instances[0].closed is True
        assert entity._sessions == {}

    @pytest.mark.asyncio
    async def test_closing_an_unknown_session_is_harmless(self) -> None:
        make_camera().close_webrtc_session("never-existed")

    @pytest.mark.asyncio
    async def test_removal_closes_every_open_session(self) -> None:
        """Reloading the integration must not strand live connections."""
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)

        await entity.async_will_remove_from_hass()

        assert all(session.closed for session in _Session.instances)
        assert entity._sessions == {}


class TestFailureCooldown:
    """The frontend retries a failed offer within seconds, and cannot win.

    Every attempt reserves a slot on Prusa's TURN server at both ends, and the
    camera holds its slot for ten minutes whether or not the stream worked. So
    an immediate retry removes exactly what the next attempt needs — measured
    on the live camera as attempts alternating between "we have the relay, the
    camera has none" and the reverse.
    """

    def _failing(self):
        original = _Session.__init__

        def failing_init(self, *args, **kwargs) -> None:
            original(self, *args, **kwargs)
            self.error = SignalingError("camera offline")

        return original, failing_init

    @pytest.mark.asyncio
    async def test_an_immediate_retry_is_refused(self) -> None:
        entity = make_camera()
        original, failing = self._failing()
        _Session.__init__ = failing
        try:
            with pytest.raises(HomeAssistantError):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s1", lambda _m: None
                )
            with pytest.raises(HomeAssistantError, match="Wait"):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s2", lambda _m: None
                )
        finally:
            _Session.__init__ = original

        assert len(_Session.instances) == 1, "the retry opened a second session"

    @pytest.mark.asyncio
    async def test_the_refusal_says_how_long_to_wait(self) -> None:
        entity = make_camera()
        original, failing = self._failing()
        _Session.__init__ = failing
        try:
            with pytest.raises(HomeAssistantError):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s1", lambda _m: None
                )
            with pytest.raises(HomeAssistantError) as caught:
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s2", lambda _m: None
                )
        finally:
            _Session.__init__ = original
        assert "seconds" in str(caught.value)

    @pytest.mark.asyncio
    async def test_the_cooldown_expires(self, monkeypatch) -> None:
        entity = make_camera()
        original, failing = self._failing()
        _Session.__init__ = failing
        try:
            with pytest.raises(HomeAssistantError):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s1", lambda _m: None
                )
        finally:
            _Session.__init__ = original

        entity._failed_at -= 999
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)
        assert entity.is_streaming is True

    @pytest.mark.asyncio
    async def test_a_success_clears_it(self) -> None:
        """A working stream proves the pool was fine, whatever happened before."""
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        assert entity._async_cooldown_remaining() is None

    @pytest.mark.asyncio
    async def test_nothing_is_refused_before_a_failure(self) -> None:
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)
        assert len(_Session.instances) == 2


class TestStreamingState:
    """The entity state must track real viewers, not mere capability."""

    @pytest.mark.asyncio
    async def test_becomes_streaming_only_once_a_viewer_connects(self) -> None:
        entity = make_camera()
        assert entity.is_streaming is False

        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        assert entity.is_streaming is True
        assert entity.state_writes == [True]

    @pytest.mark.asyncio
    async def test_returns_to_idle_when_the_last_viewer_leaves(self) -> None:
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)

        entity.close_webrtc_session("s1")
        assert entity.is_streaming is True, "one viewer remains"

        entity.close_webrtc_session("s2")
        assert entity.is_streaming is False
        await asyncio.gather(*entity.hass.tasks)

    @pytest.mark.asyncio
    async def test_a_session_that_dies_stops_counting_as_a_viewer(self) -> None:
        """A stream can drop without the viewer ever closing it.

        Leaving it in the table would strand the camera in "streaming" and, far
        worse, hold its relay allocation until the entity is reloaded.
        """
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        assert entity.is_streaming is True

        _Session.instances[-1].on_closed()

        assert entity.is_streaming is False
        assert entity.state_writes == [True, False]

    @pytest.mark.asyncio
    async def test_a_session_dying_twice_is_harmless(self) -> None:
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)

        _Session.instances[-1].on_closed()
        _Session.instances[-1].on_closed()

        assert entity.is_streaming is False
        assert entity.state_writes == [True, False], "no second write"

    @pytest.mark.asyncio
    async def test_state_is_written_only_when_it_changes(self) -> None:
        """A write per viewer would churn the state machine for no reason."""
        entity = make_camera()
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        await entity.async_handle_async_webrtc_offer("v=0\r\n", "s2", lambda _m: None)
        assert entity.state_writes == [True]

    @pytest.mark.asyncio
    async def test_failed_session_leaves_the_camera_idle(self) -> None:
        entity = make_camera()
        original_init = _Session.__init__

        def failing_init(self, *args, **kwargs) -> None:
            original_init(self, *args, **kwargs)
            self.error = SignalingError("camera offline")

        _Session.__init__ = failing_init
        try:
            with pytest.raises(HomeAssistantError):
                await entity.async_handle_async_webrtc_offer(
                    "v=0\r\n", "s1", lambda _m: None
                )
        finally:
            _Session.__init__ = original_init

        assert entity.is_streaming is False
        assert entity.state_writes == []


class TestStreamingDependency:
    """aiortc is installed at setup; without it cameras serve snapshots only."""

    class _SetupHass(_Hass):
        """Records imports instead of performing them."""

        def __init__(self) -> None:
            super().__init__()
            self.imports: list[str] = []
            self.entity_registry = _Registry()

        async def async_add_import_executor_job(self, target, *args):  # noqa: ANN001, ANN201
            self.imports.append(args[0])
            return SimpleNamespace(CameraStreamSession=_Session)

    @staticmethod
    def _entry(cameras: list[dict]) -> SimpleNamespace:
        async def get_printer_cameras(_uuid):  # noqa: ANN001, ANN202
            return cameras

        api = _Api()
        api.get_printer_cameras = get_printer_cameras
        return SimpleNamespace(
            entry_id=ENTRY_ID,
            runtime_data=SimpleNamespace(
                printer_coordinator=_Coordinator(), api=api
            )
        )

    @staticmethod
    async def _setup(hass, entry) -> list[PrusaConnectCamera]:  # noqa: ANN001
        added: list[PrusaConnectCamera] = []
        await camera_platform.async_setup_entry(
            hass, entry, lambda entities: added.extend(entities)
        )
        return added

    @pytest.fixture
    def requirements(self, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        """Record install requests; aiortc starts out not loaded."""
        requested: list[list[str]] = []

        async def process(_hass, _name, reqs) -> None:  # noqa: ANN001
            requested.append(reqs)

        monkeypatch.setattr(camera_platform, "async_process_requirements", process)
        monkeypatch.setattr(camera_platform, "CameraStreamSession", None)
        return requested

    def test_aiortc_is_not_a_manifest_requirement(self) -> None:
        """A manifest requirement that cannot resolve fails the whole entry."""
        manifest = json.loads(
            (Path(camera_platform.__file__).parent / "manifest.json").read_text()
        )
        assert not any(r.startswith("aiortc") for r in manifest["requirements"])

    @pytest.mark.asyncio
    async def test_installs_and_streams_when_aiortc_resolves(self, requirements) -> None:
        hass = self._SetupHass()
        [entity] = await self._setup(hass, self._entry([CAMERA]))

        assert requirements == [["aiortc>=1.15.0"]]
        assert hass.imports == ["custom_components.prusa_connect.webrtc_session"]
        assert entity.supported_features == CameraEntityFeature.STREAM
        assert camera_platform.CameraStreamSession is _Session

    @pytest.mark.asyncio
    async def test_falls_back_to_snapshots_when_aiortc_cannot_install(
        self, monkeypatch, caplog
    ) -> None:
        async def unresolvable(_hass, name, reqs) -> None:  # noqa: ANN001
            raise RequirementsNotFound(name, reqs)

        monkeypatch.setattr(camera_platform, "async_process_requirements", unresolvable)
        monkeypatch.setattr(camera_platform, "CameraStreamSession", None)
        hass = self._SetupHass()

        with caplog.at_level(logging.WARNING):
            [entity] = await self._setup(hass, self._entry([CAMERA]))

        assert hass.imports == []
        assert not getattr(entity, "_attr_supported_features", 0)
        assert await entity.async_camera_image() == b"jpeg"
        with pytest.raises(HomeAssistantError, match="does not support"):
            await entity.async_handle_async_webrtc_offer("v=0\r\n", "s1", lambda _m: None)
        assert "live camera video is disabled" in caplog.text

    @pytest.mark.asyncio
    async def test_snapshot_only_cameras_never_install_it(self, requirements) -> None:
        hass = self._SetupHass()
        [entity] = await self._setup(hass, self._entry([CAMERA_NO_WEBRTC]))

        assert requirements == []
        assert hass.imports == []
        assert entity.unique_id == f"{PRINTER_UUID}_camera_{CAMERA_NO_WEBRTC['id']}"

    @pytest.mark.asyncio
    async def test_loaded_once_per_process(self, requirements) -> None:
        """A second entry, or a reload, reuses what the first one loaded."""
        hass = self._SetupHass()
        await self._setup(hass, self._entry([CAMERA]))
        await self._setup(hass, self._entry([CAMERA]))

        assert len(requirements) == 1
        assert len(hass.imports) == 1

    def test_unavailable_stack_overrides_what_the_camera_advertises(self) -> None:
        entity = PrusaConnectCamera(
            _Coordinator(), _Api(), PRINTER_UUID, CAMERA, streaming_available=False
        )
        assert not getattr(entity, "_attr_supported_features", 0)


def _registered(entity_id: str, old_id: str, name: str | None, **overrides):
    """A registry entry as 0.2.x left it."""
    return SimpleNamespace(
        **{
            "entity_id": entity_id,
            "domain": "camera",
            "platform": "prusa_connect",
            "config_entry_id": ENTRY_ID,
            "unique_id": f"{PRINTER_UUID}_camera_{old_id}",
            "original_name": name,
            **overrides,
        }
    )


class TestUniqueIdMigration:
    """Camera ids changed from numbers to UUIDs; entities must survive that."""

    NEW_UNIQUE_ID = f"{PRINTER_UUID}_camera_{CAMERA_UUID}"

    @staticmethod
    async def _setup(registry: _Registry, *cameras: dict) -> None:
        hass = TestStreamingDependency._SetupHass()
        hass.entity_registry = registry
        entry = TestStreamingDependency._entry(list(cameras))
        await TestStreamingDependency._setup(hass, entry)

    @pytest.mark.asyncio
    async def test_a_single_match_keeps_its_entity_id(self) -> None:
        old = _registered("camera.buddy", "100001", "Buddy3D Camera")
        registry = _Registry(old)
        await self._setup(registry, CAMERA)
        assert registry.entries["camera.buddy"].unique_id == self.NEW_UNIQUE_ID

    @pytest.mark.asyncio
    async def test_running_again_changes_nothing(self) -> None:
        registry = _Registry(_registered("camera.buddy", "100001", "Buddy3D Camera"))
        await self._setup(registry, CAMERA)
        await self._setup(registry, CAMERA)
        assert registry.updates == 1

    @pytest.mark.asyncio
    async def test_an_id_already_registered_is_not_taken_over(self) -> None:
        old = _registered("camera.buddy", "100001", "Buddy3D Camera")
        new = _registered("camera.buddy_2", CAMERA_UUID, "Buddy3D Camera")
        registry = _Registry(old, new)
        await self._setup(registry, CAMERA)
        assert registry.updates == 0

    @pytest.mark.asyncio
    async def test_two_old_entities_with_the_name_are_left_alone(self, caplog) -> None:
        registry = _Registry(
            _registered("camera.one", "100001", "Buddy3D Camera"),
            _registered("camera.two", "100002", "Buddy3D Camera"),
        )
        await self._setup(registry, CAMERA)
        assert registry.updates == 0
        assert "camera.one" in caplog.text and "camera.two" in caplog.text

    @pytest.mark.asyncio
    async def test_two_cameras_with_the_name_are_left_alone(self) -> None:
        registry = _Registry(_registered("camera.buddy", "100001", "Buddy3D Camera"))
        await self._setup(registry, CAMERA, {**CAMERA, "id": "another"})
        assert registry.updates == 0

    @pytest.mark.asyncio
    async def test_an_unnamed_camera_does_not_match_the_fallback_name(self) -> None:
        """Entities of unnamed cameras are called "Camera", which identifies none."""
        registry = _Registry(_registered("camera.core_one_camera", "100002", "Camera"))
        await self._setup(registry, {**CAMERA, "name": None})
        assert registry.updates == 0

    @pytest.mark.asyncio
    async def test_unmatched_entities_are_kept_and_reported(self, caplog) -> None:
        registry = _Registry(
            _registered("camera.buddy", "100001", "Buddy3D Camera"),
            _registered("camera.core_one_camera", "100002", "Camera"),
        )
        with caplog.at_level(logging.INFO):
            await self._setup(registry, CAMERA)
        orphan = registry.entries["camera.core_one_camera"]
        assert orphan.unique_id == f"{PRINTER_UUID}_camera_100002"
        assert "camera.core_one_camera" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "overrides",
        [
            {"domain": "sensor"},
            {"config_entry_id": "another-entry"},
            {"unique_id": "another-printer_camera_100001"},
        ],
        ids=["domain", "config-entry", "printer"],
    )
    async def test_only_this_printers_cameras_are_considered(self, overrides) -> None:
        registry = _Registry(
            _registered("camera.buddy", "100001", "Buddy3D Camera", **overrides)
        )
        await self._setup(registry, CAMERA)
        assert registry.updates == 0

    @pytest.mark.asyncio
    async def test_a_failed_migration_does_not_register_a_new_entity(
        self, monkeypatch
    ) -> None:
        """That would take the new id, and the old entity could never have it."""
        registry = _Registry(_registered("camera.buddy", "100001", "Buddy3D Camera"))

        def refuse(*_args, **_kwargs):
            raise ValueError("already in use")

        monkeypatch.setattr(registry, "async_update_entity", refuse)
        hass = TestStreamingDependency._SetupHass()
        hass.entity_registry = registry
        entry = TestStreamingDependency._entry([CAMERA])
        assert await TestStreamingDependency._setup(hass, entry) == []
