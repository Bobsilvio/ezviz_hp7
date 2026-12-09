"""Regression tests for live_camera.py. Run with python -m unittest discover -s tests."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


def _load_camera():
    """Isolate HA imports so the tests need only Python 3.11+."""
    path = Path(__file__).resolve().parents[1] / "custom_components/ezviz_hp7/live_camera.py"
    spec = importlib.util.spec_from_file_location("_hp7_test.live_camera", path)
    module = importlib.util.module_from_spec(spec)
    imports = {name: MagicMock() for name in (
        "homeassistant.components.camera", "homeassistant.config_entries",
        "homeassistant.core", "homeassistant.helpers.entity",
        "homeassistant.helpers.entity_platform", "_hp7_test._pes",
        "_hp7_test.const", "_hp7_test.pylocalapi.cloud_stream",
    )}
    imports["homeassistant.components.camera"].Camera = object
    with patch.dict(sys.modules, imports):
        spec.loader.exec_module(module)
    return module


live = _load_camera()


class FFmpegSessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.relay = live.Hp7StreamRelay(api=MagicMock(), serial="test")
        self.relay._port = 1234
        self.camera = live.Hp7LiveCamera("test", "test", self.relay)
        self.started = asyncio.Event()
        self.children = []
        self.program = "import time; time.sleep(60)"
        real_spawn = asyncio.create_subprocess_exec

        async def spawn(*args, **kwargs):
            child = await real_spawn(sys.executable, "-c", self.program, **kwargs)
            self.children.append(child)
            self.started.set()
            return child

        self.enterContext(patch.object(asyncio, "create_subprocess_exec", spawn))

    async def asyncTearDown(self):
        # Also clean up when exercising the regression on an unpatched tree.
        for child in self.children:
            if child.returncode is None:
                child.kill()
            await child.wait()

    async def test_cancelled_snapshot_reaps_child(self):
        request = asyncio.create_task(self.camera.async_camera_image())
        await asyncio.wait_for(self.started.wait(), 3)
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertIsNotNone(self.children[0].returncode)

    async def test_snapshot_timeout_and_retry(self):
        with patch.object(live, "SNAPSHOT_TIMEOUT", 0.05):
            self.assertIsNone(await self.camera.async_camera_image())
        self.assertIsNotNone(self.children[0].returncode)
        self.program = "print('fresh')"
        self.assertEqual(await self.camera.async_camera_image(), b"fresh\n")

    async def test_one_cancelled_waiter_does_not_cancel_other_viewers(self):
        ready = asyncio.Event()
        release = asyncio.Event()

        async def capture():
            ready.set()
            await release.wait()
            return b"frame"

        with patch.object(self.camera, "_capture_snapshot", side_effect=capture) as grab:
            viewers = [asyncio.create_task(self.camera.async_camera_image()) for _ in range(24)]
            await asyncio.wait_for(ready.wait(), 3)
            viewers[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await viewers[0]
            release.set()
            self.assertEqual(await asyncio.gather(*viewers[1:]), [b"frame"] * 23)
            grab.assert_awaited_once()

    async def test_healthy_viewer_receives_output_before_eof(self):
        self.program = "print('video')"
        writer = await self._serve_viewer(AsyncMock())
        writer.write.assert_called_once_with(b"video\n")
        writer.transport.abort.assert_not_called()
        self.assertEqual(self.children[0].returncode, 0)

    async def test_stalled_viewer_releases_relay(self):
        self.program = "import time; print('video', flush=True); time.sleep(60)"
        writer = await self._serve_viewer(AsyncMock(side_effect=asyncio.Event().wait))
        writer.transport.abort.assert_called_once()
        self.assertIsNotNone(self.children[0].returncode)

    async def _serve_viewer(self, drain):
        self.relay.prewarm = AsyncMock()
        self.relay._shared_vtm = object()
        self.relay._arm_idle_timer = MagicMock()
        writer = MagicMock()
        writer.drain = drain
        writer.wait_closed = AsyncMock()
        with (
            patch.object(live, "CLIENT_WRITE_TIMEOUT", 0.05, create=True),
            patch.object(live, "_start_local_listener"),
            patch.object(live, "_free_local_port", return_value=1234),
            patch.object(live, "_sender_thread"),
        ):
            await asyncio.wait_for(self.relay._handle_client(asyncio.StreamReader(), writer), 3)
        writer.drain.assert_awaited_once()
        self.assertEqual(self.relay._active_clients, 0)
        self.assertFalse(self.relay._sub_v_qs)
        self.assertFalse(self.relay._sub_a_qs)
        self.assertFalse(self.relay._q_last_drain)
        return writer
