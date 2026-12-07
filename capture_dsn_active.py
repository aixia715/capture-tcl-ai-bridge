"""Active Design operations for the design already open in OrCAD Capture.

Scripts come from ``capture_tcl.ActiveDesign``. They assign
``set design [GetActiveDesign]``, return the payload as the Tcl result, and
do not save or open a session. Circuit analysis runs in ``capture_circuit``
after that payload is parsed. No Cadence process is started here.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Callable, Sequence

from capture_dsn_vendor import CaptureDsnError, ensure_import_path


ensure_import_path()

from capture_circuit.diff import diff_netlists  # noqa: E402
from capture_circuit.netlist import assemble_netlist, load_netlist  # noqa: E402
from capture_circuit.patterns import scan_netlist  # noqa: E402
from capture_circuit.subckt import build_subckt  # noqa: E402
from capture_circuit.trace import (  # noqa: E402
    TraceRequest,
    parse_through,
    resolve_start,
    trace_netlist,
)
from capture_tcl import (  # noqa: E402
    BOM_PROPERTIES,
    ActiveDesign,
    HeadlessDsnError,
    _bom_watch_names,
    build_bom_read_script,
    build_bom_set_script,
    build_netlist_script,
    build_set_script,
    normalize_bom_changes,
    parse_bom_read,
    parse_read_result,
    render_script,
)


ExecuteScript = Callable[[str], str]

# The bom-set body validates every group before the first property write.
# These prefixes mean the live design was not modified.
_PRE_WRITE_MARKERS = ("COMPONENT_NOT_FOUND:", "BOM_GROUP_AMBIGUOUS:")
_SESSION_MARKERS = (
    "SaveDesign",
    "SaveDesignAs",
    "DboTclHelper_sCreateSession",
    "DboTclHelper_sDeleteSession",
    "GetDesignAndSchematics",
    "RemoveLib",
)


class ActiveDesignClient:
    """Run capture_tcl operations against the design open in Capture."""

    def __init__(self, execute: ExecuteScript) -> None:
        self.execute = execute

    def run(self, operation: str) -> str:
        script = render_script(operation, ActiveDesign())
        for marker in _SESSION_MARKERS:
            if marker in script:
                raise CaptureDsnError(
                    "Refusing to run an Active Design script that saves or opens a session."
                )
        return self.execute(script)

    def read_bom(
        self,
        *,
        refdes: Sequence[str] | None = None,
        extra_properties: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        extra = list(extra_properties or [])
        raw = self._read_raw(extra)
        try:
            return parse_bom_read(raw, refdes=refdes, extra_properties=extra)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error

    def set_bom(
        self,
        changes: Any,
        *,
        watch: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Apply a bom-set, then read every change back.

        ``build_bom_set_script`` readbacks each write inside the Tcl program
        but does not restore earlier writes when a later one fails. A live
        session cannot discard a staging file, so this client snapshots the
        targeted properties first and, after any post-write failure or a
        readback mismatch, writes the previous values back.
        """

        try:
            normalized = normalize_bom_changes(changes)
            watch_names = _bom_watch_names(list(watch) if watch is not None else None)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error
        extra = _extra_names(normalized, watch_names)
        before_raw = self._read_raw(extra)
        before = _parsed(before_raw, extra)
        try:
            self.run(build_bom_set_script(normalized, watch_names))
        except CaptureDsnError as error:
            if any(marker in str(error) for marker in _PRE_WRITE_MARKERS):
                raise
            restore = self._restore(before, normalized, extra)
            raise CaptureDsnError(f"{error}\n{restore}") from error
        after_raw = self._read_raw(extra)
        after = _parsed(after_raw, extra)
        problems = _mismatches(before, after, normalized, watch_names)
        if problems:
            restore = self._restore(before, normalized, extra)
            raise CaptureDsnError(
                "Live readback did not match the requested BOM changes: "
                + "; ".join(problems)
                + "\n"
                + restore
            )
        try:
            grouped = parse_bom_read(
                after_raw, refdes=list(normalized), extra_properties=extra
            )
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error
        return {"saved": False, **grouped}

    def extract_netlist(self) -> dict[str, Any]:
        raw = self.run(build_netlist_script())
        try:
            # A live session has no DSN hash. Callers that need a file
            # revision use the offline netlist command.
            return assemble_netlist(raw, dsn="active", sha256="")
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error

    def trace(self, netlist: dict[str, Any], request: TraceRequest) -> dict[str, Any]:
        try:
            return trace_netlist(netlist, request)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error

    def subckt(
        self, netlist: dict[str, Any], request: TraceRequest, *, name: str = "traced"
    ) -> dict[str, Any]:
        try:
            traced, spice = build_subckt(netlist, request, name=name)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error
        return {"trace": traced, "spice": spice}

    def patterns(self, netlist: dict[str, Any]) -> dict[str, Any]:
        try:
            return scan_netlist(netlist)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error

    def diff(self, old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
        try:
            return diff_netlists(old, new)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error

    def _read_raw(self, extra: Sequence[str]) -> str:
        return self.run(build_bom_read_script(extra))

    def _restore(
        self,
        before: dict[str, Any],
        normalized: dict[str, dict[str, Any]],
        extra: Sequence[str],
    ) -> str:
        try:
            current = _parsed(self._read_raw(extra), extra)
        except CaptureDsnError as error:
            return f"Rollback could not re-read the design: {error}"
        actions = restore_plan(before, current, normalized)
        failures: list[str] = []
        for action in actions:
            try:
                if action["op"] == "bom-set":
                    self.run(build_bom_set_script(normalize_bom_changes(action["changes"])))
                else:
                    self.run(
                        build_set_script(
                            action["refdes"],
                            action["path"],
                            action["property_name"],
                            action["value"],
                            action["object_id"],
                        )
                    )
            except (CaptureDsnError, HeadlessDsnError) as error:
                failures.append(str(error))
        try:
            final = _parsed(self._read_raw(extra), extra)
        except CaptureDsnError as error:
            return f"Rollback was attempted but the design could not be re-read: {error}"
        remaining = _restore_remaining(before, final, normalized)
        if failures or remaining:
            detail = "; ".join(failures + remaining)
            return f"Rollback incomplete: {detail}"
        return "Rolled back every live BOM change to its previous value."


def restore_plan(
    before: dict[str, Any],
    current: dict[str, Any],
    normalized: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Describe the library calls that put a partial live write back.

    A property that should be absent on every symbol of a refdes is deleted
    with ``build_bom_set_script``. Mixed presence is deleted for the refdes
    and then set back per object id, because the library has no per-symbol
    delete. Uniform values use one bom-set. Divergent values use
    ``build_set_script``, which resolves exactly one component.
    """

    current_map = {_symbol_key(item): item for item in current["components"]}
    actions: list[dict[str, Any]] = []
    for refdes, change in normalized.items():
        symbols = [
            item for item in before["components"] if item["occurrence"]["refdes"] == refdes
        ]
        touched = list(change["properties"]) + list(change["delete_properties"])
        bom_properties: dict[str, str] = {}
        bom_deletes: list[str] = []
        per_symbol: list[dict[str, Any]] = []
        for name in touched:
            desired = [item["properties"][name] for item in symbols]
            now = [_current_property(current_map, item, name) for item in symbols]
            if desired == now:
                continue
            if desired and all(not item["present"] for item in desired):
                bom_deletes.append(name)
                continue
            present_values = [item["value"] for item in desired if item["present"]]
            if (
                desired
                and len(present_values) == len(desired)
                and len(set(present_values)) == 1
            ):
                bom_properties[name] = present_values[0]
                continue
            if any(not item["present"] for item in desired) and any(
                item["present"] for item in now
            ):
                bom_deletes.append(name)
            for item, want in zip(symbols, desired):
                if not want["present"]:
                    continue
                if _current_property(current_map, item, name) == want and name not in bom_deletes:
                    continue
                per_symbol.append(
                    {
                        "op": "set",
                        "refdes": refdes,
                        "path": item["occurrence"]["path"],
                        "object_id": item["page_instance"]["object_id"],
                        "property_name": name,
                        "value": want["value"],
                    }
                )
        change_body: dict[str, Any] = {"refdes": refdes}
        if bom_properties:
            change_body["properties"] = bom_properties
        if bom_deletes:
            change_body["delete_properties"] = bom_deletes
        if len(change_body) > 1:
            actions.append({"op": "bom-set", "changes": [change_body]})
        actions.extend(per_symbol)
    return actions


def _symbol_key(item: dict[str, Any]) -> tuple[str, str, int]:
    return (
        item["occurrence"]["refdes"],
        item["occurrence"]["path"],
        item["page_instance"]["object_id"],
    )


def _current_property(
    current_map: dict[tuple[str, str, int], dict[str, Any]],
    item: dict[str, Any],
    name: str,
) -> dict[str, Any]:
    current = current_map.get(_symbol_key(item))
    if current is None:
        return {"present": False}
    return current["properties"].get(name, {"present": False})


def _extra_names(
    normalized: dict[str, dict[str, Any]], watch: Sequence[str]
) -> list[str]:
    names: list[str] = []
    for change in normalized.values():
        for name in list(change["properties"]) + list(change["delete_properties"]):
            if name not in BOM_PROPERTIES and name not in names:
                names.append(name)
    for name in watch:
        if name not in BOM_PROPERTIES and name not in names:
            names.append(name)
    return names


def _parsed(raw: str, extra: Sequence[str]) -> dict[str, Any]:
    names = list(BOM_PROPERTIES) + [name for name in extra if name not in BOM_PROPERTIES]
    try:
        parsed = parse_read_result(raw, names)
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error
    if parsed["truncated"]:
        raise CaptureDsnError("BOM_INCOMPLETE: refusing truncated design data.")
    return parsed


def _mismatches(
    before: dict[str, Any],
    after: dict[str, Any],
    normalized: dict[str, dict[str, Any]],
    watch: Sequence[str],
) -> list[str]:
    before_map = {_symbol_key(item): item for item in before["components"]}
    after_map = {_symbol_key(item): item for item in after["components"]}
    problems: list[str] = []
    if set(before_map) != set(after_map):
        problems.append("symbol identities changed during the live write")
    for refdes, change in normalized.items():
        symbols = [item for item in before["components"] if item["occurrence"]["refdes"] == refdes]
        if not symbols:
            problems.append(f"COMPONENT_NOT_FOUND: {refdes}")
            continue
        for item in symbols:
            current = after_map.get(_symbol_key(item))
            if current is None:
                problems.append(f"{refdes} disappeared during the live write")
                continue
            for name, value in change["properties"].items():
                if current["properties"].get(name) != {"present": True, "value": value}:
                    problems.append(f"{refdes} {name} readback mismatch")
            for name in change["delete_properties"]:
                if current["properties"].get(name, {}).get("present") is not False:
                    problems.append(f"{refdes} {name} was not deleted")
            for name in watch:
                if current["properties"].get(name) != item["properties"].get(name):
                    problems.append(f"{refdes} watch {name} changed")
    return problems


def _restore_remaining(
    before: dict[str, Any],
    final: dict[str, Any],
    normalized: dict[str, dict[str, Any]],
) -> list[str]:
    final_map = {_symbol_key(item): item for item in final["components"]}
    remaining: list[str] = []
    for refdes, change in normalized.items():
        touched = list(change["properties"]) + list(change["delete_properties"])
        for item in before["components"]:
            if item["occurrence"]["refdes"] != refdes:
                continue
            for name in touched:
                if _current_property(final_map, item, name) != item["properties"][name]:
                    remaining.append(f"{refdes} {name} still differs from the previous value")
    return remaining


def trace_request_from_arguments(arguments: dict[str, Any]) -> TraceRequest:
    try:
        through = [parse_through(item) for item in arguments.get("through") or []]
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error
    depth = arguments.get("depth", 16)
    if type(depth) is not int or depth < 0:
        raise CaptureDsnError("depth must be an integer greater than or equal to zero.")
    direction = arguments.get("direction") or "any"
    if direction not in {"any", "downstream"}:
        raise CaptureDsnError("direction must be any or downstream.")
    start = arguments.get("start")
    if not isinstance(start, str) or not start:
        raise CaptureDsnError("start is required.")
    pin = arguments.get("pin")
    if pin is not None and not isinstance(pin, str):
        raise CaptureDsnError("pin must be a string.")
    # resolve_start needs the netlist. REF:PIN is accepted when pin is omitted.
    if pin is None and ":" not in start:
        raise CaptureDsnError("pin is required when start is not REF:PIN.")
    return TraceRequest(
        start=start,
        pin=pin or "",
        depth=depth,
        through=through,
        until=arguments.get("until"),
        stop_refs=list(arguments.get("stop_refs") or []),
        auto_through=arguments.get("auto_through") is True,
        allow_draft=arguments.get("allow_draft") is True,
        direction=direction,
    )


def resolve_trace_request(netlist: dict[str, Any], request: TraceRequest) -> TraceRequest:
    try:
        start, pin = resolve_start(netlist, request.start, request.pin or None)
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error
    return TraceRequest(
        start=start,
        pin=pin,
        depth=request.depth,
        through=request.through,
        until=request.until,
        stop_refs=request.stop_refs,
        auto_through=request.auto_through,
        allow_draft=request.allow_draft,
        direction=request.direction,
        cables=request.cables,
    )


def load_netlist_document(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            return load_netlist(value)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error
    if isinstance(value, dict):
        return value
    raise CaptureDsnError("netlist must be a JSON object or a filesystem path.")


ACTIVE_CLI_COMMANDS = (
    "bom-read",
    "bom-set",
    "netlist",
    "trace",
    "subckt",
    "patterns",
    "diff",
)


def build_active_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="capture_tcl_cli.py")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--runtime-file", type=Path)
    subparsers = parser.add_subparsers(dest="command", required=True)

    bom_read = subparsers.add_parser("bom-read")
    bom_read.add_argument("--refdes", action="append")
    bom_read.add_argument("--property", action="append", dest="properties")

    bom_set = subparsers.add_parser("bom-set")
    bom_set.add_argument("--changes", type=Path, required=True)
    bom_set.add_argument("--watch", action="append")

    netlist = subparsers.add_parser("netlist")
    netlist.add_argument("--output", type=Path)

    for name in ("trace", "subckt"):
        command = subparsers.add_parser(name)
        command.add_argument("--netlist", type=Path)
        command.add_argument("--from", dest="start", required=True)
        command.add_argument("--pin")
        command.add_argument("--depth", type=int, default=16)
        command.add_argument("--through", action="append", default=[])
        command.add_argument("--until")
        command.add_argument("--stop-ref", action="append", dest="stop_refs", default=[])
        command.add_argument("--auto-through", action="store_true")
        command.add_argument("--allow-draft", action="store_true")
        command.add_argument("--direction", default="any")
        command.add_argument("--output", type=Path)
        if name == "subckt":
            command.add_argument("--name", default="traced")

    patterns = subparsers.add_parser("patterns")
    patterns.add_argument("patterns_command", choices=("scan",))
    patterns.add_argument("--netlist", type=Path)

    diff = subparsers.add_parser("diff")
    diff.add_argument("old", type=Path)
    diff.add_argument("new", type=Path)
    return parser


def run_active_cli(argv: Sequence[str], execute: ExecuteScript | None) -> int:
    """Run one Active Design command.

    ``execute`` receives a rendered Tcl script and returns its Tcl result.
    Commands that only need a netlist file do not call it.
    """

    parser = build_active_parser()
    try:
        arguments = parser.parse_args(list(argv))
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    client = ActiveDesignClient(execute or _missing_execute)
    try:
        if arguments.command == "bom-read":
            value = client.read_bom(
                refdes=arguments.refdes, extra_properties=arguments.properties
            )
            _emit(value, as_json=True)
        elif arguments.command == "bom-set":
            payload = json.loads(arguments.changes.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or "changes" not in payload:
                raise CaptureDsnError("changes JSON must be an object with changes.")
            value = client.set_bom(payload["changes"], watch=arguments.watch)
            _emit(value, as_json=True)
        elif arguments.command == "netlist":
            value = client.extract_netlist()
            _write_optional(arguments.output, value)
            _emit(value, as_json=True)
        elif arguments.command == "diff":
            value = client.diff(load_netlist(arguments.old), load_netlist(arguments.new))
            _emit(value, as_json=arguments.json or True)
        elif arguments.command == "patterns":
            netlist = _netlist_for_cli(client, arguments.netlist)
            value = client.patterns(netlist)
            _emit(value, as_json=True)
        elif arguments.command == "trace":
            netlist = _netlist_for_cli(client, arguments.netlist)
            request = resolve_trace_request(
                netlist, trace_request_from_arguments(vars(arguments))
            )
            value = client.trace(netlist, request)
            _write_optional(arguments.output, value)
            _emit(value, as_json=True)
        elif arguments.command == "subckt":
            netlist = _netlist_for_cli(client, arguments.netlist)
            request = resolve_trace_request(
                netlist, trace_request_from_arguments(vars(arguments))
            )
            value = client.subckt(netlist, request, name=arguments.name)
            if arguments.output is not None:
                arguments.output.write_text(value["spice"], encoding="utf-8")
            sys.stdout.write(value["spice"])
        else:
            raise CaptureDsnError(f"Unknown command {arguments.command}.")
    except (CaptureDsnError, HeadlessDsnError, OSError, UnicodeError, json.JSONDecodeError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 1
    return 0


def _missing_execute(_script: str) -> str:
    raise CaptureDsnError("The Capture bridge is not connected.")


def _netlist_for_cli(client: ActiveDesignClient, path: Path | None) -> dict[str, Any]:
    if path is None:
        return client.extract_netlist()
    return load_netlist(path)


def _emit(value: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        return
    sys.stdout.write(json.dumps(value, ensure_ascii=False) + "\n")


def _write_optional(path: Path | None, value: dict[str, Any]) -> None:
    if path is None:
        return
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
