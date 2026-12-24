"""Setup of the timelapse recorder from the camera list."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

import custom_components.prusa_connect as integration

PRINTER = "00000000-0000-4000-8000-0000000000a1"
URL = "https://camera-service-snapshots.prusa3d.com/v1/snapshot/"


class _Recorder:
    def __init__(self, _hass, _api, _printers, cameras, _jobs) -> None:  # noqa: ANN001
        self.cameras = cameras

    def async_start(self) -> None:
        """Nothing to schedule."""


async def _setup(monkeypatch, listing):  # noqa: ANN001, ANN202
    async def get_printer_cameras(_uuid):  # noqa: ANN001, ANN202
        if isinstance(listing, Exception):
            raise listing
        return listing

    monkeypatch.setattr(integration, "TimelapseRecorder", _Recorder)
    return await integration._async_setup_timelapse(
        None,
        SimpleNamespace(get_printer_cameras=get_printer_cameras),
        SimpleNamespace(data={PRINTER: {}}),
        None,
    )


@pytest.mark.asyncio
async def test_timelapse_uses_the_first_camera_with_snapshots(monkeypatch) -> None:
    recorder = await _setup(
        monkeypatch,
        [
            {"id": "a", "snapshots": None},
            {"id": "b", "snapshots": {"lastSnapshotUrl": f"{URL}b"}},
            {"id": "c", "snapshots": {"lastSnapshotUrl": f"{URL}c"}},
        ],
    )
    assert recorder.cameras == {PRINTER: f"{URL}b"}


@pytest.mark.asyncio
async def test_a_failed_listing_does_not_break_setup(monkeypatch, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        assert await _setup(monkeypatch, RuntimeError("boom")) is None
    assert "Could not list cameras" in caplog.text
