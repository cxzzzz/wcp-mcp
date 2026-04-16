---
name: wcp-usage-guide
description: How to use the wcp-mcp MCP server to control waveform viewers (Surfer, VaporView, GTKWave) via the Waveform Control Protocol. Use this skill whenever you need to add signals, navigate waveforms, load VCD/FST files, or control any WCP-compatible waveform viewer through MCP tools. Also use it when the user mentions waveform debugging, signal inspection, simulation analysis, or any task involving .vcd/.fst/.ghw files with a viewer, even if they don't explicitly name the MCP server.
---

# WCP MCP Server Usage Guide

The wcp-mcp server exposes WCP (Waveform Control Protocol) viewer controls as MCP tools. Three viewers are supported with some behavioral differences — this guide covers what you need to know.

## Quick Start

1. `connect_viewer(viewer, host, port)` — connect to a running viewer
2. `load_waveform(path)` — load a VCD/FST/GHW file
3. `add_signals(variables)` / `add_items(items)` — add signals to display
4. `get_item_list()` + `get_item_info(ids)` — inspect what's displayed

Default ports: Surfer **54321**, VaporView **54322**, GTKWave **8765**

Always call `viewer_status()` after connecting to see which commands are available.

## Command Compatibility

### Universal (all three viewers)
`load_waveform`, `reload_waveform`, `add_signals`, `add_items`, `remove_items`, `get_item_list`, `get_item_info`, `set_viewport_to`, `set_viewport_range`, `zoom_to_fit`, `focus_item`, `set_item_color`, `clear`, `add_markers`

### Surfer only
`add_scope`, `set_cursor`, `shutdown_viewer`

### VaporView only
`get_viewer_state`, `get_values_at_time`, `set_marker`, `get_marker`, `set_value_format`

Calling an unsupported command returns an error message — it does not crash the connection.

## Signal Naming — The Biggest Gotcha

Signal naming conventions differ across viewers, especially for array elements (memory arrays, indexed signals). There is **no universal format**.

| Viewer | Array element format | Example |
|--------|---------------------|---------|
| Surfer | `scope.[index]` (dot-bracket) | `storage_tagRams_0.[10]` |
| VaporView | `scope.[index]` (dot-bracket, internally) | `storage_tagRams_0.[10]` |
| GTKWave | `scope[index][bit_range]` (double bracket + bit range) | `storage_tagRams_0[10][21:0]` |

Key differences:
- **GTKWave requires the bit range suffix** (e.g., `[21:0]`). Writing just `storage_tagRams_0[10]` without the bit range will silently fail.
- **Surfer requires the dot before the bracket**. Writing `storage_tagRams_0[10]` (without dot) fails; `storage_tagRams_0.[10]` works.
- **VaporView's `add_items` expands array paths to the entire scope** — requesting `storage_tagRams_0.[10]` adds all 16 children, not just element 10. To add a single array element in VaporView, use `add_signal(instance_path="TOP...storage_tagRams_0.[10]")` via `send_wcp_command`.

### How to discover the correct naming format

WCP has no "list all signals" or "search signals" command. To discover the naming convention:

1. Use `add_items` with a known scope path and `recursive=true`
2. Call `get_item_info` on the returned IDs to see signal names
3. The names in the response reveal the viewer's convention

Example: adding `TOP.NonBlockingICache` recursively on GTKWave shows names like `storage_tagRams_0[10][21:0]`, revealing the double-bracket format.

## Viewer-Specific Behavior

### VaporView

- **`clear` is NOT implemented** — calling it returns an error. Signals accumulate unless you manually clear in the VS Code UI.
- **`add_items` always returns `ids=[]`** — signals are added but IDs aren't returned. Use `get_viewer_state` to verify what was actually added.
- **Async state delay** — VaporView updates its webview state asynchronously. If `get_item_list` returns stale data after an add/remove, wait a moment and retry.
- **Allows duplicate signal additions** — adding the same signal twice creates two entries. No deduplication.
- **`add_markers` is not implemented** — use `set_marker` instead.
- **`get_viewer_state`** is the most reliable query on VaporView — returns marker times, zoom, scroll position, and displayed signal names with IDs.

### Surfer

- **Malformed commands can crash the connection** — sending unknown command names or wrong parameter types via `send_wcp_command` may cause an unrecoverable disconnect. You must reconnect after a crash. Stick to the provided MCP tools when possible; only use `send_wcp_command` for well-known commands.
- **`add_scope`** is Surfer-specific and very useful — adds all signals within a scope. Use `recursive=true` to include sub-scopes.

### GTKWave

- **String IDs** — item IDs are strings like `"T1"`, `"T10"` for signals and `"M1"` for markers, not integers. The MCP tools accept both `int | str` for ID parameters.
- **No `add_scope`** — use `add_items` with a scope path and `recursive=true` instead.
- **No `set_cursor`** or **`shutdown`** — these features are not available in GTKWave's WCP implementation.
- **`zoom_to_fit` requires `viewport_idx`** — always pass `0`.

## Typical Workflows

### Exploring an unknown waveform

```
connect_viewer("surfer", port=54321)
load_waveform("/path/to/wave.vcd")
add_items(["TOP"], recursive=true)        # add everything
get_item_info(<ids>)                       # see signal names → discover naming convention
clear()                                    # start over with specific signals
add_signals(["TOP.cpu.alu.result"])        # add what you need
```

### Reading signal values at a point in time (VaporView)

```
connect_viewer("vaporview")
load_waveform("/path/to/wave.vcd")
add_signals(["TOP.data_out"])
set_marker(time=1500)
get_values_at_time(["TOP.data_out"], time=1500)
```

### Navigating to a specific event

```
connect_viewer("gtkwave", port=9999)
load_waveform("/path/to/wave.vcd")
add_signals(["TOP.clk", "TOP.valid"])
set_viewport_range(start=0, end=5000)
add_markers([{"time": 2500, "name": "event"}])
```

## Escape Hatch

`send_wcp_command(method, params)` sends a raw WCP command. Use this for:
- Commands not wrapped by dedicated tools (e.g., `get_capabilities`)
- Viewer-specific features (e.g., VaporView's `add_signal`)

Always check `viewer_status()` first to see which commands are available. Be cautious with Surfer — malformed raw commands can disconnect the session.
