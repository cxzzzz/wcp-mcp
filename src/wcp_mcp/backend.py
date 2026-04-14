"""WCP backends: base class and viewer-specific implementations."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import ClassVar

logger = logging.getLogger(__name__)


class WcpError(Exception):
    pass


class WcpBackend:
    """Base class for WCP viewer backends.

    Handles TCP connection, async reader loop, command serialization,
    and capability tracking. Subclasses override protocol-specific methods.
    """

    default_port: ClassVar[int | None] = None

    def __init__(self) -> None:
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._response_queue: asyncio.Queue[dict] = asyncio.Queue()
        self._event_queue: asyncio.Queue[dict] = asyncio.Queue()
        self._lock = asyncio.Lock()
        self._started = False
        self._connection_lost = False
        self._capabilities: set[str] = set()
        self._viewer_name: str = ""

    @property
    def running(self) -> bool:
        return self._started and not self._connection_lost

    @property
    def capabilities(self) -> set[str]:
        return self._capabilities

    @property
    def viewer_name(self) -> str:
        return self._viewer_name

    # --- Subclass overrides ---

    def _frame_separator(self) -> bytes:
        raise NotImplementedError

    def _serialize_command(self, cmd: str, **kwargs: object) -> dict:
        raise NotImplementedError

    def _parse_capabilities(self, greeting: dict) -> None:
        raise NotImplementedError

    async def _handshake(self) -> None:
        raise NotImplementedError

    # --- Connection ---

    async def connect(self, host: str, port: int) -> None:
        if self._started and not self._connection_lost:
            return

        self._connection_lost = False
        self._started = False
        self._drain_queue(self._response_queue)
        self._drain_queue(self._event_queue)

        self._reader, self._writer = await asyncio.open_connection(host, port)
        self._reader_task = asyncio.create_task(self._reader_loop())

        await self._handshake()
        self._started = True

    async def disconnect(self) -> None:
        if not self._started:
            return
        self._started = False

        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass

        if self._writer:
            self._writer.close()

    # --- Command sending ---

    async def send_command(self, cmd: str, **kwargs: object) -> dict:
        if not self.running:
            raise WcpError("Not connected to a viewer")

        async with self._lock:
            if self._connection_lost:
                raise WcpError("Connection lost")

            self._drain_queue(self._response_queue)

            msg = self._serialize_command(cmd, **kwargs)
            self._send_frame(msg)
            await self._writer.drain()

            try:
                resp = await asyncio.wait_for(self._response_queue.get(), timeout=30.0)
            except asyncio.TimeoutError:
                raise WcpError(f"Timeout waiting for response to '{cmd}'")

            return resp

    def has_capability(self, cmd: str) -> bool:
        return cmd in self._capabilities

    # --- Internal ---

    def _send_frame(self, obj: dict) -> None:
        assert self._writer is not None
        sep = self._frame_separator()
        data = json.dumps(obj).encode() + sep
        self._writer.write(data)

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        sep = self._frame_separator()
        buf = b""
        try:
            while True:
                chunk = await self._reader.read(65536)
                if not chunk:
                    logger.warning("WCP connection closed (EOF)")
                    self._connection_lost = True
                    break
                buf += chunk
                while sep in buf:
                    frame, buf = buf.split(sep, 1)
                    msg = json.loads(frame)
                    logger.debug("WCP recv: %s", msg)
                    if msg.get("type") == "event" or "method" not in msg and "result" not in msg and msg.get("type") == "event":
                        await self._event_queue.put(msg)
                    else:
                        await self._response_queue.put(msg)
        except asyncio.CancelledError:
            pass
        except ConnectionResetError:
            logger.error("WCP connection reset")
            self._connection_lost = True
        except Exception as e:
            logger.error("WCP reader error: %s", e)
            self._connection_lost = True

    @staticmethod
    def _drain_queue(queue: asyncio.Queue) -> None:
        while not queue.empty():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break


class SurferBackend(WcpBackend):
    """WCP backend for Surfer waveform viewer.

    Protocol: \\0-framed, type/command message format, client sends greeting first.
    """

    default_port: ClassVar[int | None] = None  # Must be specified or read from WCP_PORT env var

    def _frame_separator(self) -> bytes:
        return b"\0"

    def _serialize_command(self, cmd: str, **kwargs: object) -> dict:
        msg: dict = {"type": "command", "command": cmd}
        for k, v in kwargs.items():
            if v is not None:
                msg[k] = v
        return msg

    def _parse_capabilities(self, greeting: dict) -> None:
        self._capabilities = set(greeting.get("commands", []))

    async def _handshake(self) -> None:
        greeting = {
            "type": "greeting",
            "version": "0",
            "commands": ["waveforms_loaded"],
        }
        self._send_frame(greeting)

        resp = await asyncio.wait_for(self._response_queue.get(), timeout=10.0)
        if resp.get("type") != "greeting":
            raise WcpError(f"Expected greeting, got: {resp}")

        self._viewer_name = resp.get("name", "Surfer")
        self._parse_capabilities(resp)


class VaporViewBackend(WcpBackend):
    """WCP backend for VaporView (VS Code extension).

    Protocol: \\n-framed, JSON-RPC message format, client sends greeting first.
    Default port: 54322.
    """

    default_port: ClassVar[int] = 54322

    def __init__(self) -> None:
        super().__init__()
        self._msg_id = 0

    def _frame_separator(self) -> bytes:
        return b"\n"

    def _serialize_command(self, cmd: str, **kwargs: object) -> dict:
        self._msg_id += 1
        params = {k: v for k, v in kwargs.items() if v is not None}
        return {"method": cmd, "params": params, "id": self._msg_id}

    def _parse_capabilities(self, greeting: dict) -> None:
        result = greeting.get("result", greeting)
        self._capabilities = set(result.get("capabilities", result.get("commands", [])))

    async def _handshake(self) -> None:
        self._msg_id += 1
        greeting = {"method": "greeting", "params": {}, "id": self._msg_id}
        self._send_frame(greeting)

        resp = await asyncio.wait_for(self._response_queue.get(), timeout=10.0)
        self._viewer_name = resp.get("result", resp).get("name", "VaporView")
        self._parse_capabilities(resp)


class GtkwaveBackend(WcpBackend):
    """WCP backend for GTKWave.

    Protocol: \\n-framed, type/command message format, server sends greeting first.
    Default port: 8765.
    """

    default_port: ClassVar[int] = 8765

    def _frame_separator(self) -> bytes:
        return b"\n"

    def _serialize_command(self, cmd: str, **kwargs: object) -> dict:
        msg: dict = {"type": "command", "command": cmd}
        for k, v in kwargs.items():
            if v is not None:
                msg[k] = v
        return msg

    def _parse_capabilities(self, greeting: dict) -> None:
        self._capabilities = set(greeting.get("commands", []))

    async def _handshake(self) -> None:
        # GTKWave sends greeting first — wait for it
        resp = await asyncio.wait_for(self._response_queue.get(), timeout=10.0)
        if resp.get("type") != "greeting":
            raise WcpError(f"Expected greeting from GTKWave, got: {resp}")

        self._viewer_name = resp.get("name", "GTKWave")
        self._parse_capabilities(resp)


BACKENDS: dict[str, type[WcpBackend]] = {
    "surfer": SurferBackend,
    "vaporview": VaporViewBackend,
    "gtkwave": GtkwaveBackend,
}
