# Capture MCP

`capture_mcp_server.py` is a local stdio MCP server for AI agents such as
Codex, Claude Code and Hermes. Active Design tools talk to the authenticated
Capture Tcl bridge. Offline Design tools call the vendored `capture_nogui_cli.py`
from `vendor/capture-dsn-cli`, which runs SPB 17.4 `tclsh.exe` natively on
Windows. The server does not accept an arbitrary Tcl script.

| Tool | Effect |
| --- | --- |
| `capture_inspect_selection` | Reads the Current Selection from the active schematic page and returns typed objects with locators. |
| `capture_read_component_properties` | Lists components in the active design and reads requested effective string properties. |
| `capture_set_component_property` | Changes one property on exactly one component and verifies it by immediate readback. |
| `capture_read_bom` | Reads one BOM row per reference designator from the active design. |
| `capture_set_bom` | Sets a batch of occurrence properties on the active design, readbacks every change, and restores previous values if any change fails. |
| `capture_extract_netlist` | Extracts the active design. Returns counts, a hierarchy summary, and an optional saved path. The full netlist is included only when `include_netlist` is true. |
| `capture_trace_circuit` | Traces a passive path with `capture_circuit` on the active design or a supplied netlist. |
| `capture_build_subckt` | Builds a SPICE subcircuit for a traced passive section. |
| `capture_scan_patterns` | Scans `capture_circuit` patterns against the active design or a supplied netlist. |
| `capture_patterns_check` | Validates `patterns/*.md`. Does not read the design. |
| `capture_read_part_doc` | Reads one part doc by refdes, occurrence path, or model string. |
| `capture_parts_check` | Validates `parts/*.md`, optionally against a netlist. |
| `capture_parts_audit` | Lists placed active parts whose Value is a placeholder and whose Model is empty. |
| `capture_diff_netlists` | Diffs two netlist documents. Does not open a DSN. |
| `capture_get_component_pins` | Reads all pins of exactly one component, including unconnected pins. |
| `capture_get_pin_net` | Reads the design-wide flat net connected to one component pin. |
| `capture_get_net_pins` | Reads component pins on one flat net across pages and hierarchy. |
| `capture_nogui_read_dsn_component_properties` | Offline `read`. |
| `capture_nogui_set_dsn_component_property` | Offline `set`. |
| `capture_offline_bom_read` | Offline `bom-read`. |
| `capture_offline_bom_set` | Offline `bom-set`. |
| `capture_offline_netlist` | Extracts a DSN netlist without the GUI. Writes the JSON and returns the compact summary unless `include_netlist` is true. |
| `capture_offline_netlist_diff` | Offline `netlist diff`. No Cadence process. |
| `capture_offline_trace` | Offline `trace`. |
| `capture_offline_subckt` | Offline `subckt`. `spice` is the CLI stdout. Forwards `auto_through`, `allow_draft`, `direction`, and `stop_refs`. |
| `capture_offline_patterns` | Offline `patterns scan` or `patterns check`. |
| `capture_offline_read_part_doc` | Reads one part doc from a DSN, a saved netlist, or a model string. |
| `capture_offline_parts_check` | Validates part docs, optionally against a saved netlist. |
| `capture_offline_parts_audit` | Audits placeholder active parts in a DSN or saved netlist. |

Active Design writes **do not save**. `capture_set_bom` reads the targeted
properties first. `capture_tcl`'s live bom-set script readbacks each write and
errors on mismatch, but it does not undo earlier writes in the same Capture
session. This server restores those values with another `build_bom_set_script`
or per-symbol `build_set_script` and reports the original failure. Offline
writes are persistent only after `capture-dsn-cli` reopens the staged DSN in a
fresh `tclsh.exe` and publishes it.

## Prerequisites

Install the project first:

```powershell
.\install.ps1
```

Active Design tools also require the bridge. Run this in the Capture Tcl console:

```tcl
source C:/cadence/SPB_17.4/tools/capture/tclscripts/capAutoLoad/captureAiBridge.tcl
AiBridge start
```

Offline Design tools do not require the bridge or a running `capture.exe`.
They require SPB 17.4. The default root is `C:\Cadence\SPB_17.4`.
`--cadence-root` overrides `CAPTURE_CADENCE_ROOT`, which overrides that
default. The selected root must contain `tools\bin\tclsh.exe` and
`tools\bin\orDb_Dll_Tcl64.dll`. SPB 16.6 standalone DBO is no longer used.

The MCP process is launched by the agent client. Do not start it in a separate
terminal: stdio is reserved for MCP JSON-RPC traffic.

## Connect an agent

The installer puts the MCP server at
`C:\tclpython\capture_mcp_server.py` by default.

### Codex

```powershell
codex mcp add capture -- C:\tclpython\runtime\python.exe C:\tclpython\capture_mcp_server.py
codex mcp list
```

The equivalent `config.toml` entry is:

```toml
[mcp_servers.capture]
command = "python"
args = ["C:\\tclpython\\capture_mcp_server.py"]
tool_timeout_sec = 300
```

### Claude Code

```powershell
claude mcp add --transport stdio --scope user capture -- C:\tclpython\runtime\python.exe C:\tclpython\capture_mcp_server.py
claude mcp get capture
```

The equivalent `.mcp.json` entry is:

```json
{
  "mcpServers": {
    "capture": {
      "type": "stdio",
      "command": "python",
      "args": ["C:\\tclpython\\capture_mcp_server.py"]
    }
  }
}
```

### Hermes

In a Windows-hosted shell:

```powershell
hermes mcp add capture --command python --args C:\tclpython\capture_mcp_server.py
hermes mcp test capture
```

When Hermes runs in WSL, launch the installed Windows Python instead:

```bash
hermes mcp add capture --command python.exe --args 'C:\tclpython\capture_mcp_server.py'
```

The equivalent `~/.hermes/config.yaml` entry is:

```yaml
mcp_servers:
  capture:
    command: "python.exe"
    args: ["C:\\tclpython\\capture_mcp_server.py"]
    timeout: 300
    supports_parallel_tool_calls: false
```

The Capture bridge accepts only one command at a time, so parallel tool calls
should remain disabled.

## Tool usage

Inspect the objects selected in the active schematic at call time:

```json
{}
```

The selection tool accepts optional `property_names` for selected components and
`max_results` (default 100, maximum 1000). Empty selection succeeds. If Capture
focus is outside a schematic editor it returns `SCHEMATIC_VIEW_REQUIRED` rather
than reusing an old page.

Read the common properties (`Value` and `PCB Footprint`) for every component
(up to the default 500):

```json
{}
```

Read arbitrary effective string properties from one reference designator:

```json
{
  "refdes": "C3",
  "property_names": ["Value", "PCB Footprint", "Manufacturer"]
}
```

If a hierarchical design contains more than one `C3`, first read them and then
pass the exact returned `path` to the write tool:

```json
{
  "refdes": "C3",
  "path": "/TOP/POWER/C3",
  "property_name": "Value",
  "value": "100nF"
}
```

Both read tools return the same Component Information. Its occurrence locator
contains `design`, `refdes`, and hierarchical `path`; its page-instance locator
contains `design`, `page`, and `object_id`. Property writes continue to use only
the occurrence `refdes` and `path`.

Properties are keyed by the requested Capture name. Existing values use
`{"present":true,"value":"..."}`; an existing empty string keeps `value:""`;
a missing property uses `{"present":false}`. Explicit `property_names` replace
the defaults, and duplicates are removed in first-seen order.

Selection results preserve Capture's order and selection index. Supported kinds
are `component`, `hierarchical_block`, `wire` (scalar or bus), `global`,
`off_page_connector`, `comment_text`, `port`, `pin`, `net_alias`, `graphic_box`,
`graphic_line`, `graphic_ellipse`, and `title_block`. Ports and pins include their
page connection point, connectivity, and net name when connected; pins also
include the owner refdes, pin name/number/type/position, and body-side start
point. Aliases include name, location, and rotation. Graphic objects include
bounds or endpoints plus their applicable line/fill styles. Coordinates are raw
Capture document units. Supported non-components use a
`design + page + kind + object_id` locator. Unknown kinds remain visible with
`supported:false` and no locator. A field failure is attached to only that object
when the rest of the selection can still be returned.

Write results contain `before` and `after`. DBO failures are returned as MCP tool
errors so the agent can correct its request.

Both setters use the same Occurrence Property Set semantics. The assignment is
always made on the target occurrence: an existing occurrence value is replaced,
an inherited value is overridden on that occurrence, and a completely missing
property is created there. `before` and `after` use the same presence records as
reads, so missing and empty values remain distinct:

```json
{
  "before": {"present": false},
  "after": {"present": true, "value": "Acme"}
}
```

### Active Design pin and net queries

These three read-only tools use the bridge and the Active Design; they do not
require a schematic selection, edit the design, or save it. Connectivity is
resolved using occurrence pins and design-wide flat nets, rather than matching
page-local net labels. Repeated hierarchical instances remain separate endpoints.

Read a component's pins with `capture_get_component_pins`:

```json
{"refdes": "C3", "path": "/TOP/POWER/C3", "max_results": 500}
```

`refdes` is required. `path` is optional but must be supplied when a refdes matches
multiple components. Copy the exact `occurrence.path` from a component read;
the path shown here is illustrative. A component with no pins succeeds with an
empty array. Missing and ambiguous components return `COMPONENT_NOT_FOUND` and
`COMPONENT_NOT_UNIQUE`, respectively.

Read a specific pin's net with `capture_get_pin_net`:

```json
{"refdes": "C3", "path": "/TOP/POWER/C3", "pin_number": "1"}
```

`refdes` and `pin_number` are required; `path` has the same semantics as above.
Pin numbers are exact strings, including alphanumeric numbers. Pin names are
not selectors. Numbers are read from the occurrence's effective `Number`
property, so homogeneous multi-unit parts use their mapped package numbers
(e.g. OP484 U47A IN+ is pin 3, U47C IN+ is pin 10). Query the package reference
`U47` and the returned occurrence path, not a synthesized unit suffix. Identical
shared package-pin records (such as power pins repeated on each unit) are
returned once, before applying `max_results`. A missing or empty occurrence
number fails with `PIN_NUMBER_NOT_FOUND`; symbol-default numbers are never used
as a fallback. A missing pin returns `PIN_NOT_FOUND`; a repeated number within
one component returns `PIN_NOT_UNIQUE`.

Read all component pins on a network with `capture_get_net_pins`:

```json
{"net_name": "VCC", "max_results": 500}
```

`net_name` is required and matches the exact design-wide flat net name returned
by the pin queries. It may be a generated name for an unnamed net. A page-local
alias or a bus name is not a substitute for this name. Missing networks return
`NET_NOT_FOUND`; duplicate flat net names fail with `NET_NOT_UNIQUE` rather than
merging endpoints from different networks. Only component pins are returned,
not hierarchical ports, labels, or wires.

The two list tools return `design`, `pins`, `count`, and `truncated`.
`max_results` defaults to 500 and accepts 1 through 5000. `count` is the number
returned, not the total number of matching pins. The single-pin tool returns
`design` and `pin`. Each pin has this structure:

```json
{
  "occurrence": {"design": "board.dsn", "refdes": "C3", "path": "/TOP/POWER/C3"},
  "pin_number": "1",
  "pin_name": "1",
  "connected": true,
  "net": {"design": "board.dsn", "name": "VCC"}
}
```

An unconnected pin succeeds with `connected:false` and `net:null`. Network names
and occurrence paths are identities within the returned design, not filesystem
paths or retained Tcl handles. Queries inspect live design data each time; any
bridge-level truncation is an error rather than a partial connectivity success.

For read-only acceptance against a running Capture, run from a Windows checkout
with the updated server (this exercises actual MCP stdio requests):

```powershell
C:\tclpython\runtime\python.exe examples\verify_mcp_connectivity.py
```

Optionally supply `--refdes C3 --path <exact-occurrence-path>` to choose a test
component. The script verifies component pins, a pin's net, and membership of
that same endpoint in the network's pin list. It also checks an unconnected pin
when the chosen component has one. It prints the observed endpoints as JSON and
fails on errors, disagreement, or truncated results. Without `--refdes`, it tries
the first 100 components until it finds a connected pin. This is live acceptance;
the deterministic Tcl fixture tests alone do not establish Cadence compatibility.

### Active Design BOM, netlist, and circuit analysis

These tools render `capture_tcl` `ActiveDesign` scripts (`set design [GetActiveDesign]`)
and send them through the bridge. Analysis after the netlist is extracted runs
in-process with `capture_circuit` and does not call Cadence again.

Read the whole board, or pass `refdes` and extra `property_names`:

```json
{"refdes": ["U1", "R10"], "property_names": ["Model"]}
```

`Value`, `Part Reference`, and `Source Package` are always included. Naming
them again in `property_names` is rejected by `capture_tcl`.

Batch-set occurrence properties. `value` is shorthand for `Value`. This call
does not save:

```json
{
  "changes": [
    {"refdes": "R10", "value": "10k", "properties": {"Model": "RC0603"}},
    {"refdes": "C1", "delete_properties": ["Model"]}
  ],
  "watch": ["PCB Footprint"]
}
```

The same limits as `capture-dsn-cli` bom-set apply: `Part Reference`,
`Reference`, and `Source Package` cannot be changed; `Value` and
`PCB Footprint` cannot be deleted. If a write creates a previously missing
`Value` or `PCB Footprint` and a later change fails, rollback cannot delete
that new property, because the vendored library refuses those deletes. The
tool reports the incomplete rollback instead of inventing a delete.

### Circuit analysis workflow

Do this once per design revision, then reuse the file. The design is never saved.
A live extraction includes unsaved in-memory edits from the Capture session.

1. Extract and save. The default reply is compact so it stays under the 1 MiB
   MCP limit: counts, a hierarchy summary, `saved_path`, `bytes`, and `sha256`.

   ```json
   {"output_path": "C:\\designs\\netlist.json"}
   ```

   `include_netlist: true` also returns the `capture-dsn.netlist.v1` document.
   `output_path` refuses a `.dsn` suffix and writes atomically. `source.dsn` is
   `"active"` and `source.sha256` is empty.

2. Reuse that file. `capture_trace_circuit`, `capture_build_subckt`,
   `capture_scan_patterns`, `capture_read_part_doc`, and `capture_parts_audit`
   accept `netlist` or `netlist_path`. Omitting both reuses this MCP process's
   last live extraction. Pass `refresh: true` after the open design changes.
   The cache dies with the process.

3. Read the part before crossing it. `capture_read_part_doc` uses the same
   order as `auto_through`: an explicit `part_map` or `_map.yaml` match on the
   refdes or occurrence path wins, then Model, then Value, then alias. The body
   comes back as `sections.device_description` (`器件说明`) and
   `sections.in_design_usage` (`本设计中的用法`). A miss is `status: "no doc"`.
   A part whose Value is `HSP206` still reads as `MYMIX` when `U37=MYMIX` is mapped.

4. Trace from a pin. `start` is a refdes, an occurrence path, or `REF:PIN`.
   `pin` is the pin number or name when `start` is not already `REF:PIN`.
   `depth` defaults to 16. `through` entries are `REF:PIN_IN-PIN_OUT`.
   `until` and `stop_refs` stop at a refdes or occurrence path. `direction` is
   `any` (default) or `downstream`.

   ```json
   {
     "netlist_path": "C:\\designs\\netlist.json",
     "start": "RF_CHAIN/U1",
     "pin": "3",
     "auto_through": true
   }
   ```

   `auto_through` follows verified part-doc paths. Draft docs are followed only
   when `allow_draft` is also true, and the result keeps the draft status.
   DNP is an open. `0R`, `0`, `0nH`, and `0H` are shorts. Pattern hits in the
   summary are hints, not conclusions. The hierarchical occurrence path is the
   component identity: `RF_CHAIN/C1` and `RF_CHAIN2/C1` are different parts.

   `parts_dir`, `part_map` (`GLOB=PART`), `patterns_dir`, and `cables_path`
   select the libraries. `output_path` on trace or subckt saves the netlist
   JSON, not the SPICE text. `format` is `json` (default) or `summary`.

5. Check the libraries when a doc is missing or a value is still a placeholder.
   `capture_parts_check` validates `parts/*.md` and, with a netlist, the pin
   numbers. `capture_parts_audit` lists placed active parts with a placeholder
   Value and an empty Model. `capture_patterns_check` validates `patterns/*.md`.
   None of these write the design.

6. Diff two saved netlists with `capture_diff_netlists` or
   `capture_offline_netlist_diff`. `format: "summary"` returns the Markdown
   report from `render_diff_markdown`. `format: "json"` returns the diff document.

`capture_offline_netlist` writes the JSON and returns the same compact summary
as the live extract: component, net, and pin counts, hierarchy, warnings,
`saved_path`, `bytes`, and `sha256`. Pass `include_netlist: true` for the full
document. Omit `output_path` and the file goes to a temp cache path. A `.dsn`
suffix and a missing parent directory are refused. The DSN is not saved.

Offline trace and subckt forward the same path options to `capture-dsn-cli`,
including `auto_through`, `allow_draft`, `direction`, and `stop_refs` on subckt.
Pass `dsn_path` or `netlist_path`, not both. A sibling `.DSNlck` is never removed.

`capture_build_subckt` takes the same trace arguments plus optional `name`.
`capture_scan_patterns` takes an optional `netlist` object or `netlist_path`.
`capture_diff_netlists` takes `old` and `new`, each a netlist object or a path.

The same commands are available on the bridge CLI, which posts the rendered
script to the existing `POST /v1/execute` endpoint:

```powershell
C:\tclpython\runtime\python.exe C:\tclpython\capture_tcl_cli.py bom-read --json
C:\tclpython\runtime\python.exe C:\tclpython\capture_tcl_cli.py bom-set --changes C:\designs\changes.json
C:\tclpython\runtime\python.exe C:\tclpython\capture_tcl_cli.py netlist --json
C:\tclpython\runtime\python.exe C:\tclpython\capture_tcl_cli.py trace --from U1 --pin 3 --json
C:\tclpython\runtime\python.exe C:\tclpython\capture_tcl_cli.py diff C:\designs\old.json C:\designs\new.json
```

### Offline Design tools

Offline tools shell out to `capture_nogui_cli.py`. Publication, lock handling,
and the fresh-process check stay in that program. The default is an output
copy. `in_place: true` fails with `DESIGN_LOCKED` when a sibling `.DSNlck`
exists. The server never deletes that file.

Read a DSN without starting Capture GUI:

```json
{
  "dsn_path": "C:\\designs\\board.DSN",
  "refdes": "C5",
  "property_names": ["Value", "PCB Footprint"]
}
```

Offline reads return the same Component Information as Active Design reads,
including occurrence and page-instance locators. The component `design` field is
the normalized absolute DSN path.

Write to a new output DSN, which must not already exist:

```json
{
  "dsn_path": "C:\\designs\\board.DSN",
  "output_path": "C:\\designs\\board-updated.DSN",
  "refdes": "C5",
  "path": "FNC-QQ/C5",
  "property_name": "Manufacturer",
  "value": "Acme"
}
```

To replace the source explicitly, omit `output_path` and set `"in_place":true`.
The operation stages a private copy, runs a writer process, runs a separate
read-only verifier process, then atomically publishes the verified DSN. In-place
publication creates a temporary adjacent backup and removes it after success.

Capture indicates an open DSN with a same-directory sibling such as
`board.DSNlck`. The server never removes that file. Reads and output-copy writes
remain allowed and an output-copy result reports `source_locked:true`; in-place
writes fail with `DESIGN_LOCKED`. Output-copy reads only the last state saved on
disk, not unsaved GUI changes.

### Selection refresh rules for agents

- “current”, “newly selected”, or “just selected” means call
  `capture_inspect_selection` immediately before a write.
- A locator from an earlier result may be reused only when the user clearly
  identifies that earlier object.
- For ambiguous mutation targets, refresh selection or ask the user; never guess.
- `capture_set_component_property` does not inspect GUI selection itself.

### Beta.3 output migration

`capture_read_component_properties` no longer returns
`{refdes,path,properties:{name:value}}`. Clients must read `occurrence`,
`page_instance`, and the `present` property records described above. The removed
default properties are `Part Name` (unreliable in target designs) and
`Part Reference` (the authoritative refdes already lives in the occurrence
locator).

## Scope and safety

- Active Design tools address only the design open in Capture. Offline Design
  tools require an explicit absolute `.DSN` path and never infer it from the GUI.
- Selection is read at tool execution time; no snapshot token or Tcl handle is
  retained between MCP calls.
- No arbitrary Tcl tool is exposed through MCP.
- All MCP strings are UTF-8 encoded as hexadecimal before being embedded in a
  generated Tcl script, so property values cannot become Tcl source code.
- A write must resolve to exactly one component. Duplicate refdes values require
  an exact hierarchical path.
- Page object IDs are never used for component property writes.
- Every Active Design write is read back immediately. A batch write restores
  already-changed values when readback fails. Every Offline Design write is
  saved and then re-read by a fresh `tclsh.exe` process before publication.
- Active Design writes never save. Offline Design writes persist only the
  requested occurrence properties and never modify topology.
- The runtime descriptor and bearer token remain governed by the bridge's
  existing localhost security model; see [security.md](security.md).

The stdio implementation supports both the legacy initialization-based MCP
revisions (`2024-11-05` through `2025-11-25`) and the stateless
`2026-07-28` revision, allowing current and older agent clients to connect.

For a non-default runtime descriptor, append:

```text
--runtime-file C:\path\to\capture_tcl_bridge.json
```

Offline configuration options are:

```text
--cadence-root C:\Cadence\SPB_17.4
--offline-read-timeout 60
--offline-write-timeout 120
```

Each timeout applies to one isolated Cadence process. A timeout terminates that
process tree and discards staging; an unverified output is never published.
