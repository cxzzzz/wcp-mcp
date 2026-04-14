"""MCP server exposing WCP waveform viewer controls as tools."""

from __future__ import annotations

import json
import logging
import os

from mcp.server.fastmcp import FastMCP

from wcp_mcp.backend import BACKENDS, WcpBackend, WcpError

logger = logging.getLogger(__name__)

mcp = FastMCP("wcp")

# Module-level singleton
_backend: WcpBackend | None = None


def _require_backend() -> WcpBackend:
    if _backend is None or not _backend.running:
        raise WcpError("Not connected to a viewer. Use connect_viewer first.")
    return _backend


def _check_cap(backend: WcpBackend, cmd: str) -> None:
    if not backend.has_capability(cmd):
        raise WcpError(
            f"Command '{cmd}' is not supported by {backend.viewer_name}. "
            f"Supported: {sorted(backend.capabilities)}"
        )


def _fmt(resp: dict) -> str:
    out = {k: v for k, v in resp.items() if k not in ("type", "command", "id")}
    if not out:
        return "OK"
    if len(out) == 1:
        val = next(iter(out.values()))
        if isinstance(val, (dict, list)):
            return json.dumps(val, indent=2)
        return str(val)
    return json.dumps(out, indent=2)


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

    if _backend and _backend.running:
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
                return f"Error: no port specified for {viewer}. Set WCP_PORT env var or pass port=."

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
    await _backend.disconnect()
    name = _backend.viewer_name
    _backend = None
    return f"Disconnected from {name}"


@mcp.tool()
async def viewer_status() -> str:
    """Get the current viewer connection status and supported commands.

    Returns the viewer name, connection state, and list of supported WCP commands.
    Use this to check which tools will work with the current viewer.
    """
    if _backend is None or not _backend.running:
        return "Not connected to any viewer"
    return json.dumps({
        "viewer": _backend.viewer_name,
        "connected": True,
        "capabilities": sorted(_backend.capabilities),
    }, indent=2)


# ─── Universal WCP commands ──────────────────────────────────────


@mcp.tool()
async def load_waveform(path: str) -> str:
    """Load a waveform file into the viewer.

    Args:
        path: Absolute path to the waveform file (VCD, FST, GHW, etc.).
    """
    backend = _require_backend()
    _check_cap(backend, "load")
    resp = await backend.send_command("load", source=os.path.abspath(path))
    return _fmt(resp)


@mcp.tool()
async def reload_waveform() -> str:
    """Reload the currently loaded waveform file."""
    backend = _require_backend()
    _check_cap(backend, "reload")
    resp = await backend.send_command("reload")
    return _fmt(resp)


@mcp.tool()
async def add_signals(variables: list[str]) -> str:
    """Add signals to the viewer by their hierarchical names.

    Args:
        variables: List of full hierarchical signal names (e.g. ["top.cpu.alu.result"]).
    """
    backend = _require_backend()
    _check_cap(backend, "add_variables")
    resp = await backend.send_command("add_variables", variables=variables)
    return _fmt(resp)


@mcp.tool()
async def add_items(items: list[str], recursive: bool = False) -> str:
    """Add items (signal paths or scope paths) to the viewer.

    Args:
        items: List of signal or scope paths to add.
        recursive: If true and a path is a scope, add all signals in that scope recursively.
    """
    backend = _require_backend()
    _check_cap(backend, "add_items")
    resp = await backend.send_command("add_items", items=items, recursive=recursive)
    return _fmt(resp)


@mcp.tool()
async def remove_items(ids: list[int | str]) -> str:
    """Remove items from the viewer by their IDs.

    Args:
        ids: List of item IDs (integers for Surfer/VaporView, strings like "T1" for GTKWave).
    """
    backend = _require_backend()
    _check_cap(backend, "remove_items")
    resp = await backend.send_command("remove_items", ids=ids)
    return _fmt(resp)


@mcp.tool()
async def get_item_list() -> str:
    """Get the list of item IDs currently displayed in the viewer."""
    backend = _require_backend()
    _check_cap(backend, "get_item_list")
    resp = await backend.send_command("get_item_list")
    return _fmt(resp)


@mcp.tool()
async def get_item_info(ids: list[int | str]) -> str:
    """Get detailed information about displayed items by their IDs.

    Args:
        ids: List of item IDs to query.
    """
    backend = _require_backend()
    _check_cap(backend, "get_item_info")
    resp = await backend.send_command("get_item_info", ids=ids)
    return _fmt(resp)


@mcp.tool()
async def set_viewport_to(timestamp: int) -> str:
    """Center the viewport on a specific simulation timestamp.

    Args:
        timestamp: Simulation time to center on (in simulation time units, not seconds).
    """
    backend = _require_backend()
    _check_cap(backend, "set_viewport_to")
    resp = await backend.send_command("set_viewport_to", timestamp=timestamp)
    return _fmt(resp)


@mcp.tool()
async def set_viewport_range(start: int, end: int) -> str:
    """Set the visible time range in the viewer.

    Args:
        start: Start timestamp (simulation time units).
        end: End timestamp (simulation time units).
    """
    backend = _require_backend()
    _check_cap(backend, "set_viewport_range")
    resp = await backend.send_command("set_viewport_range", start=start, end=end)
    return _fmt(resp)


@mcp.tool()
async def zoom_to_fit() -> str:
    """Zoom the viewport to fit the entire waveform."""
    backend = _require_backend()
    _check_cap(backend, "zoom_to_fit")
    resp = await backend.send_command("zoom_to_fit", viewport_idx=0)
    return _fmt(resp)


@mcp.tool()
async def focus_item(id: int | str) -> str:
    """Scroll the viewer to make a specific item visible.

    Args:
        id: Item ID to focus on.
    """
    backend = _require_backend()
    _check_cap(backend, "focus_item")
    resp = await backend.send_command("focus_item", id=id)
    return _fmt(resp)


@mcp.tool()
async def set_item_color(id: int | str, color: str) -> str:
    """Set the display color of an item.

    Args:
        id: Item ID.
        color: Color name (e.g. "red", "blue"), hex value (e.g. "#ff0000"),
               or numeric index 0-9 (GTKWave only).
    """
    backend = _require_backend()
    _check_cap(backend, "set_item_color")
    resp = await backend.send_command("set_item_color", id=id, color=color)
    return _fmt(resp)


# ─── Conditional WCP commands ────────────────────────────────────


@mcp.tool()
async def clear() -> str:
    """Remove all displayed items from the viewer.

    Not supported by VaporView.
    """
    backend = _require_backend()
    _check_cap(backend, "clear")
    resp = await backend.send_command("clear")
    return _fmt(resp)


@mcp.tool()
async def add_markers(markers: list[dict]) -> str:
    """Add time markers to the waveform viewer.

    Each marker is a dict with:
      - 'time' (int, required): timestamp in simulation time units
      - 'name' (str, optional): label for the marker
      - 'move_focus' (bool, optional, default false): whether to scroll to the marker

    Not supported by VaporView.
    """
    backend = _require_backend()
    _check_cap(backend, "add_markers")
    sanitized = []
    for m in markers:
        entry = dict(m)
        entry.setdefault("move_focus", False)
        sanitized.append(entry)
    resp = await backend.send_command("add_markers", markers=sanitized)
    return _fmt(resp)


@mcp.tool()
async def add_scope(scope: str, recursive: bool = False) -> str:
    """Add all signals within a design scope to the viewer.

    Args:
        scope: Hierarchical scope name (e.g. "top.cpu.alu").
        recursive: Include signals in sub-scopes.

    Not supported by VaporView or GTKWave.
    """
    backend = _require_backend()
    _check_cap(backend, "add_scope")
    resp = await backend.send_command("add_scope", scope=scope, recursive=recursive)
    return _fmt(resp)


@mcp.tool()
async def set_cursor(timestamp: int) -> str:
    """Set the cursor (time indicator) to a specific simulation timestamp.

    The cursor marks the current point in simulation time and is used
    by signal value readouts.

    Args:
        timestamp: Simulation time in simulation time units.

    Not supported by VaporView or GTKWave.
    """
    backend = _require_backend()
    _check_cap(backend, "set_cursor")
    resp = await backend.send_command("set_cursor", timestamp=timestamp)
    return _fmt(resp)


@mcp.tool()
async def shutdown_viewer() -> str:
    """Shut down the connected waveform viewer.

    Not supported by GTKWave.
    """
    backend = _require_backend()
    _check_cap(backend, "shutdown")
    await backend.send_command("shutdown")
    await backend.disconnect()
    return "Viewer shut down"


@mcp.tool()
async def get_viewer_state() -> str:
    """Get a snapshot of the viewer state (markers, zoom, signals, etc.).

    VaporView only. Returns marker times, zoom ratio, scroll position,
    and displayed signals.
    """
    backend = _require_backend()
    _check_cap(backend, "get_viewer_state")
    resp = await backend.send_command("get_viewer_state")
    return _fmt(resp)


@mcp.tool()
async def get_values_at_time(instance_paths: list[str], time: int, uri: str | None = None) -> str:
    """Read signal values at a specific simulation time.

    Args:
        instance_paths: List of signal instance paths to query.
        time: Simulation timestamp to read values at.
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    backend = _require_backend()
    _check_cap(backend, "get_values_at_time")
    kwargs = {"instance_paths": instance_paths, "time": time}
    if uri is not None:
        kwargs["uri"] = uri
    resp = await backend.send_command("get_values_at_time", **kwargs)
    return _fmt(resp)


@mcp.tool()
async def set_marker(time: int, marker_type: int = 0, uri: str | None = None) -> str:
    """Set a time marker in the viewer.

    Args:
        time: Simulation timestamp for the marker.
        marker_type: 0 for main marker, 1 for alternate marker.
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    backend = _require_backend()
    _check_cap(backend, "set_marker")
    kwargs = {"time": time, "type": marker_type}
    if uri is not None:
        kwargs["uri"] = uri
    resp = await backend.send_command("set_marker", **kwargs)
    return _fmt(resp)


@mcp.tool()
async def get_marker(marker_type: int = 0, uri: str | None = None) -> str:
    """Read the current marker position.

    Args:
        marker_type: 0 for main marker, 1 for alternate marker.
        uri: Optional document URI (VaporView multi-document support).

    VaporView only.
    """
    backend = _require_backend()
    _check_cap(backend, "get_marker")
    kwargs = {"type": marker_type}
    if uri is not None:
        kwargs["uri"] = uri
    resp = await backend.send_command("get_marker", **kwargs)
    return _fmt(resp)


@mcp.tool()
async def set_value_format(id: int | str, format: str, uri: str | None = None) -> str:
    """Set the display format for a signal's values.

    Args:
        id: Item ID of the signal.
        format: Display format — "binary", "hexadecimal", "decimal", "octal",
                "signed", "float32", "float64", "ascii", etc.
        uri: Optional document URI (VaporView multi-document support).

    Not supported by GTKWave.
    """
    backend = _require_backend()
    _check_cap(backend, "set_value_format")
    kwargs = {"id": id, "format": format}
    if uri is not None:
        kwargs["uri"] = uri
    resp = await backend.send_command("set_value_format", **kwargs)
    return _fmt(resp)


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
    backend = _require_backend()
    kwargs = params or {}
    resp = await backend.send_command(method, **kwargs)
    return json.dumps(resp, indent=2)


# ─── Main ────────────────────────────────────────────────────────


def main():
    logging.basicConfig(level=logging.INFO)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
