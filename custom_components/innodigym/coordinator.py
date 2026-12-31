"""DataUpdateCoordinator with SSE push and HTTP polling fallback for Innodigym."""
from __future__ import annotations

import asyncio
import time
from datetime import timedelta
import logging
from typing import Any, Awaitable, Dict, Optional

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

import aiohttp

from .api import (
    InnodigymBridgeClient,
    InnodigymBridgeError,
    SSEDecoder,
    push_delay_s,
)
from .const import CONF_URL, COALESCE_INTERVAL_S, DOMAIN, POLL_INTERVAL_S

_LOGGER = logging.getLogger(__name__)


class InnodigymCoordinator(DataUpdateCoordinator[Dict[str, Any]]):
    """Keeps HA state updated via SSE push, with periodic HTTP polling fallback."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=POLL_INTERVAL_S),
        )
        self.client = InnodigymBridgeClient(async_get_clientsession(hass), entry.data[CONF_URL])
        self.coalesce_s = COALESCE_INTERVAL_S
        self._last_snap: Optional[Dict[str, Any]] = None
        self._last_push_mono = 0.0
        self._pending_snap: Optional[Dict[str, Any]] = None
        self._flush_handle = None
        self._sse_task: Optional[asyncio.Task] = None

    async def _async_update_data(self) -> Dict[str, Any]:
        try:
            return await self.client.get_state()
        except InnodigymBridgeError as err:
            raise UpdateFailed(str(err)) from err

    async def async_start_push(self) -> None:
        if self._sse_task is None:
            self._sse_task = asyncio.create_task(self._sse_loop(), name=f"{DOMAIN}_sse")

    async def async_stop_push(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        self._pending_snap = None
        task, self._sse_task = self._sse_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _sse_loop(self) -> None:
        backoff = 1.0
        url = f"{self.client.base_url}/api/events"
        # Long-lived SSE must not use HA's shared session default total timeout (10s):
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10.0, sock_read=45.0)
        while True:
            decoder = SSEDecoder()
            try:
                async with self.client.session.get(url, timeout=timeout) as resp:
                    if resp.status != 200:
                        raise InnodigymBridgeError(f"SSE endpoint returned HTTP {resp.status}")
                    backoff = 1.0
                    self.logger.debug("Connected to bridge SSE stream %s", url)
                    async for chunk in resp.content.iter_chunked(8192):
                        for snap in decoder.feed(chunk):
                            self._handle_push_snapshot(snap)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - reconnect loop must survive any network error
                self.logger.debug("SSE stream disconnected (%s); retrying in %.0fs", err, backoff)
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2.0)

    def _handle_push_snapshot(self, snap: Dict[str, Any]) -> None:
        now = time.monotonic()
        self._pending_snap = snap
        delay = push_delay_s(self._last_snap, snap, now - self._last_push_mono, self.coalesce_s)
        if delay <= 0:
            self._flush_pending()
        elif self._flush_handle is None:
            self._flush_handle = self.hass.loop.call_later(delay, self._on_flush_timer)

    def _on_flush_timer(self) -> None:
        self._flush_handle = None
        self._flush_pending()

    def _flush_pending(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        if self._pending_snap is None:
            return
        snap, self._pending_snap = self._pending_snap, None
        self._last_snap = snap
        self._last_push_mono = time.monotonic()
        self.async_set_updated_data(snap)

    def apply_bridge_state_sync(self, snap: Dict[str, Any]) -> None:
        if isinstance(snap, dict) and "telemetry" in snap:
            self._last_snap = snap
            self._last_push_mono = time.monotonic()
            self.async_set_updated_data(snap)

    async def async_run_command(self, command: Awaitable[Dict[str, Any]]) -> None:
        """Run a bridge write command; update coordinator or raise HomeAssistantError for HA UI."""
        try:
            state = await command
        except InnodigymBridgeError as err:
            # Ensure a failed request coroutine that already started is awaited (it is: exception comes from await).
            if err.state is not None:
                self.apply_bridge_state_sync(err.state)
            raise HomeAssistantError(str(err)) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Cannot reach innodigym-web bridge: {err}") from err
        if isinstance(state, dict) and "telemetry" in state:
            self.apply_bridge_state_sync(state)
        else:
            await self.async_request_refresh()
