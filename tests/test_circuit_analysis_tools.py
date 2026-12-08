"""GUI circuit-analysis parity with vendored capture-dsn-cli.

These tests never start Cadence. The mixer fixture is the vendored netlist,
and live extraction is stubbed on ActiveDesignClient.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import capture_mcp_server as mcp
from capture_dsn_active import (
    ActiveDesignClient,
    CaptureDsnError,
    read_part_document,
    resolve_trace_request,
    trace_request_from_arguments,
    write_netlist_output,
)
from capture_dsn_offline import OfflineDesignAdapter
from capture_dsn_vendor import ensure_import_path
from capture_mcp_server import InvalidToolArguments


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "vendor" / "capture-dsn-cli" / "tests" / "fixtures" / "mixer_netlist.json"
ensure_import_path()


def _netlist() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _request(arguments: dict):
    netlist = _netlist()
    return netlist, resolve_trace_request(netlist, trace_request_from_arguments(arguments))


def _client() -> ActiveDesignClient:
    return ActiveDesignClient(lambda _script: (_ for _ in ()).throw(AssertionError("bridge")))


def _call(server: mcp.CaptureMcpServer, name: str, arguments: dict) -> dict:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    result = response["result"]
    assert result.get("isError") is not True, result
    return result["structuredContent"]


def test_gui_trace_follows_one_part_doc_hop_on_the_mixer_fixture():
    client = _client()
    netlist, blocked_request = _request(
        {"start": "U1", "pin": "3", "auto_through": True}
    )
    blocked = client.trace(netlist, blocked_request)
    assert blocked["hops"] == []
    assert blocked["missing_part_docs"] == []
    assert blocked["skipped_hops"][0]["part"] == "HSP206"

    _netlist_again, followed_request = _request(
        {"start": "U1", "pin": "3", "auto_through": True, "allow_draft": True}
    )
    followed = client.trace(netlist, followed_request)
    part_doc_hops = [hop for hop in followed["hops"] if hop["source"] == "part-doc"]
    assert len(part_doc_hops) == 1
    assert part_doc_hops[0]["part"] == "HSP206"
    assert "HSP206" not in {item.get("model") for item in followed["missing_part_docs"]}

    subckt = client.subckt(netlist, followed_request, name="mixer")
    assert [hop["source"] for hop in subckt["trace"]["hops"] if hop["source"] == "part-doc"] == [
        "part-doc"
    ]
    assert ".subckt mixer" in subckt["spice"]


def test_gui_trace_and_subckt_annotate_patterns_on_the_path():
    client = _client()
    netlist, request = _request({"start": "U3", "pin": "4"})
    traced = client.trace(netlist, request)
    assert traced["patterns"][0]["refdes"] == "R10"
    assert "疑似闩锁限流电阻" in traced["summary"]
    subckt = client.subckt(netlist, request, name="supply")
    assert subckt["trace"]["patterns"][0]["refdes"] == "R10"
    assert "疑似闩锁限流电阻" in subckt["trace"]["summary"]


def test_read_part_doc_lookup_order_and_no_doc():
    found = read_part_document(model="HSP206")
    assert found["found"] is True
    assert found["part"] == "HSP206"
    assert found["status"] == "draft"
    assert found["matched_by"] == "model"
    assert found["pins"]["3"]["name"] == "RF"
    assert found["paths"]
    assert found["channels"] == []
    assert found["sections"]["device_description"]
    assert found["sections"]["in_design_usage"]
    assert found["file"].endswith("HSP206.md")

    alias = read_part_document(model="HSP-206")
    assert alias["part"] == "HSP206"
    assert alias["matched_by"] == "alias"

    # Same order as PartLibrary.lookup: Model (including alias) before Value.
    preferred = read_part_document(model="DG411", value="HSP206", path="WCJC/MUX1/U4")
    assert preferred["part"] == "ADG411"
    assert preferred["matched_by"] == "alias"
    mapped = read_part_document(
        model="UNKNOWN",
        value="UNKNOWN",
        path="WCJC/MUX1/U4",
        part_maps=["WCJC/MUX*/U4*=ADG411"],
    )
    assert mapped["part"] == "ADG411"
    assert mapped["matched_by"] == "part_map"

    missing = read_part_document(model="NOT-A-PART")
    assert missing["found"] is False
    assert missing["status"] == "no doc"
    assert missing["file"] is None

    netlist = _netlist()
    from capture_dsn_active import find_component

    component = find_component(netlist, refdes="U1", path=None)
    by_ref = read_part_document(
        model=component["model"], value=component["value"], path=component["path"], refdes="U1"
    )
    assert by_ref["part"] == "HSP206"
    assert by_ref["path"] == "RF_CHAIN/U1"


def test_write_netlist_output_is_atomic_and_refuses_dsn(tmp_path: Path):
    document = _netlist()
    target = tmp_path / "live.json"
    saved = write_netlist_output(str(target), document)
    encoded = target.read_bytes()
    assert Path(saved["path"]).resolve() == target.resolve()
    assert saved["bytes"] == len(encoded)
    assert saved["sha256"] == hashlib.sha256(encoded).hexdigest()
    assert json.loads(encoded.decode("utf-8"))["schema"] == "capture-dsn.netlist.v1"
    assert not (tmp_path / ".live.json.tmp").exists()

    with pytest.raises(CaptureDsnError, match="DSN"):
        write_netlist_output(str(tmp_path / "board.DSN"), document)
    with pytest.raises(CaptureDsnError, match="DSN"):
        write_netlist_output(str(tmp_path / "board.dsn"), document)


def test_mcp_extract_is_compact_until_include_netlist(monkeypatch, tmp_path: Path):
    document = _netlist()
    calls = {"n": 0}

    def extract(self):
        calls["n"] += 1
        return document

    monkeypatch.setattr(ActiveDesignClient, "extract_netlist", extract)
    server = mcp.CaptureMcpServer(tmp_path / "runtime.json")
    compact = _call(server, "capture_extract_netlist", {})
    assert compact["schema"] == "capture-dsn.netlist.summary.v1"
    assert "netlist" not in compact
    assert compact["counts"]["components"] == len(document["components"])
    assert compact["counts"]["nets"] == len(document["nets"])
    assert [block["name"] for block in compact["hierarchy"]["blocks"]] == ["RF_CHAIN", "IF_AMP"]
    assert compact["saved_path"] is None
    assert compact["bytes"] > 0
    assert len(compact["sha256"]) == 64
    assert compact["from_cache"] is False
    assert "not saved" in compact["note"]

    destination = tmp_path / "saved.json"
    saved = _call(
        server,
        "capture_extract_netlist",
        {"output_path": str(destination), "include_netlist": True, "refresh": False},
    )
    assert calls["n"] == 1
    assert saved["from_cache"] is True
    assert saved["netlist"]["schema"] == "capture-dsn.netlist.v1"
    assert destination.is_file()
    assert saved["sha256"] == hashlib.sha256(destination.read_bytes()).hexdigest()

    refused = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "capture_extract_netlist",
                "arguments": {"output_path": str(tmp_path / "nope.dsn"), "refresh": False},
            },
        }
    )
    assert refused["result"]["isError"] is True
    assert "DSN" in refused["result"]["content"][0]["text"]


def test_live_netlist_cache_is_reused_until_refresh(monkeypatch, tmp_path: Path):
    document = _netlist()
    calls = {"n": 0}

    def extract(self):
        calls["n"] += 1
        return document

    monkeypatch.setattr(ActiveDesignClient, "extract_netlist", extract)
    server = mcp.CaptureMcpServer(tmp_path / "runtime.json")
    arguments = {"start": "U1", "pin": "3", "auto_through": True, "allow_draft": True}
    first = _call(server, "capture_trace_circuit", arguments)
    second = _call(server, "capture_trace_circuit", arguments)
    assert calls["n"] == 1
    assert len([hop for hop in first["hops"] if hop["source"] == "part-doc"]) == 1
    assert second["hops"] == first["hops"]
    _call(server, "capture_trace_circuit", {**arguments, "refresh": True})
    assert calls["n"] == 2
    _call(server, "capture_trace_circuit", {**arguments, "netlist": document, "refresh": True})
    assert calls["n"] == 2


def test_trace_parameters_have_descriptions_and_summary_format(monkeypatch, tmp_path: Path):
    described = (
        "start",
        "pin",
        "depth",
        "through",
        "until",
        "stop_refs",
        "direction",
        "auto_through",
        "allow_draft",
        "parts_dir",
        "part_map",
        "patterns_dir",
        "cables_path",
        "output_path",
    )
    for tool in (mcp.TRACE_TOOL, mcp.SUBCKT_TOOL, mcp.OFFLINE_TRACE_TOOL, mcp.OFFLINE_SUBCKT_TOOL):
        properties = tool["inputSchema"]["properties"]
        for name in described:
            assert properties[name]["description"], name
        assert "REF:PIN" in properties["start"]["description"]
        assert "16" in properties["depth"]["description"]
        assert "REF:PIN_IN-PIN_OUT" in properties["through"]["description"]
        assert "verified" in properties["auto_through"]["description"]
    for tool in (mcp.TRACE_TOOL, mcp.SUBCKT_TOOL):
        assert "unsaved" in tool["inputSchema"]["properties"]["refresh"]["description"]
    instructions = mcp.CaptureMcpServer._instructions()
    for phrase in (
        "output_path",
        "unsaved",
        "auto_through",
        "allow_draft",
        "0R",
        "hints",
        "occurrence path",
        "never save",
    ):
        assert phrase in instructions

    document = _netlist()
    monkeypatch.setattr(ActiveDesignClient, "extract_netlist", lambda self: document)
    server = mcp.CaptureMcpServer(tmp_path / "runtime.json")
    summary = _call(
        server,
        "capture_trace_circuit",
        {"netlist": document, "start": "U3", "pin": "4", "format": "summary"},
    )
    assert summary["format"] == "summary"
    assert "疑似闩锁限流电阻" in summary["summary"]
    assert "elements" not in summary
    scanned = _call(
        server,
        "capture_scan_patterns",
        {"netlist": document, "format": "summary"},
    )
    assert "疑似闩锁限流电阻" in scanned["summary"]
    diff = _call(
        server,
        "capture_diff_netlists",
        {"old": document, "new": document, "format": "summary"},
    )
    assert diff["format"] == "summary"
    assert "网表差异" in diff["markdown"]


def test_part_tools_on_the_gui_path(monkeypatch, tmp_path: Path):
    document = json.loads(json.dumps(_netlist()))
    for component in document["components"]:
        if component["path"] == "IF_AMP/U3":
            component["model"] = None
            component["value"] = "TBD"
    monkeypatch.setattr(ActiveDesignClient, "extract_netlist", lambda self: (_ for _ in ()).throw(AssertionError("live")))
    server = mcp.CaptureMcpServer(tmp_path / "runtime.json")
    doc = _call(
        server,
        "capture_read_part_doc",
        {"netlist": document, "refdes": "U1"},
    )
    assert doc["part"] == "HSP206"
    assert doc["status"] == "draft"
    missing = _call(server, "capture_read_part_doc", {"model": "NOT-A-PART"})
    assert missing["status"] == "no doc"
    checked = _call(server, "capture_parts_check", {})
    assert checked["ok"] is True
    assert checked["errors"] == []
    patterns = _call(server, "capture_patterns_check", {})
    assert patterns["ok"] is True
    audit = _call(server, "capture_parts_audit", {"netlist": document})
    assert audit["schema"] == "capture-dsn.parts-audit.v1"
    assert audit["placeholders"][0]["path"] == "IF_AMP/U3"
    offline = _call(
        server,
        "capture_offline_parts_check",
        {"part_map": ["U9=HSP206"]},
    )
    assert offline["ok"] is True


def test_offline_trace_argv_forwards_library_cables_and_subckt_options():
    seen: dict[str, list[str]] = {}

    def runner(argv, timeout):
        seen["argv"] = list(argv)
        if "subckt" in argv:
            return SimpleNamespace(returncode=0, stdout="* spice\n", stderr="")
        return SimpleNamespace(returncode=0, stdout='{"summary": "ok"}\n', stderr="")

    adapter = OfflineDesignAdapter(runner=runner)
    adapter.trace(
        {
            "netlist_path": "netlist.json",
            "start": "U1",
            "pin": "3",
            "parts_dir": "C:/parts",
            "part_map": ["U1=HSP206"],
            "patterns_dir": "C:/patterns",
            "cables_path": "C:/cables.yaml",
            "auto_through": True,
        }
    )
    argv = seen["argv"]
    assert argv[argv.index("--parts-dir") + 1] == "C:/parts"
    assert argv[argv.index("--part-map") + 1] == "U1=HSP206"
    assert argv[argv.index("--patterns-dir") + 1] == "C:/patterns"
    assert argv[argv.index("--cables") + 1] == "C:/cables.yaml"
    assert "--auto-through" in argv

    adapter.subckt(
        {
            "netlist_path": str(FIXTURE),
            "start": "U1",
            "pin": "3",
            "auto_through": True,
            "allow_draft": True,
            "direction": "downstream",
            "stop_refs": ["U3"],
        }
    )
    argv = seen["argv"]
    assert "--auto-through" in argv
    assert "--allow-draft" in argv
    assert argv[argv.index("--direction") + 1] == "downstream"
    assert argv[argv.index("--stop-ref") + 1] == "U3"


def test_offline_subckt_tool_accepts_the_forwarded_trace_arguments(tmp_path: Path):
    class Adapter:
        def __init__(self):
            self.arguments = None

        def subckt(self, arguments):
            self.arguments = arguments
            return {"spice": "* ok\n"}

    adapter = Adapter()
    server = mcp.CaptureMcpServer(tmp_path / "runtime.json", offline_adapter=adapter)
    arguments = {
        "netlist_path": "netlist.json",
        "start": "U1",
        "pin": "3",
        "auto_through": True,
        "allow_draft": True,
        "direction": "downstream",
        "stop_refs": ["U3"],
        "parts_dir": "C:/parts",
        "part_map": ["U1=HSP206"],
    }
    result = _call(server, "capture_offline_subckt", arguments)
    assert result["spice"] == "* ok\n"
    assert adapter.arguments["auto_through"] is True
    assert adapter.arguments["allow_draft"] is True
    assert adapter.arguments["direction"] == "downstream"
    assert adapter.arguments["stop_refs"] == ["U3"]
    rejected = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "capture_offline_subckt",
                "arguments": {**arguments, "nope": True},
            },
        }
    )
    assert rejected["result"]["isError"] is True


def test_mcp_result_guard_rejects_a_payload_over_one_mebibyte():
    huge = {"netlist": "x" * (600 * 1024), "saved_path": "C:/designs/netlist.json"}
    with pytest.raises(InvalidToolArguments, match="1 MiB"):
        mcp._assert_mcp_size(huge)


def _mixer_part(part: str) -> str:
    source = (ROOT / "vendor" / "capture-dsn-cli" / "parts" / "HSP206.md").read_text(
        encoding="utf-8"
    )
    if part == "HSP206":
        return source
    return source.replace(
        "part: HSP206\naliases:\n  - HSP-206\n",
        "part: MYMIX\naliases: []\n",
        1,
    )


def test_part_map_wins_over_value_for_read_trace_and_audit(tmp_path: Path):
    parts = tmp_path / "parts"
    parts.mkdir()
    (parts / "HSP206.md").write_text(_mixer_part("HSP206"), encoding="utf-8")
    (parts / "MYMIX.md").write_text(_mixer_part("MYMIX"), encoding="utf-8")
    raw = FIXTURE.read_text(encoding="utf-8").replace("RF_CHAIN/U1", "U37")
    netlist = json.loads(raw)
    for component in netlist["components"]:
        if component["path"] == "U37":
            component["refdes"] = "U37"
            component["value"] = "HSP206"
            component["model"] = "HSP206"
    maps = ["U37=MYMIX"]

    documented = read_part_document(
        model="HSP206",
        value="HSP206",
        path="U37",
        refdes="U37",
        parts_dir=str(parts),
        part_maps=maps,
    )
    assert documented["part"] == "MYMIX"
    assert documented["matched_by"] == "part_map"
    without_map = read_part_document(
        model="HSP206",
        value="HSP206",
        path="U37",
        parts_dir=str(parts),
    )
    assert without_map["part"] == "HSP206"
    assert without_map["matched_by"] == "model"

    request = resolve_trace_request(
        netlist,
        trace_request_from_arguments(
            {"start": "U37", "pin": "3", "auto_through": True, "allow_draft": True}
        ),
    )
    traced = _client().trace(netlist, request, parts_dir=str(parts), part_maps=maps)
    assert [hop["part"] for hop in traced["hops"] if hop["source"] == "part-doc"] == ["MYMIX"]

    placeholder = json.loads(json.dumps(netlist))
    for component in placeholder["components"]:
        if component["path"] == "U37":
            component["model"] = None
            component["value"] = "TBD"
    from capture_dsn_active import audit_part_placeholders

    audit = audit_part_placeholders(placeholder, parts_dir=str(parts), part_maps=maps)
    assert audit["placeholders"][0]["path"] == "U37"
    assert audit["placeholders"][0]["mapped_part"] == "MYMIX"


def test_offline_netlist_returns_a_compact_summary(tmp_path: Path):
    document = _netlist()
    calls: list[dict] = []

    class Adapter:
        def netlist(self, arguments):
            calls.append(arguments)
            return document

    server = mcp.CaptureMcpServer(tmp_path / "runtime.json", offline_adapter=Adapter())
    destination = tmp_path / "out" / "board.json"
    destination.parent.mkdir()
    summary = _call(
        server,
        "capture_offline_netlist",
        {"dsn_path": "C:/designs/board.DSN", "output_path": str(destination)},
    )
    assert calls == [{"dsn_path": "C:/designs/board.DSN"}]
    assert "netlist" not in summary
    assert "components" not in summary
    assert summary["counts"]["components"] == len(document["components"])
    assert summary["counts"]["nets"] == len(document["nets"])
    assert summary["counts"]["pins"] > 0
    assert Path(summary["saved_path"]).resolve() == destination.resolve()
    assert destination.read_text(encoding="utf-8").startswith("{")
    assert json.loads(destination.read_text(encoding="utf-8"))["schema"] == "capture-dsn.netlist.v1"
    assert summary["sha256"]
    assert "DSN was not saved" in summary["note"]

    full = _call(
        server,
        "capture_offline_netlist",
        {
            "dsn_path": "C:/designs/board.DSN",
            "output_path": str(destination),
            "include_netlist": True,
        },
    )
    assert full["netlist"]["components"][0]["path"]

    cached = _call(server, "capture_offline_netlist", {"dsn_path": "C:/designs/board.DSN"})
    assert cached["saved_path"]
    assert Path(cached["saved_path"]).is_file()
    assert Path(cached["saved_path"]).suffix == ".json"
    assert "capture-tcl-ai-bridge" in cached["saved_path"]

    refused = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "capture_offline_netlist",
                "arguments": {
                    "dsn_path": "C:/designs/board.DSN",
                    "output_path": str(tmp_path / "board.DSN"),
                },
            },
        }
    )
    assert refused["result"]["isError"] is True
    assert "DSN" in refused["result"]["content"][0]["text"]
    assert calls[-1]["dsn_path"] == "C:/designs/board.DSN"
    missing = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "capture_offline_netlist",
                "arguments": {
                    "dsn_path": "C:/designs/board.DSN",
                    "output_path": str(tmp_path / "missing-dir" / "net.json"),
                },
            },
        }
    )
    assert missing["result"]["isError"] is True
    assert "parent" in missing["result"]["content"][0]["text"]
    assert len(calls) == 3


def test_real_offline_subckt_follows_the_draft_part_doc():
    result = OfflineDesignAdapter(cadence_root=ROOT).subckt(
        {
            "netlist_path": str(FIXTURE),
            "start": "U1",
            "pin": "3",
            "auto_through": True,
            "allow_draft": True,
        }
    )
    assert ".subckt" in result["spice"]
    assert "R3" in result["spice"] or "10k" in result["spice"]
