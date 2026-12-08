"""Offline Design tools that shell out to the vendored capture-dsn-cli.

The CLI owns staging, the fresh-process reopen, ``.DSNlck`` handling, and
atomic publish. This module only builds its argv and returns its JSON.
It does not delete lock files and it does not publish a DSN itself.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Sequence

from capture_dsn_vendor import CaptureDsnError, ensure_import_path


DEFAULT_CADENCE_ROOT = r"C:\Cadence\SPB_17.4"
# The CLI applies its own per-process timeouts. This bound only stops a
# wedged Python parent; it stays above one read plus a writer and a verifier.
_SUBPROCESS_MARGIN_SECONDS = 30

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def _completed(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise CaptureDsnError(
            "capture-dsn-cli timed out before it finished."
        ) from error
    except (OSError, UnicodeError) as error:
        raise CaptureDsnError(f"Could not run capture-dsn-cli: {error}") from error


class OfflineDesignAdapter:
    """Run ``capture_nogui_cli.py`` for one Offline Design request."""

    def __init__(
        self,
        *,
        cadence_root: Path | str | None = None,
        read_timeout: float = 60,
        write_timeout: float = 120,
        runner: Runner | None = None,
        cli_path: Path | None = None,
        python_executable: str | None = None,
    ) -> None:
        if read_timeout <= 0 or write_timeout <= 0:
            raise CaptureDsnError("offline timeouts must be greater than zero")
        self.cadence_root = cadence_root
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.runner = runner or _completed
        root = ensure_import_path()
        self.cli_path = cli_path or (root / "capture_nogui_cli.py")
        self.python_executable = python_executable or sys.executable

    def cadence_root_argument(self) -> str:
        if self.cadence_root is not None:
            return str(self.cadence_root)
        environment = os.environ.get("CAPTURE_CADENCE_ROOT")
        if environment:
            return environment
        return DEFAULT_CADENCE_ROOT

    def read_component_properties(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = ["read", "--dsn", _required_text(arguments, "dsn_path")]
        _append_optional(argv, "--refdes", arguments.get("refdes"))
        _append_optional(argv, "--path", arguments.get("path"))
        if arguments.get("object_id") is not None:
            argv.extend(["--object-id", str(_object_id(arguments["object_id"]))])
        for name in arguments.get("property_names") or []:
            argv.extend(["--property", _text(name, "property_names")])
        if arguments.get("max_results") is not None:
            argv.extend(["--max-results", str(_bounded_int(arguments["max_results"], "max_results"))])
        return self._invoke(argv, include_cadence=True)

    def set_component_property(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = ["set", "--dsn", _required_text(arguments, "dsn_path")]
        _append_destination(argv, arguments)
        if arguments.get("refdes") is not None:
            argv.extend(["--refdes", _text(arguments["refdes"], "refdes")])
        _append_optional(argv, "--path", arguments.get("path"))
        if arguments.get("object_id") is not None:
            argv.extend(["--object-id", str(_object_id(arguments["object_id"]))])
        argv.extend(
            [
                "--property-name",
                _required_text(arguments, "property_name"),
                "--value",
                _required_text(arguments, "value", allow_empty=True),
            ]
        )
        return self._invoke(argv, include_cadence=True)

    def read_bom(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = ["bom-read", "--dsn", _required_text(arguments, "dsn_path")]
        for refdes in arguments.get("refdes") or []:
            argv.extend(["--refdes", _text(refdes, "refdes")])
        for name in arguments.get("property_names") or []:
            argv.extend(["--property", _text(name, "property_names")])
        return self._invoke(argv, include_cadence=True)

    def set_bom(self, arguments: dict[str, Any]) -> dict[str, Any]:
        changes = arguments.get("changes")
        if not isinstance(changes, list) or not changes:
            raise CaptureDsnError("changes must be a nonempty list.")
        payload: dict[str, Any] = {"changes": changes}
        if arguments.get("expected_revision") is not None:
            payload["expected_revision"] = _text(
                arguments["expected_revision"], "expected_revision"
            )
        if arguments.get("watch"):
            payload["watch"] = list(arguments["watch"])
        path = _changes_file(payload)
        argv = ["bom-set", "--dsn", _required_text(arguments, "dsn_path"), "--changes", str(path)]
        _append_destination(argv, arguments)
        for name in arguments.get("watch") or []:
            argv.extend(["--watch", _text(name, "watch")])
        if arguments.get("expected_revision") is not None:
            argv.extend(
                ["--expected-revision", _text(arguments["expected_revision"], "expected_revision")]
            )
        try:
            return self._invoke(argv, include_cadence=True)
        finally:
            path.unlink(missing_ok=True)

    def netlist(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = ["netlist", "--dsn", _required_text(arguments, "dsn_path")]
        _append_optional(argv, "--output", arguments.get("output_path"))
        return self._invoke(argv, include_cadence=True)

    def netlist_diff(self, arguments: dict[str, Any]) -> dict[str, Any]:
        # ``netlist diff`` is parsed before the common Cadence options.
        # Passing --cadence-root here would be a usage error.
        argv = [
            "netlist",
            "diff",
            _required_text(arguments, "old_path"),
            _required_text(arguments, "new_path"),
        ]
        _append_optional(argv, "--output", arguments.get("output_path"))
        return self._invoke(argv, include_cadence=False)

    def trace(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._invoke(self._trace_argv("trace", arguments), include_cadence=True)

    def subckt(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = self._trace_argv("subckt", arguments)
        if arguments.get("name"):
            argv.extend(["--name", _text(arguments["name"], "name")])
        completed = self._run(argv, include_cadence=True)
        text = completed.stdout
        if not text:
            raise CaptureDsnError("capture-dsn-cli returned an empty subcircuit.")
        return {"spice": text}

    def patterns(self, arguments: dict[str, Any]) -> dict[str, Any]:
        command = arguments.get("patterns_command") or "scan"
        if command not in {"scan", "check"}:
            raise CaptureDsnError("patterns_command must be scan or check.")
        argv = ["patterns", command]
        if command == "scan":
            _append_source(argv, arguments)
        _append_optional(argv, "--dir", arguments.get("patterns_dir"))
        _append_optional(argv, "--output", arguments.get("output_path"))
        return self._invoke(argv, include_cadence=True)

    def _trace_argv(self, command: str, arguments: dict[str, Any]) -> list[str]:
        argv = [command]
        _append_source(argv, arguments)
        argv.extend(["--from", _required_text(arguments, "start")])
        _append_optional(argv, "--pin", arguments.get("pin"))
        if arguments.get("depth") is not None:
            argv.extend(["--depth", str(_bounded_int(arguments["depth"], "depth", minimum=0))])
        for item in arguments.get("through") or []:
            argv.extend(["--through", _text(item, "through")])
        _append_optional(argv, "--until", arguments.get("until"))
        for item in arguments.get("stop_refs") or []:
            argv.extend(["--stop-ref", _text(item, "stop_refs")])
        if arguments.get("auto_through") is True:
            argv.append("--auto-through")
        if arguments.get("allow_draft") is True:
            argv.append("--allow-draft")
        if arguments.get("direction"):
            argv.extend(["--direction", _text(arguments["direction"], "direction")])
        _append_optional(argv, "--parts-dir", arguments.get("parts_dir"))
        for item in _string_items(arguments.get("part_map"), "part_map"):
            argv.extend(["--part-map", item])
        _append_optional(argv, "--patterns-dir", arguments.get("patterns_dir"))
        _append_optional(argv, "--cables", arguments.get("cables_path"))
        _append_optional(argv, "--output", arguments.get("output_path"))
        _append_optional(argv, "--save-netlist", arguments.get("save_netlist"))
        return argv

    def _invoke(self, argv: list[str], *, include_cadence: bool) -> dict[str, Any]:
        completed = self._run(argv, include_cadence=include_cadence)
        try:
            value = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise CaptureDsnError(
                "capture-dsn-cli did not return JSON: "
                + _stderr_text(completed)
            ) from error
        if not isinstance(value, dict):
            raise CaptureDsnError("capture-dsn-cli JSON result must be an object.")
        return value

    def _run(self, argv: list[str], *, include_cadence: bool) -> subprocess.CompletedProcess[str]:
        command = [self.python_executable, str(self.cli_path), *argv, "--json"]
        if include_cadence:
            command.extend(
                [
                    "--cadence-root",
                    self.cadence_root_argument(),
                    "--read-timeout",
                    str(self.read_timeout),
                    "--write-timeout",
                    str(self.write_timeout),
                ]
            )
        timeout = self.read_timeout + (self.write_timeout * 2) + _SUBPROCESS_MARGIN_SECONDS
        completed = self.runner(command, timeout)
        if completed.returncode != 0:
            detail = _stderr_text(completed) or f"exit {completed.returncode}"
            raise CaptureDsnError(detail)
        return completed


def _append_source(argv: list[str], arguments: dict[str, Any]) -> None:
    has_dsn = arguments.get("dsn_path") is not None
    has_netlist = arguments.get("netlist_path") is not None
    if has_dsn == has_netlist:
        raise CaptureDsnError("Supply exactly one of dsn_path or netlist_path.")
    if has_dsn:
        argv.extend(["--dsn", _text(arguments["dsn_path"], "dsn_path")])
    else:
        argv.extend(["--netlist", _text(arguments["netlist_path"], "netlist_path")])


def _append_destination(argv: list[str], arguments: dict[str, Any]) -> None:
    in_place = arguments.get("in_place") is True
    output = arguments.get("output_path")
    if in_place == (output is not None):
        raise CaptureDsnError("Supply output_path, or set in_place to true, but not both.")
    if in_place:
        argv.append("--in-place")
    else:
        argv.extend(["--output", _text(output, "output_path")])


def _string_items(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if type(value) is not list:
        raise CaptureDsnError(f"{name} must be an array of strings.")
    return [_text(item, name) for item in value]


def _append_optional(argv: list[str], flag: str, value: Any) -> None:
    if value is None:
        return
    argv.extend([flag, _text(value, flag)])


def _changes_file(payload: dict[str, Any]) -> Path:
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        prefix="capture-dsn-changes-", suffix=".json", delete=False, mode="w", encoding="utf-8"
    )
    with handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.write("\n")
    return Path(handle.name)


def _required_text(arguments: dict[str, Any], name: str, *, allow_empty: bool = False) -> str:
    if name not in arguments:
        raise CaptureDsnError(f"{name} is required.")
    return _text(arguments[name], name, allow_empty=allow_empty)


def _text(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise CaptureDsnError(f"{name} must be a nonempty string.")
    return value


def _object_id(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 4294967295:
        raise CaptureDsnError("object_id must be an integer from 0 through 4294967295.")
    return value


def _bounded_int(value: Any, name: str, *, minimum: int = 1, maximum: int = 5000) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise CaptureDsnError(f"{name} must be an integer from {minimum} through {maximum}.")
    return value


def _stderr_text(completed: subprocess.CompletedProcess[str]) -> str:
    text = completed.stderr or completed.stdout or ""
    return text.strip()
