"""Local connection to the spa's Customer Portal server.

Two transports carry the same native JSON envelopes
(``{"action": "publish", "topic": "live"|"sett"|..., "data": {...}}``):

* **WebSocket** on port 8765 (YOC 3.x up to 3.2.13).
* **MQTT** on port 1883 (YOC 3.2.14+). That firmware restricts the WebSocket to
  the spa's own touchscreen: it accepts the upgrade, then closes with code 1008
  "local screen only". The spa instead runs an anonymous plaintext MQTT broker;
  it publishes envelopes on ``/local/lpc`` and takes queries and commands on
  ``/local/websocket``.

The client starts on the WebSocket and switches to MQTT for good once the spa
answers "local screen only" (or the WebSocket gives nothing while 1883 is
open). The spa does not broadcast on a timer: send {"query": 0} to get a
snapshot. The coordinator keeps the connection open (auto-reconnecting) and
re-queries on an interval; a background reader merges the pushed envelopes
into the state. Commands are sent as plain JSON on the same connection.

The MQTT side is a tiny MQTT 3.1.1 client (QoS 0 only) on asyncio streams, so
the integration keeps having no external requirements.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    QUERY,
    SCAN_INTERVAL_SECONDS,
    TELEMETRY_SECTIONS,
)

_LOGGER = logging.getLogger(__name__)

_RECONNECT_BACKOFF = (2, 5, 10, 30, 60)
_WS_HEARTBEAT = 25.0       # aiohttp ping to detect a dead TCP link
_QUERY_REPLY_TIMEOUT = 5.0  # how long to wait for a `live` after a query
_SETT_REPLY_TIMEOUT = 3.0   # extra wait for `sett` (config/capability flags)

TRANSPORT_WS = "websocket"
TRANSPORT_MQTT = "mqtt"

_WS_CLOSE_SCREEN_ONLY = 1008  # YOC 3.2.14+: "local screen only"
_MQTT_PORT = 1883
_MQTT_SUB_TOPIC = "/local/lpc"         # spa -> us
_MQTT_PUB_TOPIC = "/local/websocket"   # us -> spa (queries and commands)
# The spa's own network/cloud state, retained: /local/network/{wlan0,eth0,cloud}/status.
_NETWORK_PREFIX = "/local/network/"
_MQTT_NETWORK_TOPIC = _NETWORK_PREFIX + "+/status"
_MQTT_KEEPALIVE = 30
_MQTT_CONNECT_TIMEOUT = 10.0


def _mqtt_str(value: str) -> bytes:
    raw = value.encode()
    return struct.pack("!H", len(raw)) + raw


def _mqtt_packet(first_byte: int, body: bytes) -> bytes:
    """Frame an MQTT control packet (fixed header + remaining length)."""
    length = len(body)
    out = bytearray([first_byte])
    while True:
        byte, length = length % 128, length // 128
        out.append(byte | (0x80 if length else 0))
        if not length:
            return bytes(out) + body


async def _mqtt_read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """Read one MQTT packet; return (packet type, body)."""
    first = (await reader.readexactly(1))[0]
    length, mult = 0, 1
    for _ in range(4):
        byte = (await reader.readexactly(1))[0]
        length += (byte & 0x7F) * mult
        if not byte & 0x80:
            break
        mult *= 128
    body = await reader.readexactly(length) if length else b""
    return first >> 4, body


class _ScreenOnly(Exception):
    """The WebSocket is locked to the spa's touchscreen (YOC 3.2.14+)."""


class SpaWebSocketClient:
    """Persistent auto-reconnecting connection to the spa (WebSocket or MQTT).

    The name is kept for compatibility; the transport is picked at runtime.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        transport: str = TRANSPORT_WS,
    ) -> None:
        self._hass = hass
        self._host = host
        self._port = port
        self._url = f"ws://{host}:{port}"
        # Start on the transport that worked last time (stored in the entry).
        self.transport = transport if transport in (TRANSPORT_WS, TRANSPORT_MQTT) else TRANSPORT_WS
        # Called with the new transport when detection switches it.
        self.on_transport_change: Callable[[str], None] | None = None
        self.sections: dict[str, dict[str, Any]] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._mqtt_writer: asyncio.StreamWriter | None = None
        self._mqtt_lock = asyncio.Lock()
        self._supervisor: asyncio.Task | None = None
        self._running = False
        self._connected = asyncio.Event()
        self._live_event = asyncio.Event()
        self._sett_event = asyncio.Event()
        # Called when the spa pushes data on its own (not as a query reply),
        # e.g. right after a button press in the app or on the topside.
        self.on_push: Callable[[], None] | None = None
        self._querying = False

    async def async_start(self) -> None:
        self._running = True
        self._supervisor = self._hass.async_create_background_task(
            self._run(), name=f"{DOMAIN}_conn_{self._host}"
        )

    async def async_stop(self) -> None:
        self._running = False
        self.on_push = None
        if self._supervisor:
            self._supervisor.cancel()
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        if self._mqtt_writer is not None:
            self._mqtt_writer.close()

    @property
    def connected(self) -> bool:
        if self.transport == TRANSPORT_MQTT:
            return self._mqtt_writer is not None and not self._mqtt_writer.is_closing()
        return self._ws is not None and not self._ws.closed

    # ── supervisor ───────────────────────────────────────────────────────────

    async def _run(self) -> None:
        attempt = 0
        while self._running:
            got_data = False
            try:
                if self.transport == TRANSPORT_MQTT:
                    got_data = await self._run_mqtt()
                else:
                    got_data = await self._run_ws()
            except asyncio.CancelledError:
                raise
            except _ScreenOnly:
                _LOGGER.info(
                    "Spa %s WebSocket is screen-only (YOC 3.2.14+); using MQTT on port %d",
                    self._host, _MQTT_PORT,
                )
                self._set_transport(TRANSPORT_MQTT)
                continue
            except ConnectionRefusedError:
                if self.transport == TRANSPORT_MQTT:
                    # No broker (anymore): back to the WebSocket, which
                    # re-detects screen-only firmware by itself.
                    _LOGGER.info("Spa %s refused MQTT; trying the WebSocket", self._host)
                    self._set_transport(TRANSPORT_WS)
                else:
                    _LOGGER.debug("Spa %s refused the WebSocket", self._host)
            except Exception as err:  # noqa: BLE001 - keep the supervisor alive
                _LOGGER.debug("Spa %s connection error: %s", self.transport, err)
            finally:
                self._ws = None
                self._mqtt_writer = None
                self._connected.clear()
            if not self._running:
                break
            if got_data:
                attempt = 0
            delay = _RECONNECT_BACKOFF[min(attempt, len(_RECONNECT_BACKOFF) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    def _set_transport(self, transport: str) -> None:
        if transport == self.transport:
            return
        self.transport = transport
        if self.on_transport_change is not None:
            self.on_transport_change(transport)

    # ── WebSocket transport ──────────────────────────────────────────────────

    async def _run_ws(self) -> bool:
        session = async_get_clientsession(self._hass)
        got_data = False
        async with session.ws_connect(self._url, heartbeat=_WS_HEARTBEAT) as ws:
            self._ws = ws
            self._connected.set()
            _LOGGER.debug("Connected to spa %s", self._url)
            await ws.send_str(json.dumps(QUERY))
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    got_data = True
                    self._handle(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
            if ws.close_code == _WS_CLOSE_SCREEN_ONLY:
                raise _ScreenOnly
            if not got_data and await self._mqtt_port_open():
                # Upgraded but silent, and a broker answers: treat as 3.2.14+.
                raise _ScreenOnly
        return got_data

    async def _mqtt_port_open(self) -> bool:
        try:
            _r, w = await asyncio.wait_for(
                asyncio.open_connection(self._host, _MQTT_PORT), timeout=3
            )
        except (OSError, asyncio.TimeoutError):
            return False
        w.close()
        return True

    # ── MQTT transport (YOC 3.2.14+) ─────────────────────────────────────────

    async def _run_mqtt(self) -> bool:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, _MQTT_PORT),
            timeout=_MQTT_CONNECT_TIMEOUT,
        )
        got_data = False
        pinger: asyncio.Task | None = None
        try:
            client_id = f"ha-arctic-spas-{os.urandom(4).hex()}"
            connect = (
                _mqtt_str("MQTT") + bytes([4, 0x02])  # 3.1.1, clean session
                + struct.pack("!H", _MQTT_KEEPALIVE) + _mqtt_str(client_id)
            )
            writer.write(_mqtt_packet(0x10, connect))
            await writer.drain()
            ptype, body = await asyncio.wait_for(
                _mqtt_read_packet(reader), timeout=_MQTT_CONNECT_TIMEOUT
            )
            if ptype != 2 or len(body) < 2 or body[1] != 0:
                raise ConnectionError(f"MQTT connect refused: {body!r}")
            subscribe = struct.pack("!H", 1) + b"".join(
                _mqtt_str(topic) + b"\x00" for topic in (_MQTT_SUB_TOPIC, _MQTT_NETWORK_TOPIC)
            )
            writer.write(_mqtt_packet(0x82, subscribe))
            await writer.drain()

            self._mqtt_writer = writer
            self._connected.set()
            _LOGGER.debug("Connected to spa MQTT %s:%d", self._host, _MQTT_PORT)
            await self._mqtt_publish(QUERY)
            pinger = self._hass.async_create_background_task(
                self._mqtt_pinger(writer), name=f"{DOMAIN}_mqtt_ping_{self._host}"
            )

            while True:
                # Pings get a PINGRESP, so silence for 2x keepalive = dead link.
                ptype, body = await asyncio.wait_for(
                    _mqtt_read_packet(reader), timeout=_MQTT_KEEPALIVE * 2
                )
                if ptype == 3:  # PUBLISH (we only subscribe at QoS 0)
                    topic_len = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + topic_len].decode(errors="replace")
                    payload = body[2 + topic_len:].decode(errors="replace")
                    if topic.startswith(_NETWORK_PREFIX):
                        self._handle_network(topic[len(_NETWORK_PREFIX):], payload)
                    else:
                        got_data = True
                        self._handle(payload)
        finally:
            if pinger:
                pinger.cancel()
            writer.close()
        return got_data

    async def _mqtt_pinger(self, writer: asyncio.StreamWriter) -> None:
        while not writer.is_closing():
            await asyncio.sleep(_MQTT_KEEPALIVE / 2)
            async with self._mqtt_lock:
                writer.write(b"\xc0\x00")  # PINGREQ
                await writer.drain()

    async def _mqtt_publish(self, payload: dict[str, Any]) -> None:
        writer = self._mqtt_writer
        if writer is None or writer.is_closing():
            raise ConnectionError("spa MQTT not connected")
        packet = _mqtt_packet(0x30, _mqtt_str(_MQTT_PUB_TOPIC) + json.dumps(payload).encode())
        async with self._mqtt_lock:
            writer.write(packet)
            await writer.drain()

    # ── shared ───────────────────────────────────────────────────────────────

    def _handle(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        if not isinstance(payload, dict) or payload.get("action") != "publish":
            return
        section = payload.get("topic")
        data = payload.get("data")
        if section in TELEMETRY_SECTIONS and isinstance(data, dict):
            self.sections.setdefault(section, {}).update(data)
            if section == "live":
                self._live_event.set()
            elif section == "sett":
                self._sett_event.set()
            if not self._querying and self.on_push is not None:
                self.on_push()

    def _handle_network(self, name: str, raw: str) -> None:
        """Store a /local/network/<name>/status message under sections["network"]."""
        name = name.split("/", 1)[0]
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        self.sections.setdefault("network", {})[name] = data
        if not self._querying and self.on_push is not None:
            self.on_push()

    async def _send(self, payload: dict[str, Any]) -> None:
        """Send JSON on whichever transport is up; raise if none is."""
        if self.transport == TRANSPORT_MQTT:
            await self._mqtt_publish(payload)
            return
        ws = self._ws
        if ws is None or ws.closed:
            raise ConnectionError("spa WebSocket not connected")
        await ws.send_str(json.dumps(payload))

    async def async_query(self) -> dict[str, dict[str, Any]]:
        """Request a fresh snapshot and return the merged state."""
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=10)
        except asyncio.TimeoutError as err:
            raise UpdateFailed("spa not reachable") from err
        self._live_event.clear()
        self._sett_event.clear()
        self._querying = True
        try:
            return await self._async_query_inner()
        finally:
            self._querying = False

    async def _async_query_inner(self) -> dict[str, dict[str, Any]]:
        try:
            await self._send(QUERY)
        except (ConnectionError, OSError, aiohttp.ClientError) as err:
            # Connection dropped between the wait and the send.
            raise UpdateFailed(f"spa connection lost: {err}") from err
        try:
            await asyncio.wait_for(self._live_event.wait(), timeout=_QUERY_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            # Keep last-known data; a later query or push may catch up.
            _LOGGER.debug("No live reply within %ss", _QUERY_REPLY_TIMEOUT)
        # Also wait briefly for `sett` so capability/config flags are present
        # before entities are created (sett arrives shortly after live).
        if not self._sett_event.is_set():
            try:
                await asyncio.wait_for(self._sett_event.wait(), timeout=_SETT_REPLY_TIMEOUT)
            except asyncio.TimeoutError:
                _LOGGER.debug("No sett within %ss", _SETT_REPLY_TIMEOUT)
        return {k: dict(v) for k, v in self.sections.items()}

    async def async_send_command(self, payload: dict[str, Any]) -> None:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=10)
        except asyncio.TimeoutError:
            _LOGGER.warning("Cannot send command, spa not connected")
            return
        _LOGGER.debug("Sending command via %s: %s", self.transport, payload)
        try:
            await self._send(payload)
        except (ConnectionError, OSError, aiohttp.ClientError) as err:
            _LOGGER.warning("Cannot send command, spa connection lost: %s", err)


class SpaCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls the spa with {"query": 0} on an interval; data is merged sections."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SpaWebSocketClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.entry = entry
        self.client = client
        self._push_handle: asyncio.TimerHandle | None = None
        client.on_push = self._on_push

    @callback
    def _on_push(self) -> None:
        """Publish spa-initiated updates now instead of at the next poll.

        Pushes come in bursts (e.g. P1 then Current a second later), so they
        are coalesced. async_update_listeners() is used rather than
        async_set_updated_data() so the poll timer keeps running: `sett`,
        `status` and `error` only arrive as replies to a query.
        """
        if self._push_handle is not None:
            return

        def _flush() -> None:
            self._push_handle = None
            if self.data is None:  # first refresh not done yet
                return
            self.data = {k: dict(v) for k, v in self.client.sections.items()}
            self.async_update_listeners()

        self._push_handle = self.hass.loop.call_later(0.3, _flush)

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        return await self.client.async_query()

    def get(self, section: str, field: str) -> Any:
        data = self.data or {}
        return data.get(section, {}).get(field)

    async def async_send_command(self, payload: dict[str, Any]) -> None:
        await self.client.async_send_command(payload)
        # A command changes state; re-query shortly so HA reflects it quickly.
        await asyncio.sleep(0.4)
        self.async_set_updated_data(await self.client.async_query())
