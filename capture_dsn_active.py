"""Active Design operations for the design already open in OrCAD Capture.

Scripts come from ``capture_tcl.ActiveDesign``. They assign
``set design [GetActiveDesign]``, return the payload as the Tcl result, and
do not save or open a session. Circuit analysis runs in ``capture_circuit``
after that payload is parsed. No Cadence process is started here.
"""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Sequence

from capture_dsn_vendor import CaptureDsnError, ensure_import_path


ensure_import_path()

from capture_circuit.commands import _annotate, _reject_output, _write_output  # noqa: E402
from capture_circuit.diff import diff_netlists  # noqa: E402
from capture_circuit.library import (  # noqa: E402
    FrontMatterError,
    _section,
    audit_placeholders,
    check_parts,
    check_patterns,
    default_parts_dir,
    default_patterns_dir,
    load_parts,
    load_patterns,
    normalize_part_token,
)
from capture_circuit.netlist import assemble_netlist, load_netlist  # noqa: E402
from capture_circuit.patterns import scan_netlist  # noqa: E402
from capture_circuit.subckt import build_subckt  # noqa: E402
from capture_circuit.trace import (  # noqa: E402
    TraceRequest,
    parse_cables,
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

    def trace(
        self,
        netlist: dict[str, Any],
        request: TraceRequest,
        *,
        parts_dir: str | None = None,
        part_maps: Sequence[str] | None = None,
        patterns_dir: str | None = None,
    ) -> dict[str, Any]:
        try:
            library = analysis_library(request, parts_dir, part_maps)
            traced = trace_netlist(netlist, request, library=library)
            annotate_traced(traced, netlist, patterns_dir)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error
        return traced

    def subckt(
        self,
        netlist: dict[str, Any],
        request: TraceRequest,
        *,
        name: str = "traced",
        parts_dir: str | None = None,
        part_maps: Sequence[str] | None = None,
        patterns_dir: str | None = None,
    ) -> dict[str, Any]:
        try:
            library = analysis_library(request, parts_dir, part_maps)
            traced, spice = build_subckt(netlist, request, name=name, library=library)
            annotate_traced(traced, netlist, patterns_dir)
        except HeadlessDsnError as error:
            raise CaptureDsnError(str(error)) from error
        return {"trace": traced, "spice": spice}

    def patterns(
        self, netlist: dict[str, Any], *, patterns_dir: str | None = None
    ) -> dict[str, Any]:
        try:
            if patterns_dir:
                docs = load_patterns(directory_argument(patterns_dir, "patterns_dir"))
                return scan_netlist(netlist, docs)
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
    until = arguments.get("until")
    if until is not None and not isinstance(until, str):
        raise CaptureDsnError("until must be a string.")
    return TraceRequest(
        start=start,
        pin=pin or "",
        depth=depth,
        through=through,
        until=until,
        stop_refs=list(arguments.get("stop_refs") or []),
        auto_through=arguments.get("auto_through") is True,
        allow_draft=arguments.get("allow_draft") is True,
        direction=direction,
        cables=cables_from_arguments(arguments),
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


def directory_argument(value: str | None, name: str) -> Path | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CaptureDsnError(f"{name} must be a nonempty string.")
    return Path(value).expanduser()


def part_map_argument(value: Any) -> list[str]:
    if value is None:
        return []
    if type(value) is not list:
        raise CaptureDsnError("part_map must be an array of GLOB=PART strings.")
    maps: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or "=" not in item:
            raise CaptureDsnError(
                "part_map entries must look like GLOB=PART, for example 'WCJC/MUX*/U4*=ADG411'."
            )
        pattern, part = item.split("=", 1)
        if not pattern.strip() or not part.strip():
            raise CaptureDsnError(
                "part_map entries must look like GLOB=PART, for example 'WCJC/MUX*/U4*=ADG411'."
            )
        maps.append(item.strip())
    return maps


def cables_from_arguments(arguments: dict[str, Any]) -> list[Any]:
    raw = arguments.get("cables_path")
    if raw is None:
        raw = arguments.get("cables")
    if raw is None:
        return []
    if not isinstance(raw, str) or not raw.strip():
        raise CaptureDsnError("cables_path must be a nonempty string.")
    try:
        text = Path(raw).expanduser().read_text(encoding="utf-8")
        return parse_cables(text)
    except (OSError, UnicodeError) as error:
        raise CaptureDsnError(f"Could not read cables file: {error}") from error
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error


def analysis_library(
    request: TraceRequest,
    parts_dir: str | None,
    part_maps: Sequence[str] | None,
) -> Any:
    """Load parts the way ``commands._trace_or_subckt`` does.

    ``auto_through``, an explicit parts directory, or any ``GLOB=PART`` map
    reads ``parts/*.md`` and ``_map.yaml``. Otherwise the trace gets no library
    and part-doc hops stay disabled.
    """

    maps = part_map_argument(list(part_maps) if part_maps is not None else None)
    folder = directory_argument(parts_dir, "parts_dir")
    if not request.auto_through and folder is None and not maps:
        return None
    try:
        return load_parts(folder or default_parts_dir(), part_maps=maps)
    except FrontMatterError as error:
        raise CaptureDsnError(str(error)) from error


def annotate_traced(
    traced: dict[str, Any],
    netlist: dict[str, Any],
    patterns_dir: str | None = None,
) -> None:
    """Fill ``patterns`` and re-render ``summary`` with the CLI annotator."""

    folder = directory_argument(patterns_dir, "patterns_dir") or default_patterns_dir()
    try:
        patterns = load_patterns(folder)
    except FrontMatterError as error:
        raise CaptureDsnError(str(error)) from error
    _annotate(traced, netlist, patterns)


def netlist_text(document: dict[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def netlist_fingerprint(document: dict[str, Any]) -> dict[str, Any]:
    encoded = netlist_text(document).encode("utf-8")
    return {
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _source_forbid(document: dict[str, Any]) -> Path | None:
    source = document.get("source") if isinstance(document.get("source"), dict) else {}
    dsn = source.get("dsn") if isinstance(source, dict) else None
    if not isinstance(dsn, str) or not dsn or dsn == "active":
        return None
    path = Path(dsn)
    if path.suffix.casefold() != ".dsn":
        return None
    return path


def default_netlist_cache_path(dsn_path: str) -> Path:
    """Stable temp JSON path for one DSN. The directory is created. Never a ``.dsn``."""

    if not isinstance(dsn_path, str) or not dsn_path.strip():
        raise CaptureDsnError("dsn_path must be a nonempty string.")
    identity = str(Path(dsn_path).expanduser())
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    stem = Path(dsn_path).stem
    safe = "".join(character if character.isalnum() or character in "-_" else "_" for character in stem)
    safe = (safe[:40] or "netlist")
    folder = Path(tempfile.gettempdir()) / "capture-tcl-ai-bridge" / "netlists"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{safe}-{digest}.json"


def netlist_output_target(path: str) -> str:
    """Absolute JSON path. A ``.dsn`` suffix or a missing parent directory is refused."""

    if not isinstance(path, str) or not path.strip():
        raise CaptureDsnError("output_path must be a nonempty string.")
    try:
        return str(_reject_output(path, forbid=None))
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error


def write_netlist_output(path: str, document: dict[str, Any]) -> dict[str, Any]:
    """Write a netlist JSON atomically. A ``.dsn`` path is refused."""

    if not isinstance(path, str) or not path.strip():
        raise CaptureDsnError("output_path must be a nonempty string.")
    fingerprint = netlist_fingerprint(document)
    forbid = _source_forbid(document)
    try:
        target = _reject_output(path, forbid=forbid)
        _write_output(path, netlist_text(document), forbid=forbid)
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error
    except OSError as error:
        raise CaptureDsnError(f"Could not write netlist: {error}") from error
    return {"path": str(target), "bytes": fingerprint["bytes"], "sha256": fingerprint["sha256"]}


def hierarchy_summary(node: dict[str, Any]) -> dict[str, Any]:
    """Blocks only. Primitive leaves are counted, not listed."""

    children = node.get("children") if isinstance(node.get("children"), list) else []
    blocks: list[dict[str, Any]] = []
    primitives = 0
    for child in children:
        if not isinstance(child, dict):
            continue
        if child.get("primitive") is True:
            primitives += 1
            continue
        blocks.append(hierarchy_summary(child))
    nested = sum(block["components"] for block in blocks)
    return {
        "path": node.get("path") or "",
        "name": node.get("name"),
        "reference": node.get("reference"),
        "page": node.get("page"),
        "components": primitives + nested,
        "blocks": blocks,
    }


def _netlist_counts(document: dict[str, Any]) -> dict[str, Any]:
    counts = document.get("counts")
    if isinstance(counts, dict):
        return dict(counts)
    components = document.get("components") if isinstance(document.get("components"), list) else []
    nets = document.get("nets") if isinstance(document.get("nets"), list) else []
    pins = 0
    for component in components:
        if isinstance(component, dict) and isinstance(component.get("pins"), list):
            pins += len(component["pins"])
    return {"components": len(components), "nets": len(nets), "pins": pins}


def _netlist_warnings(document: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    collisions = document.get("name_collisions")
    if isinstance(collisions, list) and collisions:
        warnings.append(f"{len(collisions)} refdes and net name collisions")
    duplicate = document.get("duplicate_pins")
    if isinstance(duplicate, list) and duplicate:
        warnings.append(f"{len(duplicate)} duplicated flat-net pin records")
    inconsistent = 0
    for component in document.get("components") or []:
        if isinstance(component, dict) and component.get("issues"):
            inconsistent += 1
    if inconsistent:
        warnings.append(f"{inconsistent} components have inconsistent symbol properties")
    return warnings


def compact_netlist_result(
    document: dict[str, Any],
    *,
    saved_path: str | None,
    include_netlist: bool,
    from_cache: bool,
) -> dict[str, Any]:
    """Counts, hierarchy summary, and the saved-file fingerprint.

    The full document is included only when ``include_netlist`` is true.
    ``includes_unsaved_edits`` is true for a live Capture extraction: the
    cache is the in-memory design, and this function never saves it.
    """

    source = document.get("source") if isinstance(document.get("source"), dict) else {}
    fingerprint = netlist_fingerprint(document)
    hierarchy = document.get("hierarchy") if isinstance(document.get("hierarchy"), dict) else {}
    live = source.get("dsn") == "active"
    if live:
        note = (
            "Live extraction of the design open in Capture, including unsaved in-memory edits. "
            "The design was not saved."
        )
    elif saved_path:
        note = "Netlist extracted from the DSN and written to saved_path. The DSN was not saved."
    else:
        note = "Netlist document. The design was not saved."
    result: dict[str, Any] = {
        "schema": "capture-dsn.netlist.summary.v1",
        "source": source,
        "counts": _netlist_counts(document),
        "hierarchy": hierarchy_summary(hierarchy),
        "warnings": _netlist_warnings(document),
        "saved_path": saved_path,
        "bytes": fingerprint["bytes"],
        "sha256": fingerprint["sha256"],
        "from_cache": from_cache,
        "includes_unsaved_edits": live,
        "note": note,
    }
    if include_netlist:
        result["netlist"] = document
    return result


def find_component(
    netlist: dict[str, Any], *, refdes: str | None, path: str | None
) -> dict[str, Any]:
    components = netlist.get("components")
    if not isinstance(components, list):
        raise CaptureDsnError("netlist components must be a list.")
    matches = []
    for component in components:
        if not isinstance(component, dict):
            continue
        if path is not None and component.get("path") != path:
            continue
        if refdes is not None and path is None and component.get("refdes") != refdes:
            continue
        if refdes is not None and path is not None and component.get("refdes") != refdes:
            continue
        if path is None and refdes is None:
            continue
        matches.append(component)
    label = path or refdes or ""
    if not matches:
        raise CaptureDsnError(f"COMPONENT_NOT_FOUND: {label}")
    if len(matches) > 1:
        paths = ", ".join(str(item.get("path")) for item in matches)
        raise CaptureDsnError(f"COMPONENT_NOT_UNIQUE: {refdes} matches {paths}")
    return matches[0]


def _mapped_part(library: Any, path: str | None) -> Any:
    """First ``_map.yaml`` / ``part_map`` hit. Same match rules as ``PartLibrary.lookup``."""

    if not path:
        return None
    leaf = path.split("/")[-1]
    for pattern, doc in library.maps:
        if "/" in pattern:
            matched = fnmatchcase(path, pattern)
        else:
            matched = fnmatchcase(path, pattern) or fnmatchcase(leaf, pattern)
        if matched:
            return doc
    return None


def _lookup_part_document(
    library: Any, *, model: str | None, value: str | None, path: str | None
) -> tuple[Any, str | None]:
    """Match ``PartLibrary.lookup``: path map, then Model, then Value.

    A Model or Value token matches a part name or an alias. An explicit
    refdes or path map wins over both.
    """

    mapped = _mapped_part(library, path)
    if mapped is not None:
        return mapped, "part_map"
    model_key = normalize_part_token(model)
    value_key = normalize_part_token(value)
    for key, label in ((model_key, "model"), (value_key, "value")):
        if not key or key not in library.by_token:
            continue
        doc = library.by_token[key]
        if normalize_part_token(doc.part) == key:
            return doc, label
        return doc, "alias"
    return None, None


def _no_part_doc(
    *,
    model: str | None,
    value: str | None,
    path: str | None,
    refdes: str | None,
) -> dict[str, Any]:
    return {
        "found": False,
        "status": "no doc",
        "part": None,
        "summary": None,
        "pins": None,
        "paths": None,
        "channels": None,
        "sections": None,
        "file": None,
        "matched_by": None,
        "model": model,
        "value": value,
        "path": path,
        "refdes": refdes,
        "message": "No part doc matches a part_map entry, Model, Value, or alias.",
    }


def read_part_document(
    *,
    model: str | None = None,
    value: str | None = None,
    path: str | None = None,
    refdes: str | None = None,
    parts_dir: str | None = None,
    part_maps: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Look up one part doc. A miss is ``status: "no doc"``, not an error."""

    maps = part_map_argument(list(part_maps) if part_maps is not None else None)
    folder = directory_argument(parts_dir, "parts_dir") or default_parts_dir()
    try:
        library = load_parts(folder, part_maps=maps)
    except FrontMatterError as error:
        raise CaptureDsnError(str(error)) from error
    doc, matched_by = _lookup_part_document(library, model=model, value=value, path=path)
    if doc is None:
        return _no_part_doc(model=model, value=value, path=path, refdes=refdes)
    try:
        device = _section(doc.body, "器件说明").strip()
        usage = _section(doc.body, "本设计中的用法").strip()
    except FrontMatterError as error:
        raise CaptureDsnError(str(error)) from error
    return {
        "found": True,
        "part": doc.part,
        "status": doc.status,
        "summary": doc.summary,
        "pins": doc.pins,
        "paths": doc.paths,
        "channels": doc.channels,
        "sections": {
            "device_description": device,
            "in_design_usage": usage,
        },
        "file": str(doc.path),
        "matched_by": matched_by,
        "model": model,
        "value": value,
        "path": path,
        "refdes": refdes,
    }


def check_part_library(
    *,
    netlist: dict[str, Any] | None = None,
    parts_dir: str | None = None,
    part_maps: Sequence[str] | None = None,
) -> dict[str, Any]:
    folder = directory_argument(parts_dir, "parts_dir")
    maps = part_map_argument(list(part_maps) if part_maps is not None else None)
    try:
        result = check_parts(folder, netlist=netlist, part_maps=maps)
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error
    return result.as_dict()


def audit_part_placeholders(
    netlist: dict[str, Any],
    *,
    parts_dir: str | None = None,
    part_maps: Sequence[str] | None = None,
) -> dict[str, Any]:
    folder = directory_argument(parts_dir, "parts_dir") or default_parts_dir()
    maps = part_map_argument(list(part_maps) if part_maps is not None else None)
    try:
        library = load_parts(folder, part_maps=maps)
        return audit_placeholders(netlist, library)
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error


def check_pattern_library(*, patterns_dir: str | None = None) -> dict[str, Any]:
    folder = directory_argument(patterns_dir, "patterns_dir")
    try:
        return check_patterns(folder).as_dict()
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error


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
        command.add_argument("--parts-dir")
        command.add_argument("--patterns-dir")
        command.add_argument("--part-map", action="append", dest="part_map", default=[])
        command.add_argument("--cables", dest="cables_path")
        command.add_argument("--output", type=Path)
        if name == "subckt":
            command.add_argument("--name", default="traced")

    patterns = subparsers.add_parser("patterns")
    patterns.add_argument("patterns_command", choices=("scan",))
    patterns.add_argument("--netlist", type=Path)
    patterns.add_argument("--dir", dest="patterns_dir")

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
            value = client.patterns(netlist, patterns_dir=arguments.patterns_dir)
            _emit(value, as_json=True)
        elif arguments.command == "trace":
            netlist = _netlist_for_cli(client, arguments.netlist)
            request = resolve_trace_request(
                netlist, trace_request_from_arguments(vars(arguments))
            )
            value = client.trace(netlist, request, **_analysis_kwargs(arguments))
            _write_optional(arguments.output, value)
            _emit(value, as_json=True)
        elif arguments.command == "subckt":
            netlist = _netlist_for_cli(client, arguments.netlist)
            request = resolve_trace_request(
                netlist, trace_request_from_arguments(vars(arguments))
            )
            value = client.subckt(
                netlist, request, name=arguments.name, **_analysis_kwargs(arguments)
            )
            if arguments.output is not None:
                _write_text_output(str(arguments.output), value["spice"])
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


def _analysis_kwargs(arguments: argparse.Namespace) -> dict[str, Any]:
    return {
        "parts_dir": arguments.parts_dir,
        "part_maps": list(arguments.part_map or []),
        "patterns_dir": arguments.patterns_dir,
    }


def _write_text_output(path: str, text: str) -> None:
    try:
        _write_output(path, text, forbid=None)
    except HeadlessDsnError as error:
        raise CaptureDsnError(str(error)) from error
    except OSError as error:
        raise CaptureDsnError(f"Could not write output: {error}") from error


def _write_optional(path: Path | None, value: dict[str, Any]) -> None:
    if path is None:
        return
    _write_text_output(str(path), json.dumps(value, ensure_ascii=False, indent=2) + "\n")
