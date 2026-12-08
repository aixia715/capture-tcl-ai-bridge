"""Active Design and Offline Design parity with vendored capture-dsn-cli.

These tests never start Cadence. Live scripts are checked against the
library's ActiveDesign renderer. Offline tests either stub the process
runner or call the real CLI on paths that fail before a Cadence install
is required.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from capture_dsn_active import (
    ActiveDesignClient,
    CaptureDsnError,
    resolve_trace_request,
    trace_request_from_arguments,
)
from capture_dsn_offline import DEFAULT_CADENCE_ROOT, OfflineDesignAdapter
from capture_dsn_vendor import ensure_import_path
from capture_tcl import (
    ActiveDesign,
    build_bom_read_script,
    build_bom_set_script,
    build_netlist_script,
    normalize_bom_changes,
    render_script,
    utf8_hex,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "vendor" / "capture-dsn-cli" / "tests" / "fixtures" / "mixer_netlist.json"
ensure_import_path()


def _component(refdes: str, value: str) -> str:
    fields = [
        ("design", "live.dsn"),
        ("occurrence.refdes", refdes),
        ("occurrence.path", refdes),
        ("page_instance.page", "PAGE1"),
        ("page_instance.object_id", "7"),
        ("property_present:Value", "1"),
        ("property_value:Value", value),
        ("property_present:Part Reference", "1"),
        ("property_value:Part Reference", refdes),
        ("property_present:Source Package", "1"),
        ("property_value:Source Package", "res"),
    ]
    flat: list[str] = []
    for key, item in fields:
        flat.extend((utf8_hex(key), utf8_hex(item)))
    row = "\t".join(["CAPTURE_DSN_COMPONENT_V2", str(len(fields)), *flat])
    return "CAPTURE_DSN_META_V1\t1\t0\n" + row


_READ_SCRIPT = render_script(build_bom_read_script([]), ActiveDesign())


def _is_read(script: str) -> bool:
    return script == _READ_SCRIPT


def test_vendor_import_path_is_the_pinned_submodule():
    root = ensure_import_path()
    assert root == ROOT / "vendor" / "capture-dsn-cli"
    assert (root / "capture_tcl.py").is_file()
    assert (root / "capture_circuit" / "trace.py").is_file()


def test_active_bom_set_readback_does_not_save_and_reports_the_new_value():
    changes = [{"refdes": "R1", "value": "10k"}]
    user_script = render_script(
        build_bom_set_script(normalize_bom_changes(changes)), ActiveDesign()
    )
    calls: list[str] = []

    def execute(script: str) -> str:
        calls.append(script)
        assert "set design [GetActiveDesign]" in script
        assert "SaveDesign" not in script
        if _is_read(script):
            value = "1k" if len(calls) == 1 else "10k"
            return _component("R1", value)
        assert script == user_script
        assert 'value "10k"' not in script
        return "before"

    result = ActiveDesignClient(execute).set_bom(changes)

    assert result["saved"] is False
    assert result["components"][0]["refdes"] == "R1"
    assert result["components"][0]["value"] == "10k"
    assert calls[0] == _READ_SCRIPT
    assert [script for script in calls if script == user_script] == [user_script]


def test_active_bom_set_restores_the_previous_value_when_tcl_fails():
    changes = [{"refdes": "R1", "value": "10k"}]
    user_script = render_script(
        build_bom_set_script(normalize_bom_changes(changes)), ActiveDesign()
    )
    restore_script = render_script(
        build_bom_set_script(
            normalize_bom_changes([{"refdes": "R1", "value": "1k"}])
        ),
        ActiveDesign(),
    )
    reads = {"count": 0}

    def execute(script: str) -> str:
        assert "SaveDesign" not in script
        assert "DboTclHelper_sCreateSession" not in script
        if _is_read(script):
            reads["count"] += 1
            value = {1: "1k", 2: "10k", 3: "1k"}[reads["count"]]
            return _component("R1", value)
        if script == user_script:
            raise CaptureDsnError("PROPERTY_WRITE_FAILED: R1 Value")
        assert script == restore_script
        return "restored"

    with pytest.raises(CaptureDsnError, match="PROPERTY_WRITE_FAILED") as caught:
        ActiveDesignClient(execute).set_bom(changes)

    assert "Rolled back every live BOM change" in str(caught.value)
    assert reads["count"] == 3


def test_active_bom_set_does_not_restore_when_validation_fails_before_a_write():
    changes = [{"refdes": "R1", "value": "10k"}]
    user_script = render_script(
        build_bom_set_script(normalize_bom_changes(changes)), ActiveDesign()
    )
    calls: list[str] = []

    def execute(script: str) -> str:
        calls.append(script)
        if script == user_script:
            raise CaptureDsnError("COMPONENT_NOT_FOUND: R1")
        return _component("R1", "1k")

    with pytest.raises(CaptureDsnError, match="COMPONENT_NOT_FOUND"):
        ActiveDesignClient(execute).set_bom(changes)

    assert calls[-1] == user_script
    assert calls.count(user_script) == 1


def test_active_bom_set_restores_when_the_immediate_readback_mismatches():
    changes = [{"refdes": "R1", "value": "10k"}]
    restore_script = render_script(
        build_bom_set_script(
            normalize_bom_changes([{"refdes": "R1", "value": "1k"}])
        ),
        ActiveDesign(),
    )
    phase = {"saw_before": False, "restored": False}

    def execute(script: str) -> str:
        if _is_read(script):
            if not phase["saw_before"]:
                phase["saw_before"] = True
                return _component("R1", "1k")
            if not phase["restored"]:
                return _component("R1", "999")
            return _component("R1", "1k")
        if script == restore_script:
            phase["restored"] = True
            return "restored"
        return "writer accepted the batch"

    with pytest.raises(CaptureDsnError, match="readback mismatch"):
        ActiveDesignClient(execute).set_bom(changes)

    assert phase["restored"] is True


def test_active_bom_changes_reject_a_duplicate_refdes_before_capture_is_called():
    def execute(_script: str) -> str:
        raise AssertionError("Capture must not be called")

    with pytest.raises(CaptureDsnError, match="Duplicate refdes"):
        ActiveDesignClient(execute).set_bom(
            [
                {"refdes": "R1", "value": "1k"},
                {"refdes": "R1", "value": "2k"},
            ]
        )


def test_active_netlist_script_is_the_library_active_design_script():
    expected = render_script(build_netlist_script(), ActiveDesign())

    def execute(script: str) -> str:
        assert script == expected
        assert "SaveDesign" not in script
        raise CaptureDsnError("stop after the script check")

    with pytest.raises(CaptureDsnError, match="stop after"):
        ActiveDesignClient(execute).extract_netlist()


def test_circuit_analysis_uses_capture_circuit_without_a_bridge_call():
    netlist = json.loads(FIXTURE.read_text(encoding="utf-8"))
    client = ActiveDesignClient(lambda _script: (_ for _ in ()).throw(AssertionError("bridge")))
    request = resolve_trace_request(
        netlist, trace_request_from_arguments({"start": "U1", "pin": "3"})
    )
    traced = client.trace(netlist, request)
    subckt = client.subckt(netlist, request, name="mixer")
    patterns = client.patterns(netlist)
    diff = client.diff(netlist, netlist)

    assert traced["start"]["pin_number"] == "3"
    assert ".subckt mixer" in subckt["spice"]
    assert patterns["schema"]
    assert diff["schema"]


def test_offline_set_argv_keeps_the_cli_safety_switches(tmp_path: Path):
    seen: dict[str, list[str]] = {}

    def runner(argv, timeout):
        seen["argv"] = list(argv)
        seen["timeout"] = timeout
        assert "--json" in argv
        assert "--in-place" in argv
        assert "--output" not in argv
        assert not any("DSNlck" in item for item in argv)
        assert argv[argv.index("--cadence-root") + 1] == DEFAULT_CADENCE_ROOT
        return SimpleNamespace(returncode=0, stdout='{"source_locked": false}\n', stderr="")

    adapter = OfflineDesignAdapter(runner=runner)
    result = adapter.set_component_property(
        {
            "dsn_path": r"C:\designs\board.DSN",
            "in_place": True,
            "refdes": "R1",
            "property_name": "Value",
            "value": "10k",
        }
    )

    assert result["source_locked"] is False
    assert seen["argv"][1].endswith("capture_nogui_cli.py")
    assert "set" in seen["argv"]


def test_offline_failure_is_the_cli_stderr(tmp_path: Path):
    def runner(argv, timeout):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="error: DESIGN_LOCKED: board.DSN has a sibling .DSNlck file.\n",
        )

    adapter = OfflineDesignAdapter(runner=runner)
    with pytest.raises(CaptureDsnError, match="DESIGN_LOCKED") as caught:
        adapter.set_component_property(
            {
                "dsn_path": r"C:\designs\board.DSN",
                "output_path": r"C:\designs\out.DSN",
                "refdes": "R1",
                "property_name": "Value",
                "value": "10k",
            }
        )
    assert "source_locked" not in str(caught.value)


def test_offline_bom_set_writes_changes_for_the_cli_and_removes_the_file():
    captured: dict[str, object] = {}

    def runner(argv, timeout):
        path = Path(argv[argv.index("--changes") + 1])
        captured["body"] = json.loads(path.read_text(encoding="utf-8"))
        captured["exists_during"] = path.is_file()
        captured["path"] = path
        return SimpleNamespace(returncode=0, stdout='{"updated_count": 1}\n', stderr="")

    adapter = OfflineDesignAdapter(cadence_root=r"D:\Cadence\SPB_17.4", runner=runner)
    adapter.set_bom(
        {
            "dsn_path": r"C:\designs\board.DSN",
            "output_path": r"C:\designs\out.DSN",
            "changes": [{"refdes": "R1", "value": "10k"}],
            "watch": ["PCB Footprint"],
        }
    )

    assert captured["exists_during"] is True
    assert captured["body"]["changes"][0]["value"] == "10k"
    assert not Path(captured["path"]).exists()


def test_offline_netlist_diff_does_not_pass_cadence_options():
    def runner(argv, timeout):
        assert "netlist" in argv and "diff" in argv
        assert "--cadence-root" not in argv
        assert "--json" in argv
        return SimpleNamespace(returncode=0, stdout='{"schema": "capture-dsn.netlist-diff.v1"}\n', stderr="")

    result = OfflineDesignAdapter(runner=runner).netlist_diff(
        {"old_path": "old.json", "new_path": "new.json"}
    )
    assert result["schema"] == "capture-dsn.netlist-diff.v1"


def test_vendored_cli_refuses_in_place_writes_when_the_lock_file_exists(tmp_path: Path):
    design = tmp_path / "board.DSN"
    design.write_bytes(b"not a cadence file")
    lock = tmp_path / "board.DSNlck"
    lock.write_text("open in Capture\n", encoding="ascii")
    adapter = OfflineDesignAdapter(cadence_root=tmp_path)

    with pytest.raises(CaptureDsnError, match="DESIGN_LOCKED"):
        adapter.set_component_property(
            {
                "dsn_path": str(design),
                "in_place": True,
                "refdes": "R1",
                "property_name": "Value",
                "value": "10k",
            }
        )

    assert lock.read_text(encoding="ascii") == "open in Capture\n"
    assert design.read_bytes() == b"not a cadence file"


def test_vendored_cli_trace_and_diff_do_not_need_cadence():
    adapter = OfflineDesignAdapter(cadence_root=ROOT)
    traced = adapter.trace(
        {"netlist_path": str(FIXTURE), "start": "U1", "pin": "3"}
    )
    diff = adapter.netlist_diff(
        {"old_path": str(FIXTURE), "new_path": str(FIXTURE)}
    )
    patterns = adapter.patterns(
        {"patterns_command": "scan", "netlist_path": str(FIXTURE)}
    )

    assert traced["start"]["pin_number"] == "3"
    assert "components" in diff
    assert "matches" in patterns


def test_install_script_tells_a_git_checkout_to_init_the_submodule():
    text = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "git submodule update --init" in text
    assert "capture_tcl.py" in text
    assert "capture_nogui_cli.py" in text
    assert "capture_circuit" in text
    assert "parts" in text
    assert "patterns" in text
    assert "capture-circuit-analysis" in text
    assert "part-docs.md" in text
    uninstall = (ROOT / "uninstall.ps1").read_text(encoding="utf-8")
    assert "skills" in uninstall
    assert "docs" in uninstall
