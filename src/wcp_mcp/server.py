"""MCP server exposing WCP waveform viewer controls as tools."""

from __future__ import annotations

import json
import logging
import os

from mcp.server.fastmcp import FastMCP

from wcp_mcp.backend import BACKENDS, GtkwaveBackend, WcpBackend, WcpError

logger = logging.getLogger(__name__)

mcp = FastMCP("wcp")

# Module-level singleton
_backend: WcpBackend | None = None


def _get_backend() -> WcpBackend | None:
    if _backend is not None and _backend.running:
        return _backend
    return None


def _require_backend() -> WcpBackend:
    b = _get_backend()
    if b is None:
        raise WcpError("Not connected to a viewer. Use connect_viewer first.")
    return b


def _check_cap(backend: WcpBackend, cmd: str) -> None:
    if not backend.has_capability(cmd):
        raise WcpError(
            f"Command '{cmd}' is not supported by {backend.viewer_name}. "
            f"Supported: {sorted(backend.capabilities)}"
        )


def _validate_gtkwave_ids(backend: WcpBackend, **id_fields: object) -> None:
    """Reject bare integer or numeric-string IDs for GTKWave.

    GTKWave uses string IDs like 'T1'/'M1'. A bare integer or a string
    that is purely numeric (e.g. '46') is never valid.
    """
    if not isinstance(backend, GtkwaveBackend):
        return
    for name, val in id_fields.items():
        if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
            raise WcpError(
                f"GTKWave requires string IDs like 'T1'/'M1', not bare numbers. "
                f"Got {name}={val!r}"
            )
        if isinstance(val, list):
            for item in val:
                if isinstance(item, int) or (isinstance(item, str) and item.isdigit()):
                    raise WcpError(
                        f"GTKWave requires string IDs like 'T1'/'M1', not bare numbers. "
                        f"Got {name} containing {item!r}"
                    )


_PROTOCOL_KEYS = frozenset({"type", "command", "id", "uri"})


def _unwrap(resp: dict) -> dict:
    """Unwrap JSON-RPC result wrapper if present.

    VaporView returns {"result": {...}, "id": N} (JSON-RPC format).
    Surfer/GTKWave return {"type": "response", "command": "...", ...}.
    This extracts the inner "result" dict for VaporView-style responses.
    """
    inner = resp.get("result")
    if isinstance(inner, dict):
        return inner
    return resp


def _fmt(resp: dict) -> str:
    """Format a WCP response for the user."""
    resp = _unwrap(resp)
    out = {k: v for k, v in resp.items() if k not in _PROTOCOL_KEYS}
    if not out:
        return "OK"
    if len(out) == 1:
        val = next(iter(out.values()))
        if isinstance(val, (dict, list)):
            return json.dumps(val, indent=2)
        return str(val)
    return json.dumps(out, indent=2)


def _handle_error(e: WcpError) -> str:
    """Convert WcpError to a user-facing error string."""
    return f"Error: {e}"


async def _enrich_ids(backend: WcpBackend, ids: list) -> str:
    """Fetch item info for a list of IDs and return [{id, name, type}, ...]."""
    if not ids:
        return "[]"
    try:
        info_resp = await backend.send_command("get_item_info", ids=ids)
        data = _unwrap(info_resp)
        # Different viewers use different keys: Surfer uses "results",
        # others may use "items" or return the list directly.
        items = data.get("results", data.get("items", data))
        if isinstance(items, list):
            return json.dumps(
                [{"id": it.get("id"), "name": it.get("name"), "type": it.get("type")}
                 for it in items if isinstance(it, dict)],
                indent=2,
            )
    except WcpError:
        pass
    return json.dumps(ids, indent=2)


# ─── Connection management ───────────────────────────────────────


@mcp.tool()
async def connect_viewer(
    viewer: str = "surfer", host: str = "127.0.0.1", port: int | None = None
) -> str:
    """Connect to a WCP waveform viewer.

    Args:
        viewer: Viewer type — "surfer", "vaporview", or "gtkwave".
        host: Viewer host address (default 127.0.0.1).
        port: Viewer WCP port. If not specified, uses the viewer's default
              (VaporView: 54322, GTKWave: 8765, Surfer: WCP_PORT env var).
    """
    global _backend

    if viewer not in BACKENDS:
        return f"Error: unknown viewer '{viewer}'. Choose from: {', '.join(BACKENDS)}"

    if _backend is not None and _backend.running:
        await _backend.disconnect()

    backend_cls = BACKENDS[viewer]
    _backend = backend_cls()

    if port is None:
        port = backend_cls.default_port
        if port is None:
            port_str = os.environ.get("WCP_PORT")
            if port_str:
                port = int(port_str)
            else:
                return (
                    f"Error: no port specified for {viewer}. "
                    f"Set WCP_PORT env var or pass port=."
                )

    try:
        await _backend.connect(host, port)
    except Exception as e:
        _backend = None
        return f"Error connecting to {viewer} at {host}:{port}: {e}"

    return (
        f"Connected to {_backend.viewer_name} at {host}:{port}. "
        f"Capabilities: {sorted(_backend.capabilities)}"
    )


@mcp.tool()
async def disconnect_viewer() -> str:
    """Disconnect from the current waveform viewer."""
    global _backend
    if _backend is None:
        return "Not connected"
    name = _backend.viewer_name
    try:
        await _backend.disconnect()
    except Exception:
        pass
    _backend = None
    return f"Disconnected from {name}"


@mcp.tool()
async def viewer_status() -> str:
    """Get the current viewer connection status and supported commands.

    Returns the viewer name, connection state, and list of supported WCP commands.
    Use this to check which tools will work with the current viewer.
    """
    backend = _get_backend()
    if backend is None:
        return "Not connected to any viewer"
    return json.dumps({
        "viewer": backend.viewer_name,
        "connected": True,
        "capabilities": sorted(backend.capabilities),
    }, indent=2)


# ─── Universal WCP commands ──────────────────────────────────────


@mcp.tool()
async def load_waveform(path: str) -> str:
    """Load a waveform file into the viewer.

    The viewer responds immediately with an acknowledgment, then sends a
    waveforms_loaded event when the file is fully loaded. This tool waits
    for that event before returning.

    Args:
        path: Absolute path to the waveform file (VCD, FST, GHW, etc.).
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "load")
        abs_path = os.path.abspath(path)
        if not os.path.isfile(abs_path):
            return f"Error: file not found: {abs_path}"
        resp = await backend.send_command(
            "load", wait_event="waveforms_loaded", source=abs_path
        )
        return f"Loaded {abs_path}"
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def reload_waveform() -> str:
    """Reload the currently loaded waveform file."""
    try:
        backend = _require_backend()
        _check_cap(backend, "reload")
        resp = await backend.send_command(
            "reload", wait_event="waveforms_loaded"
        )
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def add_signals(variables: list[str]) -> str:
    """Add signals to the viewer by their hierarchical names.

    Returns a list of {id, name, type} for each added signal.

    Args:
        variables: List of full hierarchical signal names (e.g. ["top.cpu.alu.result"]).
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "add_items")
        resp = await backend.send_command("add_items", items=variables)
        ids = _unwrap(resp).get("ids", [])
        return await _enrich_ids(backend, ids)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def add_items(items: list[str], recursive: bool = False) -> str:
    """Add items (signal paths or scope paths) to the viewer.

    Returns a list of {id, name, type} for each added signal.

    Args:
        items: List of signal or scope paths to add.
        recursive: If true and a path is a scope, add all signals in that scope recursively.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "add_items")
        resp = await backend.send_command(
            "add_items", items=items, recursive=recursive
        )
        ids = _unwrap(resp).get("ids", [])
        return await _enrich_ids(backend, ids)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def remove_items(ids: list[int | str]) -> str:
    """Remove items from the viewer by their IDs.

    Args:
        ids: List of item IDs (integers for Surfer/VaporView, strings like "T1" for GTKWave).
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "remove_items")
        _validate_gtkwave_ids(backend, ids=ids)
        resp = await backend.send_command("remove_items", ids=ids)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def get_item_list() -> str:
    """Get the list of item IDs currently displayed in the viewer."""
    try:
        backend = _require_backend()
        _check_cap(backend, "get_item_list")
        resp = await backend.send_command("get_item_list")
        data = _unwrap(resp)
        ids = data.get("ids", data)
        if isinstance(ids, list):
            return json.dumps(ids, indent=2)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def get_item_info(ids: list[int | str] | None = None) -> str:
    """Get detailed information about displayed items by their IDs.

    If ids is not provided, returns info for all currently displayed items.

    Args:
        ids: List of item IDs to query, or None to query all items.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "get_item_info")
        if ids is None:
            if not backend.has_capability("get_item_list"):
                raise WcpError("Cannot query all items without get_item_list capability")
            list_resp = await backend.send_command("get_item_list")
            list_data = _unwrap(list_resp)
            ids = list_data.get("ids", [])
        else:
            _validate_gtkwave_ids(backend, ids=ids)
            if not ids:
                return "[]"
        resp = await backend.send_command("get_item_info", ids=ids)
        data = _unwrap(resp)
        items = data.get("results", data.get("items", data))
        if isinstance(items, list):
            return json.dumps(items, indent=2)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def set_viewport_to(timestamp: int) -> str:
    """Center the viewport on a specific simulation timestamp.

    Args:
        timestamp: Simulation time to center on (in simulation time units, not seconds).
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "set_viewport_to")
        resp = await backend.send_command("set_viewport_to", timestamp=timestamp)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def set_viewport_range(start: int, end: int) -> str:
    """Set the visible time range in the viewer.

    Args:
        start: Start timestamp (simulation time units).
        end: End timestamp (simulation time units).
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "set_viewport_range")
        resp = await backend.send_command(
            "set_viewport_range", start=start, end=end
        )
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def zoom_to_fit() -> str:
    """Zoom the viewport to fit the entire waveform."""
    try:
        backend = _require_backend()
        _check_cap(backend, "zoom_to_fit")
        resp = await backend.send_command("zoom_to_fit", viewport_idx=0)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def focus_item(id: int | str) -> str:
    """Scroll the viewer to make a specific item visible.

    Args:
        id: Item ID to focus on.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "focus_item")
        _validate_gtkwave_ids(backend, id=id)
        resp = await backend.send_command("focus_item", id=id)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def set_item_color(id: int | str, color: str) -> str:
    """Set the display color of an item.

    Args:
        id: Item ID.
        color: Color name (e.g. "red", "blue"), hex value (e.g. "#ff0000"),
               or numeric index 0-9 (GTKWave only).
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "set_item_color")
        _validate_gtkwave_ids(backend, id=id)
        resp = await backend.send_command("set_item_color", id=id, color=color)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


# ─── Conditional WCP commands ────────────────────────────────────


@mcp.tool()
async def clear() -> str:
    """Remove all displayed items from the viewer."""
    try:
        backend = _require_backend()
        _check_cap(backend, "clear")
        resp = await backend.send_command("clear")
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def add_markers(markers: list[dict]) -> str:
    """Add time markers to the waveform viewer.

    Each marker is a dict with:
      - 'time' (int, required): timestamp in simulation time units
      - 'name' (str, optional): label for the marker
      - 'move_focus' (bool, optional, default false): whether to scroll to the marker

    Not supported by VaporView.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "add_markers")
        sanitized = []
        for m in markers:
            entry = dict(m)
            entry.setdefault("move_focus", False)
            sanitized.append(entry)
        resp = await backend.send_command("add_markers", markers=sanitized)
        data = _unwrap(resp)
        ids = data.get("ids", [])
        return await _enrich_ids(backend, ids)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def add_scope(scope: str, recursive: bool = False) -> str:
    """Add all signals within a design scope to the viewer.

    Returns a list of {id, name, type} for each added signal.

    Args:
        scope: Hierarchical scope name (e.g. "top.cpu.alu").
        recursive: Include signals in sub-scopes.

    Not supported by VaporView or GTKWave.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "add_scope")
        resp = await backend.send_command(
            "add_scope", scope=scope, recursive=recursive
        )
        ids = _unwrap(resp).get("ids", [])
        return await _enrich_ids(backend, ids)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def set_cursor(timestamp: int) -> str:
    """Set the cursor (time indicator) to a specific simulation timestamp.

    The cursor marks the current point in simulation time and is used
    by signal value readouts.

    Args:
        timestamp: Simulation time in simulation time units.

    Not supported by VaporView or GTKWave.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "set_cursor")
        resp = await backend.send_command("set_cursor", timestamp=timestamp)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def shutdown_viewer() -> str:
    """Shut down the connected waveform viewer.

    Not supported by GTKWave.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "shutdown")
        await backend.send_command("shutdown")
        await backend.disconnect()
        return "Viewer shut down"
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def get_viewer_state(uri: str | None = None) -> str:
    """Get a snapshot of the viewer state (markers, zoom, signals, etc.).

    Returns marker times, zoom ratio, scroll position, and displayed signals.

    Args:
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "get_viewer_state")
        kwargs: dict = {}
        if uri is not None:
            kwargs["uri"] = uri
        resp = await backend.send_command("get_viewer_state", **kwargs)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def get_values_at_time(
    instance_paths: list[str], time: int, uri: str | None = None
) -> str:
    """Read signal values at a specific simulation time.

    Args:
        instance_paths: List of signal instance paths to query.
        time: Simulation timestamp to read values at.
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "get_values_at_time")
        kwargs: dict = {"instance_paths": instance_paths, "time": time}
        if uri is not None:
            kwargs["uri"] = uri
        resp = await backend.send_command("get_values_at_time", **kwargs)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def set_marker(
    time: int, marker_type: int = 0, uri: str | None = None
) -> str:
    """Set a time marker in the viewer.

    Args:
        time: Simulation timestamp for the marker.
        marker_type: 0 for main marker, 1 for alternate marker.
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "set_marker")
        kwargs: dict = {"time": time, "type": marker_type}
        if uri is not None:
            kwargs["uri"] = uri
        resp = await backend.send_command("set_marker", **kwargs)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def get_marker(
    marker_type: int = 0, uri: str | None = None
) -> str:
    """Read the current marker position.

    Args:
        marker_type: 0 for main marker, 1 for alternate marker.
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "get_marker")
        kwargs: dict = {"type": marker_type}
        if uri is not None:
            kwargs["uri"] = uri
        resp = await backend.send_command("get_marker", **kwargs)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


@mcp.tool()
async def set_value_format(
    id: int | str, format: str, uri: str | None = None
) -> str:
    """Set the display format for a signal's values.

    Args:
        id: Item ID of the signal.
        format: Display format — "binary", "hexadecimal", "decimal", "octal",
                "signed", "float32", "float64", "ascii", etc.
        uri: Optional document URI (VaporView multi-document support).

    Not supported by GTKWave.
    """
    try:
        backend = _require_backend()
        _check_cap(backend, "set_value_format")
        _validate_gtkwave_ids(backend, id=id)
        kwargs: dict = {"id": id, "format": format}
        if uri is not None:
            kwargs["uri"] = uri
        resp = await backend.send_command("set_value_format", **kwargs)
        return _fmt(resp)
    except WcpError as e:
        return _handle_error(e)


# ─── Escape hatch ────────────────────────────────────────────────


@mcp.tool()
async def send_wcp_command(method: str, params: dict | None = None) -> str:
    """Send a raw WCP command to the connected viewer.

    Use this for commands not covered by dedicated tools. Check viewer_status
    first to see which commands are supported.

    Args:
        method: WCP command name (e.g. "get_capabilities").
        params: Optional parameters as a dict.
    """
    try:
        backend = _require_backend()
        kwargs = params or {}
        resp = await backend.send_command(method, **kwargs)
        return json.dumps(resp, indent=2)
    except WcpError as e:
        return _handle_error(e)


# ─── Main ────────────────────────────────────────────────────────


def main():
    logging.basicConfig(level=logging.INFO)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
