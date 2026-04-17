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
    # Map canonical command names to viewer-specific WCP command names.
    # Subclasses override this for commands that differ.
    command_aliases: ClassVar[dict[str, str]] = {}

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
        self._host: str = ""
        self._port: int = 0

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

    def _map_command_params(self, cmd: str, kwargs: dict) -> dict:
        """Map canonical parameter names to viewer-specific names.

        Override in subclasses to handle parameter name differences
        (e.g., VaporView uses 'uri' instead of 'source' for load).
        """
        return kwargs

    def _parse_capabilities(self, greeting: dict) -> None:
        raise NotImplementedError

    async def _handshake(self) -> None:
        raise NotImplementedError

    def _is_event(self, msg: dict) -> bool:
        """Check if a message is an event (vs a response/greeting)."""
        return msg.get("type") == "event"

    def _is_error_response(self, msg: dict) -> bool:
        """Check if a message is an error response."""
        if msg.get("type") == "error":
            return True
        # JSON-RPC format: {"error": {...}, "id": N}
        if "error" in msg and "id" in msg and "result" not in msg:
            return True
        return False

    def _extract_error_message(self, msg: dict) -> str:
        """Extract error message from an error response."""
        if msg.get("type") == "error":
            return msg.get("message", str(msg))
        # JSON-RPC format
        err = msg.get("error", {})
        if isinstance(err, dict):
            return err.get("message", str(err))
        return str(err)

    # --- Connection ---

    async def connect(self, host: str, port: int) -> None:
        if self._started and not self._connection_lost:
            return

        self._connection_lost = False
        self._started = False
        self._host = host
        self._port = port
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

    # --- Post-command hooks ---

    async def _post_send(self, cmd: str, resp: dict) -> None:
        """Hook called after receiving a response. Override for viewer-specific quirks."""

    # --- Command sending ---

    def _resolve_command(self, cmd: str) -> str:
        """Resolve a canonical command name to the viewer-specific WCP name."""
        return self.command_aliases.get(cmd, cmd)

    def has_capability(self, cmd: str) -> bool:
        """Check if the viewer supports a command.

        Checks both the canonical name and any alias.
        """
        resolved = self._resolve_command(cmd)
        return cmd in self._capabilities or resolved in self._capabilities

    async def send_command(
        self, cmd: str, *, wait_event: str | None = None, **kwargs: object
    ) -> dict:
        """Send a WCP command and return the response.

        Args:
            cmd: Canonical command name (auto-resolved via command_aliases).
            wait_event: If set, wait for this event after receiving the response.
            **kwargs: Command parameters.

        Raises:
            WcpError: On connection error, timeout, or error response from viewer.
        """
        if not self.running:
            raise WcpError("Not connected to a viewer")

        async with self._lock:
            if self._connection_lost:
                raise WcpError("Connection lost")

            self._drain_queue(self._response_queue)

            resolved_cmd = self._resolve_command(cmd)
            mapped_kwargs = self._map_command_params(resolved_cmd, dict(kwargs))
            msg = self._serialize_command(resolved_cmd, **mapped_kwargs)
            logger.info("WCP send: %s", msg)
            self._send_frame(msg)
            await self._writer.drain()

            try:
                resp = await asyncio.wait_for(
                    self._recv_response(), timeout=30.0
                )
            except asyncio.TimeoutError:
                raise WcpError(f"Timeout waiting for response to '{cmd}'")

            if self._is_error_response(resp):
                raise WcpError(self._extract_error_message(resp))

            logger.info("WCP resp for '%s': %s", cmd, resp)

            await self._post_send(resolved_cmd, resp)

            if wait_event:
                try:
                    event = await asyncio.wait_for(
                        self._event_queue.get(), timeout=30.0
                    )
                    logger.info("WCP event after %s: %s", cmd, event)
                except asyncio.TimeoutError:
                    logger.warning(
                        "Timeout waiting for event '%s' after '%s'",
                        wait_event, cmd,
                    )

            return resp

    # --- Internal ---

    def _send_frame(self, obj: dict) -> None:
        assert self._writer is not None
        sep = self._frame_separator()
        data = json.dumps(obj).encode() + sep
        self._writer.write(data)

    async def _recv_response(self, timeout: float = 30.0) -> dict:
        """Read the next response from the queue, skipping events."""
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            if self._connection_lost:
                raise WcpError("Connection lost")
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            msg = await asyncio.wait_for(
                self._response_queue.get(), timeout=remaining
            )
            if self._is_event(msg):
                # Stash events for later
                await self._event_queue.put(msg)
                continue
            return msg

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
                    if self._is_event(msg):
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

    default_port: ClassVar[int | None] = None

    def _frame_separator(self) -> bytes:
        return b"\0"

    def _serialize_command(self, cmd: str, **kwargs: object) -> dict:
        msg: dict = {"type": "command", "command": cmd}
        for k, v in kwargs.items():
            if v is not None:
                # Surfer's Rust serde expects numeric IDs (DisplayedItemRef = usize).
                # String IDs crash the connection on deserialization.
                if k in ("id", "viewport_idx") and isinstance(v, str):
                    v = int(v)
                elif k == "ids" and isinstance(v, list):
                    v = [int(x) if isinstance(x, str) else x for x in v]
                msg[k] = v
        return msg

    # Surfer's greeting declares incorrect command names that differ from
    # the actual Rust serde enum names. Using the greeting names crashes
    # the connection, so we normalize them here.
    _GREETING_NAME_FIXES: ClassVar[dict[str, str]] = {
        "cursor_set": "set_cursor",
        "clear_item": "remove_items",
        "set_viewport_range_to": "set_viewport_range",
    }

    def _parse_capabilities(self, greeting: dict) -> None:
        raw = set(greeting.get("commands", []))
        self._capabilities = {self._GREETING_NAME_FIXES.get(c, c) for c in raw}
        # shutdown is supported but not listed in the greeting
        self._capabilities.add("shutdown")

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

    VaporView updates its webview state asynchronously, so query APIs
    (get_item_list, get_viewer_state) return stale data for ~1s after
    add_items/add_variables. We add a short delay after mutations to
    mitigate this.
    """

    default_port: ClassVar[int] = 54322
    # Commands that mutate viewer state and need a delay before queries
    _MUTATION_COMMANDS: ClassVar[frozenset[str]] = frozenset({
        "add_items", "add_variables", "add_signal", "remove_signal",
        "remove_items", "set_marker",
    })
    _mutation_delay: ClassVar[float] = 0.5

    def __init__(self) -> None:
        super().__init__()
        self._msg_id = 0

    def _frame_separator(self) -> bytes:
        return b"\n"

    def _map_command_params(self, cmd: str, kwargs: dict) -> dict:
        # VaporView uses 'uri' instead of 'source' for load/open_document
        if cmd in ("load", "open_document") and "source" in kwargs:
            kwargs["uri"] = kwargs.pop("source")
        return kwargs

    def _serialize_command(self, cmd: str, **kwargs: object) -> dict:
        self._msg_id += 1
        params = {}
        for k, v in kwargs.items():
            if v is None:
                continue
            # VaporView's WCP server requires numeric IDs. Convert string IDs
            # to int — the MCP framework may pass them as strings when the
            # tool parameter type is int | str.
            if k in ("id", "viewport_idx", "time", "type") and isinstance(v, str):
                v = int(v)
            elif k == "ids" and isinstance(v, list):
                v = [int(x) if isinstance(x, str) else x for x in v]
            params[k] = v
        return {"method": cmd, "params": params, "id": self._msg_id}

    def _is_event(self, msg: dict) -> bool:
        # VaporView events: {"type": "event", "event": "..."}
        # VaporView responses: {"result": {...}, "id": N} or {"error": {...}, "id": N}
        return msg.get("type") == "event"

    def _is_error_response(self, msg: dict) -> bool:
        # JSON-RPC error: {"error": {...}, "id": N} (no "result" key)
        return "error" in msg and "id" in msg and "result" not in msg

    def _extract_error_message(self, msg: dict) -> str:
        err = msg.get("error", {})
        if isinstance(err, dict):
            return err.get("message", str(err))
        return str(err)

    def _parse_capabilities(self, greeting: dict) -> None:
        result = greeting.get("result", greeting)
        self._capabilities = set(
            result.get("capabilities", result.get("commands", []))
        )

    async def _handshake(self) -> None:
        self._msg_id += 1
        greeting = {"method": "greeting", "params": {}, "id": self._msg_id}
        self._send_frame(greeting)

        resp = await asyncio.wait_for(self._response_queue.get(), timeout=10.0)
        self._viewer_name = resp.get("result", resp).get("name", "VaporView")
        self._parse_capabilities(resp)

    async def _post_send(self, cmd: str, resp: dict) -> None:
        # VaporView's webview state update is async — add a delay after
        # mutation commands so subsequent queries see updated state.
        if cmd in self._MUTATION_COMMANDS:
            await asyncio.sleep(self._mutation_delay)

        # VaporView returns values as double-encoded JSON strings
        # (e.g. "[\"00000000\"]" instead of ["00000000"]). Parse them.
        if cmd == "get_values_at_time":
            result = resp.get("result", resp)
            items = result if isinstance(result, list) else []
            for item in items:
                if isinstance(item, dict) and "value" in item:
                    val = item["value"]
                    if isinstance(val, str):
                        try:
                            item["value"] = json.loads(val)
                        except (json.JSONDecodeError, TypeError):
                            pass

    async def send_command(
        self, cmd: str, *, wait_event: str | None = None, **kwargs: object
    ) -> dict:
        """Override for VaporView-specific command handling.

        - add_items: populate empty IDs via get_viewer_state before/after diff.
        - clear: VaporView's WCP clear doesn't work; shutdown + reload instead.
        """
        # clear workaround: VaporView's WCP clear doesn't work.
        # shutdown closes the document tab (clears all display state),
        # then reload the waveform on a fresh document.
        # VaporView may not respond to shutdown, so send it as a fire-and-forget
        # frame rather than waiting for a response.
        if cmd == "clear":
            if not self._host or not self._port:
                raise WcpError("No connection info stored — cannot clear")
            path = await self._get_loaded_uri()
            # Fire-and-forget shutdown — don't wait for response
            msg = self._serialize_command("shutdown")
            self._send_frame(msg)
            try:
                if self._writer:
                    await self._writer.drain()
            except Exception:
                pass
            await self.disconnect()
            await self.connect(self._host, self._port)
            if path:
                await super().send_command(
                    "load", wait_event="waveforms_loaded", source=path
                )
            return {"result": {"type": "response", "command": "ack"}}

        # add_items: fill empty IDs via before/after diff using get_item_list.
        # get_item_list is more reliable than get_viewer_state because it
        # returns a flat ID list without name-based deduplication issues.
        if cmd != "add_items":
            return await super().send_command(cmd, wait_event=wait_event, **kwargs)

        if self.has_capability("get_item_list"):
            before_resp = await super().send_command("get_item_list")
            before_data = before_resp.get("result", before_resp)
            before_ids = set(before_data.get("ids", []))

            resp = await super().send_command(cmd, wait_event=wait_event, **kwargs)

            after_resp = await super().send_command("get_item_list")
            after_data = after_resp.get("result", after_resp)
            after_ids = after_data.get("ids", [])

            new_ids = sorted(id for id in after_ids if id not in before_ids)
            if new_ids:
                result = resp.get("result", resp)
                if isinstance(result, dict):
                    result["ids"] = new_ids
        elif self.has_capability("get_viewer_state"):
            # Fallback to get_viewer_state diff
            before_resp = await super().send_command("get_viewer_state")
            before_data = before_resp.get("result", before_resp)
            before_set = {
                (s["name"], s["id"])
                for s in before_data.get("displayed_signals", [])
            }

            resp = await super().send_command(cmd, wait_event=wait_event, **kwargs)

            after_resp = await super().send_command("get_viewer_state")
            after_data = after_resp.get("result", after_resp)
            after_signals = after_data.get("displayed_signals", [])

            new_ids = sorted(
                s["id"] for s in after_signals
                if (s["name"], s["id"]) not in before_set
            )
            if new_ids:
                result = resp.get("result", resp)
                if isinstance(result, dict):
                    result["ids"] = new_ids
        else:
            resp = await super().send_command(cmd, wait_event=wait_event, **kwargs)

        return resp

    async def _get_loaded_uri(self) -> str:
        """Get the path of the currently loaded waveform from viewer state."""
        if not self.has_capability("get_viewer_state"):
            return ""
        resp = await super().send_command("get_viewer_state")
        data = resp.get("result", resp)
        uri = data.get("uri", "")
        # Convert file:// URI to local path for the load command
        if uri.startswith("file:///"):
            return uri[7:]
        return uri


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
                # GTKWave uses string IDs like "T1", "M1". Convert int IDs to str.
                # viewport_idx must remain numeric — GTKWave rejects string values.
                if k == "id" and isinstance(v, int):
                    v = str(v)
                elif k == "ids" and isinstance(v, list):
                    v = [str(x) if isinstance(x, int) else x for x in v]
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

        # Send client greeting back (GTKWave accepts it)
        client_greeting = {
            "type": "greeting",
            "version": "0",
            "commands": ["waveforms_loaded"],
        }
        self._send_frame(client_greeting)

    async def _post_send(self, cmd: str, resp: dict) -> None:
        # GTKWave's load command sends an extra greeting before the ack.
        # Consume it here so it doesn't shift subsequent responses.
        if cmd == "load":
            try:
                extra = await asyncio.wait_for(
                    self._response_queue.get(), timeout=5.0
                )
                if extra.get("type") == "greeting":
                    logger.debug("Consumed extra greeting from GTKWave load")
                else:
                    # Not a greeting — put it back
                    await self._response_queue.put(extra)
            except asyncio.TimeoutError:
                logger.debug("No extra greeting after GTKWave load")


BACKENDS: dict[str, type[WcpBackend]] = {
    "surfer": SurferBackend,
    "vaporview": VaporViewBackend,
    "gtkwave": GtkwaveBackend,
}
