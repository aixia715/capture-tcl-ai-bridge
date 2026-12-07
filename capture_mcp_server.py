"""MCP stdio server for inspecting OrCAD Capture and changing part properties.

The server intentionally exposes a narrow, typed surface instead of arbitrary Tcl.
Active Design operations use the authenticated localhost bridge. Offline Design
operations call the vendored capture-dsn-cli, which runs SPB 17.4 natively on
Windows. Neither surface accepts an arbitrary Tcl script.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any, BinaryIO

from capture_dsn_active import (
    ActiveDesignClient,
    CaptureDsnError as ActiveCaptureDsnError,
    load_netlist_document,
    resolve_trace_request,
    trace_request_from_arguments,
)
from capture_dsn_offline import CaptureDsnError as OfflineCaptureDsnError
from capture_dsn_offline import OfflineDesignAdapter
from capture_tcl_cli import (
    BridgeClientError,
    SOFTWARE_VERSION,
    _validate_completed_result,
    default_runtime_file,
    load_descriptor,
    request_json,
)


SERVER_NAME = "capture-mcp"
SERVER_VERSION = SOFTWARE_VERSION
MODERN_PROTOCOL_VERSION = "2026-07-28"
LEGACY_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)
DEFAULT_PROPERTIES = ("Value", "PCB Footprint")
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_PROPERTY_NAME_LENGTH = 256
MAX_PROPERTY_VALUE_LENGTH = 64 * 1024
MAX_PROPERTIES_PER_READ = 32
MAX_RESULTS = 5000
MAX_SELECTION_RESULTS = 1000
SERVER_INFO_META_KEY = "io.modelcontextprotocol/serverInfo"
PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"


class ToolExecutionError(RuntimeError):
    """A safe, actionable error that should be returned to the model."""


class InvalidToolArguments(ToolExecutionError):
    """A tool call failed local input validation."""


def _utf8_hex(value: str) -> str:
    return value.encode("utf-8", errors="strict").hex()


def _decode_hex(value: str) -> str:
    try:
        return bytes.fromhex(value).decode("utf-8", errors="strict")
    except (ValueError, UnicodeError) as error:
        raise ToolExecutionError("Capture returned malformed component data.") from error


def _tcl_decode_expression(value: str) -> str:
    # Hex is deliberately used instead of Tcl quoting. The generated token can only
    # contain [0-9a-f], so an MCP argument can never become Tcl syntax.
    return f"[_captureMcpDecode {{{_utf8_hex(value)}}}]"


_TCL_COMMON = r"""
proc _captureMcpDecode {hexValue} {
    return [encoding convertfrom utf-8 [binary format H* $hexValue]]
}

proc _captureMcpHex {value} {
    binary scan [encoding convertto utf-8 $value] H* encoded
    return $encoded
}

proc _captureMcpStatusMessage {st} {
    set msgC [DboTclHelper_sMakeCString]
    $st Message $msgC
    return [DboTclHelper_sGetConstCharPtr $msgC]
}

proc _captureMcpRequireOk {st what} {
    if {[$st OK] != 1} {
        error "DBO_CALL_FAILED: $what: [_captureMcpStatusMessage $st] (code [$st Code])"
    }
}

proc _captureMcpStringOut {obj method what} {
    set cstr [DboTclHelper_sMakeCString]
    set st [$obj $method $cstr]
    if {[$st OK] != 1} {
        set msg "DBO_CALL_FAILED: $what: [_captureMcpStatusMessage $st] (code [$st Code])"
        $st -delete
        error $msg
    }
    set value [DboTclHelper_sGetConstCharPtr $cstr]
    $st -delete
    return $value
}

proc _captureMcpReadPropertyRecord {obj propName} {
    set nameC [DboTclHelper_sMakeCString $propName]
    set valueC [DboTclHelper_sMakeCString]
    set st [$obj GetEffectivePropStringValue $nameC $valueC]
    if {[$st OK] == 1} {
        set value [DboTclHelper_sGetConstCharPtr $valueC]
        $st -delete
        return [list 1 $value]
    }
    set code [$st Code]
    if {$code == 1021} {
        $st -delete
        return [list 0 {}]
    }
    set msg [_captureMcpStatusMessage $st]
    $st -delete
    error "DBO_CALL_FAILED: GetEffectivePropStringValue($propName): $msg (code $code)"
}

proc _captureMcpSetProp {obj propName propValue} {
    set nameC [DboTclHelper_sMakeCString $propName]
    set valueC [DboTclHelper_sMakeCString $propValue]
    set st [$obj SetEffectivePropStringValue $nameC $valueC]
    if {[$st OK] != 1} {
        set msg "DBO_CALL_FAILED: SetEffectivePropStringValue($propName): [_captureMcpStatusMessage $st] (code [$st Code])"
        $st -delete
        error $msg
    }
    $st -delete
}

proc _captureMcpToInstOccurrence {occHandle} {
    set objType [DboBaseObject_GetObjectType $occHandle]
    if {$objType != $::DboBaseObject_INST_OCCURRENCE} {
        error "UNEXPECTED_OBJECT_TYPE: expected INST_OCCURRENCE, got object type $objType"
    }
    return [DboOccurrenceToDboInstOccurrence $occHandle]
}

proc _captureMcpMatches {refdes path useRefFilter targetRefdes usePathFilter targetPath} {
    if {$useRefFilter && $refdes ne $targetRefdes} { return 0 }
    if {$usePathFilter && $path ne $targetPath} { return 0 }
    return 1
}


proc _captureMcpComponentFields {st instOcc propertyNames designName pageObject pageName} {
    set refdes [_captureMcpStringOut $instOcc GetReference {GetReference}]
    set path [_captureMcpStringOut $instOcc GetPathName {GetPathName}]
    if {$pageObject eq {NULL}} {
        set pageObject [$instOcc GetPartInst $st]
        _captureMcpRequireOk $st {GetPartInst}
        if {$pageObject eq {NULL}} {
            error "PAGE_INSTANCE_NOT_FOUND: component occurrence has no page instance"
        }
        set pageOwner [$pageObject GetOwner]
        if {$pageOwner eq {NULL}} {
            error "PAGE_NOT_FOUND: component page instance has no owner"
        }
        set pageNameC [DboTclHelper_sMakeCString]
        DboBaseObject_GetName $pageOwner $pageNameC
        set pageName [DboTclHelper_sGetConstCharPtr $pageNameC]
    }
    set pageType [DboBaseObject_GetObjectType $pageObject]
    if {$pageType != $::DboBaseObject_DRAWN_INSTANCE &&
            $pageType != $::DboBaseObject_PLACED_INSTANCE} {
        error "UNEXPECTED_PAGE_INSTANCE_TYPE: expected DRAWN_INSTANCE or PLACED_INSTANCE, got object type $pageType"
    }
    set objectId [DboBaseObject_GetId $pageObject $st]
    _captureMcpRequireOk $st {GetId}
    set fields [list \
        design $designName \
        occurrence.refdes $refdes \
        occurrence.path $path \
        page_instance.page $pageName \
        page_instance.object_id $objectId]
    foreach propertyName $propertyNames {
        lassign [_captureMcpReadPropertyRecord $instOcc $propertyName] present value
        lappend fields "property_present:$propertyName" $present
        if {$present} {
            lappend fields "property_value:$propertyName" $value
        }
    }
    return $fields
}
"""


def build_read_script(
    refdes: str | None,
    path: str | None,
    property_names: list[str],
    max_results: int,
) -> str:
    properties = " ".join(_tcl_decode_expression(name) for name in property_names)
    target_refdes = _tcl_decode_expression(refdes or "")
    target_path = _tcl_decode_expression(path or "")
    return (
        _TCL_COMMON
        + rf"""
proc _captureMcpAppendRecord {{fields outputVar}} {{
    upvar 1 $outputVar output
    set row [list CAPTURE_MCP_COMPONENT_V2 [expr {{[llength $fields] / 2}}]]
    foreach {{key value}} $fields {{
        lappend row [_captureMcpHex $key] [_captureMcpHex $value]
    }}
    if {{$output ne {{}}}} {{ append output "\n" }}
    append output [join $row "\t"]
}}

proc _captureMcpReadWalk {{st occHandle propertyNames designName useRefFilter targetRefdes usePathFilter targetPath maxResults outputVar countVar truncatedVar}} {{
    upvar 1 $outputVar output $countVar count $truncatedVar truncated
    if {{$truncated}} {{ return }}
    set instOcc [_captureMcpToInstOccurrence $occHandle]
    set isPrimitive [$instOcc IsPrimitive $st]
    _captureMcpRequireOk $st {{IsPrimitive}}
    if {{$isPrimitive == 1}} {{
        set refdes [_captureMcpStringOut $instOcc GetReference {{GetReference}}]
        set path [_captureMcpStringOut $instOcc GetPathName {{GetPathName}}]
        if {{[_captureMcpMatches $refdes $path $useRefFilter $targetRefdes $usePathFilter $targetPath]}} {{
            if {{$count >= $maxResults}} {{
                set truncated 1
                return
            }}
            set fields [_captureMcpComponentFields $st $instOcc $propertyNames $designName NULL {{}}]
            _captureMcpAppendRecord $fields output
            incr count
        }}
    }}

    set childrenIter [$instOcc NewChildrenIter $st $::IterDefs_INSTS]
    _captureMcpRequireOk $st {{NewChildrenIter}}
    try {{
        $childrenIter Sort $st
        _captureMcpRequireOk $st {{Sort}}
        while {{!$truncated}} {{
            set child [$childrenIter NextOccurrence $st]
            if {{$child eq {{NULL}}}} {{ break }}
            _captureMcpRequireOk $st {{NextOccurrence}}
            _captureMcpReadWalk $st $child $propertyNames $designName $useRefFilter $targetRefdes $usePathFilter $targetPath $maxResults output count truncated
        }}
    }} finally {{
        delete_DboOccurrenceChildrenIter $childrenIter
    }}
}}

set _captureMcpProperties [list {properties}]
set _captureMcpTargetRefdes {target_refdes}
set _captureMcpTargetPath {target_path}
set _captureMcpOutput {{}}
set _captureMcpCount 0
set _captureMcpTruncated 0
set _captureMcpState [DboState]
try {{
    set _captureMcpDesign [GetActivePMDesign]
    if {{$_captureMcpDesign eq {{NULL}}}} {{
        error "NO_ACTIVE_DESIGN: open a design in Capture before using the MCP server"
    }}
    set _captureMcpRoot [$_captureMcpDesign GetRootOccurrence $_captureMcpState]
    _captureMcpRequireOk $_captureMcpState {{GetRootOccurrence}}
    set _captureMcpDesignNameC [DboTclHelper_sMakeCString]
    DboBaseObject_GetName $_captureMcpDesign $_captureMcpDesignNameC
    set _captureMcpDesignName [DboTclHelper_sGetConstCharPtr $_captureMcpDesignNameC]
    _captureMcpReadWalk $_captureMcpState $_captureMcpRoot $_captureMcpProperties $_captureMcpDesignName {int(refdes is not None)} $_captureMcpTargetRefdes {int(path is not None)} $_captureMcpTargetPath {max_results} _captureMcpOutput _captureMcpCount _captureMcpTruncated
}} finally {{
    $_captureMcpState -delete
}}
set _captureMcpMeta "CAPTURE_MCP_META_V1\t$_captureMcpCount\t$_captureMcpTruncated"
if {{$_captureMcpOutput eq {{}}}} {{
    set _captureMcpMeta
}} else {{
    append _captureMcpMeta "\n" $_captureMcpOutput
}}
"""
    )


def build_set_script(
    refdes: str,
    path: str | None,
    property_name: str,
    value: str,
) -> str:
    return (
        _TCL_COMMON
        + rf"""
proc _captureMcpFindWalk {{st occHandle targetRefdes usePathFilter targetPath matchesVar pathsVar}} {{
    upvar 1 $matchesVar matches $pathsVar paths
    set instOcc [_captureMcpToInstOccurrence $occHandle]
    set isPrimitive [$instOcc IsPrimitive $st]
    _captureMcpRequireOk $st {{IsPrimitive}}
    if {{$isPrimitive == 1}} {{
        set refdes [_captureMcpStringOut $instOcc GetReference {{GetReference}}]
        set path [_captureMcpStringOut $instOcc GetPathName {{GetPathName}}]
        if {{[_captureMcpMatches $refdes $path 1 $targetRefdes $usePathFilter $targetPath]}} {{
            lappend matches $instOcc
            lappend paths $path
        }}
    }}

    set childrenIter [$instOcc NewChildrenIter $st $::IterDefs_INSTS]
    _captureMcpRequireOk $st {{NewChildrenIter}}
    $childrenIter Sort $st
    _captureMcpRequireOk $st {{Sort}}
    try {{
        while {{1}} {{
            set child [$childrenIter NextOccurrence $st]
            if {{$child eq {{NULL}}}} {{ break }}
            _captureMcpRequireOk $st {{NextOccurrence}}
            _captureMcpFindWalk $st $child $targetRefdes $usePathFilter $targetPath matches paths
        }}
    }} finally {{
        delete_DboOccurrenceChildrenIter $childrenIter
    }}
}}

set _captureMcpTargetRefdes {_tcl_decode_expression(refdes)}
set _captureMcpTargetPath {_tcl_decode_expression(path or "")}
set _captureMcpPropertyName {_tcl_decode_expression(property_name)}
set _captureMcpPropertyValue {_tcl_decode_expression(value)}
set _captureMcpMatchesList {{}}
set _captureMcpPaths {{}}
set _captureMcpState [DboState]
try {{
    set _captureMcpDesign [GetActivePMDesign]
    if {{$_captureMcpDesign eq {{NULL}}}} {{
        error "NO_ACTIVE_DESIGN: open a design in Capture before using the MCP server"
    }}
    set _captureMcpRoot [$_captureMcpDesign GetRootOccurrence $_captureMcpState]
    _captureMcpRequireOk $_captureMcpState {{GetRootOccurrence}}
    _captureMcpFindWalk $_captureMcpState $_captureMcpRoot $_captureMcpTargetRefdes {int(path is not None)} $_captureMcpTargetPath _captureMcpMatchesList _captureMcpPaths
}} finally {{
    $_captureMcpState -delete
}}

set _captureMcpMatchCount [llength $_captureMcpMatchesList]
if {{$_captureMcpMatchCount == 0}} {{
    error "COMPONENT_NOT_FOUND: no component matched the supplied reference designator and path"
}}
if {{$_captureMcpMatchCount > 1}} {{
    error "COMPONENT_NOT_UNIQUE: $_captureMcpMatchCount components matched; supply the exact hierarchical path"
}}

set _captureMcpTarget [lindex $_captureMcpMatchesList 0]
set _captureMcpMatchedPath [lindex $_captureMcpPaths 0]
lassign [_captureMcpReadPropertyRecord $_captureMcpTarget $_captureMcpPropertyName] _captureMcpBeforePresent _captureMcpBefore
_captureMcpSetProp $_captureMcpTarget $_captureMcpPropertyName $_captureMcpPropertyValue
lassign [_captureMcpReadPropertyRecord $_captureMcpTarget $_captureMcpPropertyName] _captureMcpAfterPresent _captureMcpAfter
if {{!$_captureMcpAfterPresent || $_captureMcpAfter ne $_captureMcpPropertyValue}} {{
    error "PROPERTY_WRITE_FAILED: property readback does not match the requested value"
}}
join [list CAPTURE_MCP_SET_V2 [_captureMcpHex $_captureMcpTargetRefdes] [_captureMcpHex $_captureMcpMatchedPath] [_captureMcpHex $_captureMcpPropertyName] $_captureMcpBeforePresent [_captureMcpHex $_captureMcpBefore] $_captureMcpAfterPresent [_captureMcpHex $_captureMcpAfter]] "\t"
"""
    )


# Connectivity is resolved from occurrence pins and design-wide flat nets, never
# from page-local net labels (which are ambiguous in repeated hierarchy).
_TCL_CONNECTIVITY = r"""
proc _captureMcpPinKey {port st} {
    set value [DboPortOccurrence_sGetPathName $port $st]
    _captureMcpRequireOk $st {GetPathName(port)}
    # Homogeneous package units share this path (e.g. U47/IN+). The
    # occurrence Number carries the mapped package pin, unlike GetPortInst's
    # symbol pin number, which can be the first unit's number for every unit.
    lassign [_captureMcpReadPropertyRecord $port Number] present number
    if {!$present || $number eq {}} {
        error "PIN_NUMBER_NOT_FOUND: occurrence has no package pin Number"
    }
    return [list [DboTclHelper_sGetConstCharPtr $value] $number]
}

proc _captureMcpPinsWalk {st handle outputVar netMapVar} {
    upvar 1 $outputVar output $netMapVar netMap
    set inst [_captureMcpToInstOccurrence $handle]
    set primitive [$inst IsPrimitive $st]
    _captureMcpRequireOk $st {IsPrimitive}
    if {$primitive == 1} {
        set ref [_captureMcpStringOut $inst GetReference {GetReference}]
        set path [_captureMcpStringOut $inst GetPathName {GetPathName}]
        lappend output [join [list C [_captureMcpHex $ref] [_captureMcpHex $path]] "\t"]
        set ports [$inst NewChildrenIter $st $::IterDefs_PORTS]
        _captureMcpRequireOk $st {NewChildrenIter(PORTS)}
        try {
            while {1} {
                set child [$ports NextOccurrence $st]
                if {$child eq {NULL}} { break }
                _captureMcpRequireOk $st {NextOccurrence(port)}
                if {$::_captureMcpQueryCount > $::_captureMcpQueryLimit} { continue }
                if {$::_captureMcpQueryMode ne {net_pins} &&
                    ($ref ne $::_captureMcpQueryRef ||
                     ($::_captureMcpQueryUsePath && $path ne $::_captureMcpQueryPath))} { continue }
                if {[DboBaseObject_GetObjectType $child] != $::DboBaseObject_PORT_OCCURRENCE} {
                    error "UNEXPECTED_OBJECT_TYPE: expected PORT_OCCURRENCE"
                }
                set port [DboOccurrenceToDboPortOccurrence $child]
                set key [_captureMcpPinKey $port $st]
                set connected [info exists netMap($key)]
                set net {}
                if {$connected} { set net $netMap($key) }
                if {$::_captureMcpQueryMode eq {net_pins} &&
                    (!$connected || $net ne $::_captureMcpQueryNet)} { continue }
                set pin [$port GetPortInst $st]
                _captureMcpRequireOk $st {GetPortInst}
                if {$pin eq {NULL}} { error "PIN_NOT_FOUND: occurrence has no pin instance" }
                set number [lindex $key 1]
                if {$::_captureMcpQueryMode eq {pin_net} && $number ne $::_captureMcpQueryNumber} { continue }
                set name [_captureMcpStringOut $pin GetPinName {GetPinName}]
                set row [join [list P [_captureMcpHex $ref] [_captureMcpHex $path] [_captureMcpHex $number] [_captureMcpHex $name] $connected [_captureMcpHex $net]] "\t"]
                # Shared package power pins can appear on every unit. Collapse
                # only identical endpoints, before counting toward the limit.
                if {[info exists ::_captureMcpSeenPins($row)]} { continue }
                set ::_captureMcpSeenPins($row) 1
                incr ::_captureMcpQueryCount
                lappend output $row
            }
        } finally { delete_DboOccurrenceChildrenIter $ports }
    }
    set children [$inst NewChildrenIter $st $::IterDefs_INSTS]
    _captureMcpRequireOk $st {NewChildrenIter(INSTS)}
    try {
        $children Sort $st
        _captureMcpRequireOk $st {Sort}
        while {1} {
            set child [$children NextOccurrence $st]
            if {$child eq {NULL}} { break }
            _captureMcpRequireOk $st {NextOccurrence}
            _captureMcpPinsWalk $st $child output netMap
        }
    } finally { delete_DboOccurrenceChildrenIter $children }
}

set _captureMcpState [DboState]
try {
    set _captureMcpDesign [GetActivePMDesign]
    if {$_captureMcpDesign eq {NULL}} { error "NO_ACTIVE_DESIGN: open a design in Capture" }
    set _captureMcpDesignNameC [DboTclHelper_sMakeCString]
    DboBaseObject_GetName $_captureMcpDesign $_captureMcpDesignNameC
    set _captureMcpDesignName [DboTclHelper_sGetConstCharPtr $_captureMcpDesignNameC]
    set _captureMcpRows [list "CAPTURE_MCP_CONNECTIVITY_V1\t[_captureMcpHex $_captureMcpDesignName]"]
    catch {unset _captureMcpNetMap}
    array set _captureMcpNetMap {}
    catch {unset ::_captureMcpSeenPins}
    array set ::_captureMcpSeenPins {}
    set _captureMcpNetNames {}
    set _captureMcpNets [$_captureMcpDesign NewFlatNetsIter $_captureMcpState]
    _captureMcpRequireOk $_captureMcpState {NewFlatNetsIter}
    try {
        while {1} {
            set _captureMcpNet [$_captureMcpNets NextFlatNet $_captureMcpState]
            if {$_captureMcpNet eq {NULL}} { break }
            _captureMcpRequireOk $_captureMcpState {NextFlatNet}
            set _captureMcpName [_captureMcpStringOut $_captureMcpNet GetName {GetName(flat net)}]
            if {[lsearch -exact $_captureMcpNetNames $_captureMcpName] >= 0} {
                error "NET_NOT_UNIQUE: duplicate flat net names in Active Design"
            }
            lappend _captureMcpNetNames $_captureMcpName
            lappend _captureMcpRows "N\t[_captureMcpHex $_captureMcpName]"
            set _captureMcpPorts [$_captureMcpNet NewPortOccurrencesIter $_captureMcpState $::IterDefs_PRIMITIVES]
            _captureMcpRequireOk $_captureMcpState {NewPortOccurrencesIter}
            try {
                while {1} {
                    set _captureMcpPort [$_captureMcpPorts NextPortOccurrence $_captureMcpState]
                    if {$_captureMcpPort eq {NULL}} { break }
                    _captureMcpRequireOk $_captureMcpState {NextPortOccurrence}
                    set _captureMcpKey [_captureMcpPinKey $_captureMcpPort $_captureMcpState]
                    if {[info exists _captureMcpNetMap($_captureMcpKey)] &&
                        $_captureMcpNetMap($_captureMcpKey) ne $_captureMcpName} {
                        error "PIN_NET_NOT_UNIQUE: one occurrence pin belongs to multiple flat nets"
                    }
                    set _captureMcpNetMap($_captureMcpKey) $_captureMcpName
                }
            } finally { delete_DboFlatNetPortOccurrencesIter $_captureMcpPorts }
        }
    } finally { delete_DboDesignFlatNetsIter $_captureMcpNets }
    set _captureMcpRoot [$_captureMcpDesign GetRootOccurrence $_captureMcpState]
    _captureMcpRequireOk $_captureMcpState {GetRootOccurrence}
    _captureMcpPinsWalk $_captureMcpState $_captureMcpRoot _captureMcpRows _captureMcpNetMap
} finally {
    catch {unset _captureMcpNetMap}
    catch {unset ::_captureMcpSeenPins}
    $_captureMcpState -delete
}
join $_captureMcpRows "\n"
"""


def query_connectivity(runtime_file: Path, arguments: Any, mode: str) -> dict[str, Any]:
    """Read occurrence pins and flat-net connectivity in one bridge command."""
    values = _validate_arguments_object(arguments)
    allowed = {"net_name", "max_results"} if mode == "net_pins" else {"refdes", "path", "max_results"}
    if mode == "pin_net":
        allowed.add("pin_number")
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise InvalidToolArguments(f"Unknown argument(s): {', '.join(unknown)}.")
    refdes = path = number = net_name = None
    if mode == "net_pins":
        net_name = _string_argument(values, "net_name", required=True)
    else:
        refdes = _string_argument(values, "refdes", required=True, max_length=256)
        path = _string_argument(values, "path", max_length=4096)
        if mode == "pin_net":
            number = _string_argument(values, "pin_number", required=True, max_length=256)
    limit = values.get("max_results", 500)
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise InvalidToolArguments(f"max_results must be an integer from 1 through {MAX_RESULTS}.")
    filters = "\n".join([
        f"set ::_captureMcpQueryMode {_tcl_decode_expression(mode)}",
        f"set ::_captureMcpQueryRef {_tcl_decode_expression(refdes or '')}",
        f"set ::_captureMcpQueryPath {_tcl_decode_expression(path or '')}",
        f"set ::_captureMcpQueryNumber {_tcl_decode_expression(number or '')}",
        f"set ::_captureMcpQueryNet {_tcl_decode_expression(net_name or '')}",
        f"set ::_captureMcpQueryUsePath {int(path is not None)}",
        f"set ::_captureMcpQueryLimit {1 if mode == 'pin_net' else limit}",
        "set ::_captureMcpQueryCount 0",
    ])
    raw = _execute_capture_script(runtime_file, _TCL_COMMON + filters + "\n" + _TCL_CONNECTIVITY)
    try:
        lines = raw.splitlines()
        header = lines.pop(0).split("\t")
        if len(header) != 2 or header[0] != "CAPTURE_MCP_CONNECTIVITY_V1":
            raise ValueError
        design = _decode_hex(header[1])
        components: set[tuple[str, str]] = set()
        nets: set[str] = set()
        pins = []
        for line in lines:
            fields = line.split("\t")
            if fields[0] == "C" and len(fields) == 3:
                components.add((_decode_hex(fields[1]), _decode_hex(fields[2])))
            elif fields[0] == "N" and len(fields) == 2:
                nets.add(_decode_hex(fields[1]))
            elif fields[0] == "P" and len(fields) == 7 and fields[5] in {"0", "1"}:
                ref, component_path, pin_number, pin_name, net = (
                    _decode_hex(fields[i]) for i in (1, 2, 3, 4, 6)
                )
                connected = fields[5] == "1"
                if not connected and net:
                    raise ValueError
                pins.append({
                    "occurrence": {"design": design, "refdes": ref, "path": component_path},
                    "pin_number": pin_number, "pin_name": pin_name,
                    "connected": connected,
                    "net": {"design": design, "name": net} if connected else None,
                })
            else:
                raise ValueError
        if any((p["occurrence"]["refdes"], p["occurrence"]["path"]) not in components
               or (p["connected"] and p["net"]["name"] not in nets) for p in pins):
            raise ValueError
    except (ValueError, IndexError) as error:
        raise ToolExecutionError("Capture returned malformed connectivity data.") from error
    if mode == "net_pins":
        if net_name not in nets:
            raise ToolExecutionError("NET_NOT_FOUND: no flat net has the exact requested name.")
        matches = [p for p in pins if p["connected"] and p["net"]["name"] == net_name]
    else:
        targets = [(r, p) for r, p in components if r == refdes and (path is None or p == path)]
        if not targets:
            raise ToolExecutionError("COMPONENT_NOT_FOUND: no component matched.")
        if len(targets) != 1:
            raise ToolExecutionError("COMPONENT_NOT_UNIQUE: supply the exact hierarchical path.")
        matches = [p for p in pins if (p["occurrence"]["refdes"], p["occurrence"]["path"]) == targets[0]]
        if mode == "pin_net":
            matches = [p for p in matches if p["pin_number"] == number]
            if not matches:
                raise ToolExecutionError("PIN_NOT_FOUND: no pin has the exact requested number.")
            if len(matches) != 1:
                raise ToolExecutionError("PIN_NOT_UNIQUE: multiple pins have the requested number.")
            return {"design": design, "pin": matches[0]}
    return {"design": design, "pins": matches[:limit], "count": min(len(matches), limit),
            "truncated": len(matches) > limit}


def _connectivity_tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": {
            **properties,
            "max_results": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "default": 500},
        }, "required": required, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    }


_COMPONENT_PIN_ARGS = {
    "refdes": {"type": "string", "minLength": 1, "maxLength": 256},
    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
}
COMPONENT_PINS_TOOL = _connectivity_tool(
    "capture_get_component_pins",
    "Read all pins of exactly one Active Design component. Use the exact occurrence path when refdes is repeated. Includes unconnected pins and design-wide flat net names.",
    _COMPONENT_PIN_ARGS, ["refdes"],
)
PIN_NET_TOOL = _connectivity_tool(
    "capture_get_pin_net",
    "Read the design-wide flat net connected to a component pin, selected by exact pin number (string). An unconnected pin returns connected:false and net:null.",
    {**_COMPONENT_PIN_ARGS, "pin_number": {"type": "string", "minLength": 1, "maxLength": 256}},
    ["refdes", "pin_number"],
)
NET_PINS_TOOL = _connectivity_tool(
    "capture_get_net_pins",
    "Read component pins across pages and hierarchy on the exact design-wide flat net name returned by capture_get_pin_net. Does not match page-local aliases or bus names.",
    {"net_name": {"type": "string", "minLength": 1}}, ["net_name"],
)
CONNECTIVITY_TOOLS = [COMPONENT_PINS_TOOL, PIN_NET_TOOL, NET_PINS_TOOL]


def build_inspect_selection_script(
    property_names: list[str], max_results: int
) -> str:
    properties = " ".join(_tcl_decode_expression(name) for name in property_names)
    return (
        _TCL_COMMON
        + rf"""
proc _captureMcpAppendSelectionRecord {{index kind rawType supported fields outputVar}} {{
    upvar 1 $outputVar output
    set row [list CAPTURE_MCP_SELECTION_V1 $index [_captureMcpHex $kind] $rawType $supported [expr {{[llength $fields] / 2}}]]
    foreach {{key value}} $fields {{
        lappend row [_captureMcpHex $key] [_captureMcpHex $value]
    }}
    if {{$output ne {{}}}} {{ append output "\n" }}
    append output [join $row "\t"]
}}

proc _captureMcpBaseName {{obj}} {{
    set valueC [DboTclHelper_sMakeCString]
    DboBaseObject_GetName $obj $valueC
    return [DboTclHelper_sGetConstCharPtr $valueC]
}}

proc _captureMcpLocatorFields {{st obj designName pageName kind}} {{
    set objectId [DboBaseObject_GetId $obj $st]
    _captureMcpRequireOk $st {{GetId}}
    return [list locator.design $designName locator.page $pageName locator.kind $kind locator.object_id $objectId]
}}

proc _captureMcpPointFields {{prefix point}} {{
    return [list "$prefix.x" [DboTclHelper_sGetCPointX $point] "$prefix.y" [DboTclHelper_sGetCPointY $point]]
}}

proc _captureMcpConnectionFields {{obj}} {{
    set st [DboState]
    set net [$obj GetNet $st]
    if {{$net eq {{NULL}} || [$st OK] != 1}} {{
        $st -delete
        return [list connected 0 net {{}}]
    }}
    $st -delete
    return [list connected 1 net [_captureMcpStringOut $net GetNetName {{GetNetName(net)}}]]
}}

proc _captureMcpObjectErrorCode {{message}} {{
    if {{[regexp {{^([A-Z][A-Z0-9_]*):}} $message _ code]}} {{ return $code }}
    return OBJECT_INSPECTION_FAILED
}}

set _captureMcpProperties [list {properties}]
set _captureMcpDesign [GetActivePMDesign]
if {{$_captureMcpDesign eq {{NULL}}}} {{
    error "NO_ACTIVE_DESIGN: open a design in Capture before using the MCP server"
}}
set _captureMcpPage [GetActivePage]
set _captureMcpParentOccurrence [GetInstanceOccurrence]
if {{$_captureMcpPage eq {{NULL}} || $_captureMcpParentOccurrence eq {{NULL}}}} {{
    error "SCHEMATIC_VIEW_REQUIRED: focus an open schematic page before inspecting selection"
}}
set _captureMcpDesignNameC [DboTclHelper_sMakeCString]
DboBaseObject_GetName $_captureMcpDesign $_captureMcpDesignNameC
set _captureMcpDesignName [DboTclHelper_sGetConstCharPtr $_captureMcpDesignNameC]
set _captureMcpPageNameC [DboTclHelper_sMakeCString]
DboBaseObject_GetName $_captureMcpPage $_captureMcpPageNameC
set _captureMcpPageName [DboTclHelper_sGetConstCharPtr $_captureMcpPageNameC]
set _captureMcpSelected [GetSelectedObjects]
set _captureMcpSelectionCount [llength $_captureMcpSelected]
set _captureMcpReturnedCount [expr {{$_captureMcpSelectionCount < {max_results} ? $_captureMcpSelectionCount : {max_results}}}]
set _captureMcpTruncated [expr {{$_captureMcpSelectionCount > {max_results}}}]
set _captureMcpOutput {{}}
set _captureMcpState [DboState]
try {{
    for {{set _captureMcpIndex 0}} {{$_captureMcpIndex < $_captureMcpReturnedCount}} {{incr _captureMcpIndex}} {{
        set _captureMcpObject [lindex $_captureMcpSelected $_captureMcpIndex]
        set _captureMcpType -1
        set _captureMcpKind unknown
        set _captureMcpSupported 0
        if {{[catch {{
        set _captureMcpType [DboBaseObject_GetObjectType $_captureMcpObject]
        if {{$_captureMcpType == $::DboBaseObject_DRAWN_INSTANCE ||
                $_captureMcpType == $::DboBaseObject_PLACED_INSTANCE}} {{
            set _captureMcpKind component
            set _captureMcpSupported 1
            set _captureMcpOccurrence [$_captureMcpObject GetObjectOccurrence $_captureMcpParentOccurrence]
            if {{$_captureMcpOccurrence eq {{NULL}}}} {{
                error "COMPONENT_OCCURRENCE_NOT_FOUND: selected page instance has no occurrence in the active hierarchy"
            }}
            set _captureMcpInstOccurrence [_captureMcpToInstOccurrence $_captureMcpOccurrence]
            set _captureMcpPrimitive [$_captureMcpInstOccurrence IsPrimitive $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{IsPrimitive}}
            if {{$_captureMcpPrimitive == 1}} {{
                set _captureMcpFields [_captureMcpComponentFields $_captureMcpState $_captureMcpInstOccurrence $_captureMcpProperties $_captureMcpDesignName $_captureMcpObject $_captureMcpPageName]
                _captureMcpAppendSelectionRecord $_captureMcpIndex component $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
            }} else {{
                set _captureMcpKind hierarchical_block
                set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
                set _captureMcpName [_captureMcpBaseName $_captureMcpObject]
                set _captureMcpPath [_captureMcpStringOut $_captureMcpInstOccurrence GetPathName {{GetPathName}}]
                lassign [_captureMcpReadPropertyRecord $_captureMcpInstOccurrence {{Implementation Type}}] _captureMcpPresent _captureMcpImplementationType
                if {{!$_captureMcpPresent}} {{ set _captureMcpImplementationType {{}} }}
                lappend _captureMcpFields name $_captureMcpName path $_captureMcpPath implementation_type $_captureMcpImplementationType
                _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
            }}
        }} elseif {{$_captureMcpType == $::DboBaseObject_WIRE_SCALAR ||
                $_captureMcpType == $::DboBaseObject_WIRE_BUS}} {{
            set _captureMcpKind wire
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpWireKind [expr {{$_captureMcpType == $::DboBaseObject_WIRE_BUS ? {{bus}} : {{scalar}}}}]
            set _captureMcpNetName [_captureMcpStringOut $_captureMcpObject GetNetName {{GetNetName(wire)}}]
            set _captureMcpStart [$_captureMcpObject GetStartPoint $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetStartPoint}}
            set _captureMcpEnd [$_captureMcpObject GetEndPoint $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetEndPoint}}
            lappend _captureMcpFields wire_kind $_captureMcpWireKind net $_captureMcpNetName
            set _captureMcpFields [concat $_captureMcpFields [_captureMcpPointFields start $_captureMcpStart] [_captureMcpPointFields end $_captureMcpEnd]]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_DBGLOBAL}} {{
            set _captureMcpKind global
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpPinType [$_captureMcpObject GetPinType $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetPinType}}
            lappend _captureMcpFields name [_captureMcpBaseName $_captureMcpObject] pin_type $_captureMcpPinType
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_OFF_PAGE_CONNECTOR}} {{
            set _captureMcpKind off_page_connector
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpLocation [$_captureMcpObject GetLocation $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetLocation}}
            lappend _captureMcpFields name [_captureMcpBaseName $_captureMcpObject]
            set _captureMcpFields [concat $_captureMcpFields [_captureMcpPointFields location $_captureMcpLocation]]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_ALIAS}} {{
            set _captureMcpKind net_alias
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpLocation [$_captureMcpObject GetLocation $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetLocation(alias)}}
            set _captureMcpRotation [DboAlias_sGetRotation $_captureMcpObject $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetRotation(alias)}}
            lappend _captureMcpFields name [_captureMcpBaseName $_captureMcpObject] rotation $_captureMcpRotation
            set _captureMcpFields [concat $_captureMcpFields [_captureMcpPointFields location $_captureMcpLocation]]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_GRAPHIC_BOX_INST}} {{
            set _captureMcpKind graphic_box
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpBox [DboGraphicInstanceToDboGraphicBoxInst $_captureMcpObject]
            lappend _captureMcpFields left [DboGraphicBoxInst_sGetLeft $_captureMcpBox $_captureMcpState] top [DboGraphicBoxInst_sGetTop $_captureMcpBox $_captureMcpState] right [DboGraphicBoxInst_sGetRight $_captureMcpBox $_captureMcpState] bottom [DboGraphicBoxInst_sGetBottom $_captureMcpBox $_captureMcpState] line_style [DboGraphicBoxInst_sGetLineStyle $_captureMcpBox $_captureMcpState] line_width [DboGraphicBoxInst_sGetLineWidth $_captureMcpBox $_captureMcpState] fill_style [DboGraphicBoxInst_sGetFillStyle $_captureMcpBox $_captureMcpState] hatch_style [DboGraphicBoxInst_sGetHatchStyle $_captureMcpBox $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetGraphicBoxFields}}
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_GRAPHIC_LINE_INST}} {{
            set _captureMcpKind graphic_line
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpLine [DboGraphicInstanceToDboGraphicLineInst $_captureMcpObject]
            lappend _captureMcpFields start.x [DboGraphicLineInst_sGetStartX $_captureMcpLine $_captureMcpState] start.y [DboGraphicLineInst_sGetStartY $_captureMcpLine $_captureMcpState] end.x [DboGraphicLineInst_sGetEndX $_captureMcpLine $_captureMcpState] end.y [DboGraphicLineInst_sGetEndY $_captureMcpLine $_captureMcpState] line_style [DboGraphicLineInst_sGetLineStyle $_captureMcpLine $_captureMcpState] line_width [DboGraphicLineInst_sGetLineWidth $_captureMcpLine $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetGraphicLineFields}}
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_GRAPHIC_ELLIPSE_INST}} {{
            set _captureMcpKind graphic_ellipse
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpEllipse [DboGraphicInstanceToDboGraphicEllipseInst $_captureMcpObject]
            lappend _captureMcpFields left [DboGraphicEllipseInst_sGetBoundingBoxLeft $_captureMcpEllipse $_captureMcpState] top [DboGraphicEllipseInst_sGetBoundingBoxTop $_captureMcpEllipse $_captureMcpState] right [DboGraphicEllipseInst_sGetBoundingBoxRight $_captureMcpEllipse $_captureMcpState] bottom [DboGraphicEllipseInst_sGetBoundingBoxBottom $_captureMcpEllipse $_captureMcpState] line_style [DboGraphicEllipseInst_sGetLineStyle $_captureMcpEllipse $_captureMcpState] line_width [DboGraphicEllipseInst_sGetLineWidth $_captureMcpEllipse $_captureMcpState] fill_style [DboGraphicEllipseInst_sGetFillStyle $_captureMcpEllipse $_captureMcpState] hatch_style [DboGraphicEllipseInst_sGetHatchStyle $_captureMcpEllipse $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetGraphicEllipseFields}}
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_COMMENT_TEXT ||
                ([info exists ::DboBaseObject_GRAPHIC_COMMENTTEXT_INST] && $_captureMcpType == $::DboBaseObject_GRAPHIC_COMMENTTEXT_INST)}} {{
            set _captureMcpKind comment_text
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            lappend _captureMcpFields text [_captureMcpBaseName $_captureMcpObject]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_PORT}} {{
            set _captureMcpKind port
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpPinType [$_captureMcpObject GetPinType $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetPinType(port)}}
            set _captureMcpLocation [$_captureMcpObject GetLocation $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetLocation(port)}}
            set _captureMcpConnectionPoint [$_captureMcpObject GetOffsetHotSpot $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetOffsetHotSpot(port)}}
            lappend _captureMcpFields name [_captureMcpBaseName $_captureMcpObject] pin_type $_captureMcpPinType
            set _captureMcpFields [concat $_captureMcpFields [_captureMcpConnectionFields $_captureMcpObject] [_captureMcpPointFields location $_captureMcpLocation] [_captureMcpPointFields connection_point $_captureMcpConnectionPoint]]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_PORT_INSTANCE_SCALAR}} {{
            set _captureMcpKind pin
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            set _captureMcpOwner [$_captureMcpObject GetOwner]
            set _captureMcpStart [$_captureMcpObject GetOffsetStartPoint $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetOffsetStartPoint(pin)}}
            set _captureMcpConnectionPoint [$_captureMcpObject GetOffsetHotSpot $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetOffsetHotSpot(pin)}}
            set _captureMcpPinType [$_captureMcpObject GetPinType $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetPinType(pin)}}
            set _captureMcpPinPosition [$_captureMcpObject GetPinPosition $_captureMcpState]
            _captureMcpRequireOk $_captureMcpState {{GetPinPosition(pin)}}
            lappend _captureMcpFields component_refdes [_captureMcpStringOut $_captureMcpOwner GetReference {{GetReference(pin owner)}}] pin_name [_captureMcpStringOut $_captureMcpObject GetPinName {{GetPinName}}] pin_number [_captureMcpStringOut $_captureMcpObject GetPinNumber {{GetPinNumber}}] pin_type $_captureMcpPinType pin_position $_captureMcpPinPosition
            set _captureMcpFields [concat $_captureMcpFields [_captureMcpConnectionFields $_captureMcpObject] [_captureMcpPointFields start $_captureMcpStart] [_captureMcpPointFields connection_point $_captureMcpConnectionPoint]]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} elseif {{$_captureMcpType == $::DboBaseObject_TITLEBLOCK_INSTANCE}} {{
            set _captureMcpKind title_block
            set _captureMcpSupported 1
            set _captureMcpFields [_captureMcpLocatorFields $_captureMcpState $_captureMcpObject $_captureMcpDesignName $_captureMcpPageName $_captureMcpKind]
            lappend _captureMcpFields page_name $_captureMcpPageName
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType 1 $_captureMcpFields _captureMcpOutput
        }} else {{
            _captureMcpAppendSelectionRecord $_captureMcpIndex unknown $_captureMcpType 0 {{}} _captureMcpOutput
        }}
        }} _captureMcpObjectError]}} {{
            set _captureMcpErrorFields [list error.code [_captureMcpObjectErrorCode $_captureMcpObjectError] error.message $_captureMcpObjectError]
            _captureMcpAppendSelectionRecord $_captureMcpIndex $_captureMcpKind $_captureMcpType $_captureMcpSupported $_captureMcpErrorFields _captureMcpOutput
        }}
    }}
}} finally {{
    $_captureMcpState -delete
}}
set _captureMcpMeta [join [list CAPTURE_MCP_SELECTION_META_V1 $_captureMcpSelectionCount $_captureMcpReturnedCount $_captureMcpTruncated [_captureMcpHex $_captureMcpDesignName] [_captureMcpHex $_captureMcpPageName]] "\t"]
if {{$_captureMcpOutput eq {{}}}} {{
    set _captureMcpMeta
}} else {{
    append _captureMcpMeta "\n" $_captureMcpOutput
}}
"""
    )


def _execute_capture_script(runtime_file: Path, script: str) -> str:
    try:
        descriptor = load_descriptor(runtime_file)
        response = request_json(
            descriptor,
            "POST",
            "/v1/execute",
            {"script": script},
        )
        _validate_completed_result(response)
    except BridgeClientError as error:
        raise ToolExecutionError(str(error)) from error

    if any(
        response[field]
        for field in ("resultTruncated", "stdoutTruncated", "stderrTruncated")
    ):
        raise ToolExecutionError("Capture truncated the operation result; narrow the request.")
    if not response["ok"]:
        message = response["result"].strip() or "Capture Tcl operation failed."
        if response["errorInfo"] and response["errorInfo"].strip() != message:
            message = f"{message}\n{response['errorInfo'].strip()}"
        token = descriptor.get("token", "")
        if isinstance(token, str) and token:
            message = message.replace(token, "[redacted]")
        raise ToolExecutionError(message)
    return response["result"]


def _parse_read_result(raw: str, property_names: list[str]) -> dict[str, Any]:
    lines = raw.splitlines()
    if not lines:
        raise ToolExecutionError("Capture returned an empty component result.")
    meta = lines[0].split("\t")
    if len(meta) != 3 or meta[0] != "CAPTURE_MCP_META_V1":
        raise ToolExecutionError("Capture returned malformed component metadata.")
    try:
        count = int(meta[1])
        truncated_number = int(meta[2])
    except ValueError as error:
        raise ToolExecutionError("Capture returned malformed component metadata.") from error
    if count < 0 or truncated_number not in (0, 1) or count != len(lines) - 1:
        raise ToolExecutionError("Capture returned inconsistent component metadata.")

    components: list[dict[str, Any]] = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) < 2 or fields[0] != "CAPTURE_MCP_COMPONENT_V2":
            raise ToolExecutionError("Capture returned malformed component data.")
        try:
            field_count = int(fields[1])
        except ValueError as error:
            raise ToolExecutionError("Capture returned malformed component data.") from error
        if field_count < 0 or len(fields) != 2 + field_count * 2:
            raise ToolExecutionError("Capture returned malformed component data.")
        decoded_fields = _parse_key_value_fields(fields, 2, "component")
        component = _component_information(decoded_fields, property_names)
        if decoded_fields:
            raise ToolExecutionError("Capture returned unexpected component fields.")
        components.append(component)
    return {"components": components, "count": count, "truncated": bool(truncated_number)}


def _parse_key_value_fields(
    values: list[str], start: int, record_name: str
) -> dict[str, str]:
    fields: dict[str, str] = {}
    for field_index in range(start, len(values), 2):
        key = _decode_hex(values[field_index])
        if key in fields:
            raise ToolExecutionError(
                f"Capture returned duplicate {record_name} fields."
            )
        fields[key] = _decode_hex(values[field_index + 1])
    return fields


def _component_information(
    fields: dict[str, str], property_names: list[str]
) -> dict[str, Any]:
    try:
        component: dict[str, Any] = {
            "kind": "component",
            "design": fields.pop("design"),
            "occurrence": {
                "refdes": fields.pop("occurrence.refdes"),
                "path": fields.pop("occurrence.path"),
            },
            "page_instance": {
                "page": fields.pop("page_instance.page"),
                "object_id": int(fields.pop("page_instance.object_id")),
            },
        }
    except (KeyError, ValueError) as error:
        raise ToolExecutionError("Capture returned malformed component data.") from error
    properties: dict[str, dict[str, Any]] = {}
    for name in property_names:
        present_key = f"property_present:{name}"
        present_raw = fields.pop(present_key, None)
        if present_raw not in ("0", "1"):
            raise ToolExecutionError("Capture returned malformed property data.")
        if present_raw == "1":
            value_key = f"property_value:{name}"
            if value_key not in fields:
                raise ToolExecutionError("Capture returned malformed property data.")
            properties[name] = {"present": True, "value": fields.pop(value_key)}
        else:
            properties[name] = {"present": False}
    component["properties"] = properties
    return component


def _property_presence(present: str, value: str) -> dict[str, Any]:
    if present == "0":
        if value:
            raise ToolExecutionError("Capture returned malformed property-write data.")
        return {"present": False}
    if present == "1":
        return {"present": True, "value": value}
    raise ToolExecutionError("Capture returned malformed property-write data.")


def _parse_set_result(raw: str) -> dict[str, Any]:
    fields = raw.split("\t")
    if len(fields) != 8 or fields[0] != "CAPTURE_MCP_SET_V2":
        raise ToolExecutionError("Capture returned malformed property-write data.")
    decoded = [_decode_hex(field) for field in fields[1:4]]
    before_value = _decode_hex(fields[5])
    after_value = _decode_hex(fields[7])
    return {
        "refdes": decoded[0],
        "path": decoded[1],
        "property": decoded[2],
        "before": _property_presence(fields[4], before_value),
        "after": _property_presence(fields[6], after_value),
    }


def _parse_selection_result(raw: str, property_names: list[str]) -> dict[str, Any]:
    lines = raw.splitlines()
    if not lines:
        raise ToolExecutionError("Capture returned an empty selection result.")
    meta = lines[0].split("\t")
    if len(meta) != 6 or meta[0] != "CAPTURE_MCP_SELECTION_META_V1":
        raise ToolExecutionError("Capture returned malformed selection metadata.")
    try:
        selection_count = int(meta[1])
        returned_count = int(meta[2])
        truncated_number = int(meta[3])
    except ValueError as error:
        raise ToolExecutionError("Capture returned malformed selection metadata.") from error
    if (
        selection_count < 0
        or returned_count < 0
        or returned_count > selection_count
        or truncated_number not in (0, 1)
        or bool(truncated_number) != (returned_count < selection_count)
        or returned_count != len(lines) - 1
    ):
        raise ToolExecutionError("Capture returned inconsistent selection metadata.")
    objects: list[dict[str, Any]] = []
    for line in lines[1:]:
        values = line.split("\t")
        if len(values) < 6 or values[0] != "CAPTURE_MCP_SELECTION_V1":
            raise ToolExecutionError("Capture returned malformed selection data.")
        try:
            selection_index = int(values[1])
            raw_capture_type = int(values[3])
            supported_number = int(values[4])
            field_count = int(values[5])
        except ValueError as error:
            raise ToolExecutionError("Capture returned malformed selection data.") from error
        if (
            selection_index < 0
            or selection_index != len(objects)
            or supported_number not in (0, 1)
            or field_count < 0
            or len(values) != 6 + field_count * 2
        ):
            raise ToolExecutionError("Capture returned malformed selection data.")
        kind = _decode_hex(values[2])
        fields = _parse_key_value_fields(values, 6, "selection")
        record: dict[str, Any] = {
            "selection_index": selection_index,
            "kind": kind,
            "raw_capture_type": raw_capture_type,
            "supported": bool(supported_number),
        }
        if "error.code" in fields:
            try:
                record["error"] = {
                    "code": fields.pop("error.code"),
                    "message": fields.pop("error.message"),
                }
            except KeyError as error:
                raise ToolExecutionError(
                    "Capture returned malformed selection object error."
                ) from error
        elif kind == "component" and supported_number:
            component = _component_information(fields, property_names)
            component.pop("kind")
            record.update(component)
        elif supported_number:
            try:
                record["locator"] = {
                    "design": fields.pop("locator.design"),
                    "page": fields.pop("locator.page"),
                    "kind": fields.pop("locator.kind"),
                    "object_id": int(fields.pop("locator.object_id")),
                }
                if record["locator"]["kind"] != kind:
                    raise ValueError("locator kind mismatch")
                if kind == "hierarchical_block":
                    record.update(
                        {
                            "name": fields.pop("name"),
                            "path": fields.pop("path"),
                            "implementation_type": fields.pop("implementation_type"),
                        }
                    )
                elif kind == "wire":
                    wire_kind = fields.pop("wire_kind")
                    if wire_kind not in ("scalar", "bus"):
                        raise ValueError("invalid wire kind")
                    record.update(
                        {
                            "wire_kind": wire_kind,
                            "net": fields.pop("net"),
                            "start": {
                                "x": int(fields.pop("start.x")),
                                "y": int(fields.pop("start.y")),
                            },
                            "end": {
                                "x": int(fields.pop("end.x")),
                                "y": int(fields.pop("end.y")),
                            },
                        }
                    )
                elif kind == "global":
                    record.update(
                        {
                            "name": fields.pop("name"),
                            "pin_type": int(fields.pop("pin_type")),
                        }
                    )
                elif kind == "port":
                    connected = int(fields.pop("connected"))
                    if connected not in (0, 1):
                        raise ValueError("invalid connected flag")
                    record.update(
                        {
                            "name": fields.pop("name"),
                            "pin_type": int(fields.pop("pin_type")),
                            "connected": bool(connected),
                            "net": fields.pop("net"),
                            "location": {
                                "x": int(fields.pop("location.x")),
                                "y": int(fields.pop("location.y")),
                            },
                            "connection_point": {
                                "x": int(fields.pop("connection_point.x")),
                                "y": int(fields.pop("connection_point.y")),
                            },
                        }
                    )
                elif kind == "pin":
                    connected = int(fields.pop("connected"))
                    if connected not in (0, 1):
                        raise ValueError("invalid connected flag")
                    record.update(
                        {
                            "component_refdes": fields.pop("component_refdes"),
                            "pin_name": fields.pop("pin_name"),
                            "pin_number": fields.pop("pin_number"),
                            "pin_type": int(fields.pop("pin_type")),
                            "pin_position": int(fields.pop("pin_position")),
                            "connected": bool(connected),
                            "net": fields.pop("net"),
                            "start": {
                                "x": int(fields.pop("start.x")),
                                "y": int(fields.pop("start.y")),
                            },
                            "connection_point": {
                                "x": int(fields.pop("connection_point.x")),
                                "y": int(fields.pop("connection_point.y")),
                            },
                        }
                    )
                elif kind == "net_alias":
                    record.update(
                        {
                            "name": fields.pop("name"),
                            "rotation": int(fields.pop("rotation")),
                            "location": {
                                "x": int(fields.pop("location.x")),
                                "y": int(fields.pop("location.y")),
                            },
                        }
                    )
                elif kind in ("graphic_box", "graphic_ellipse"):
                    record.update(
                        {
                            "bounds": {
                                "left": int(fields.pop("left")),
                                "top": int(fields.pop("top")),
                                "right": int(fields.pop("right")),
                                "bottom": int(fields.pop("bottom")),
                            },
                            "line_style": int(fields.pop("line_style")),
                            "line_width": int(fields.pop("line_width")),
                            "fill_style": int(fields.pop("fill_style")),
                            "hatch_style": int(fields.pop("hatch_style")),
                        }
                    )
                elif kind == "graphic_line":
                    record.update(
                        {
                            "start": {
                                "x": int(fields.pop("start.x")),
                                "y": int(fields.pop("start.y")),
                            },
                            "end": {
                                "x": int(fields.pop("end.x")),
                                "y": int(fields.pop("end.y")),
                            },
                            "line_style": int(fields.pop("line_style")),
                            "line_width": int(fields.pop("line_width")),
                        }
                    )
                elif kind == "off_page_connector":
                    record.update(
                        {
                            "name": fields.pop("name"),
                            "location": {
                                "x": int(fields.pop("location.x")),
                                "y": int(fields.pop("location.y")),
                            },
                        }
                    )
                elif kind == "comment_text":
                    record["text"] = fields.pop("text")
                elif kind == "title_block":
                    record["page_name"] = fields.pop("page_name")
                else:
                    raise ValueError("unexpected supported kind")
            except (KeyError, ValueError) as error:
                raise ToolExecutionError(
                    "Capture returned malformed selection object data."
                ) from error
        if fields:
            raise ToolExecutionError("Capture returned unexpected selection fields.")
        objects.append(record)
    return {
        "objects": objects,
        "selection_count": selection_count,
        "returned_count": returned_count,
        "truncated": bool(truncated_number),
    }


def _string_argument(
    arguments: dict[str, Any],
    name: str,
    *,
    required: bool = False,
    max_length: int = MAX_PROPERTY_VALUE_LENGTH,
) -> str | None:
    value = arguments.get(name)
    if value is None and not required:
        return None
    if type(value) is not str:
        raise InvalidToolArguments(f"{name} must be a string.")
    if not value:
        raise InvalidToolArguments(f"{name} must not be empty.")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeError as error:
        raise InvalidToolArguments(f"{name} must be valid UTF-8 text.") from error
    if b"\x00" in encoded:
        raise InvalidToolArguments(f"{name} must not contain a NUL character.")
    if len(value) > max_length:
        raise InvalidToolArguments(f"{name} is too long.")
    return value


def _validate_arguments_object(arguments: Any) -> dict[str, Any]:
    if arguments is None:
        return {}
    if type(arguments) is not dict:
        raise InvalidToolArguments("Tool arguments must be a JSON object.")
    return arguments


def _reject_unknown(values: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise InvalidToolArguments(f"Unknown argument(s): {', '.join(unknown)}.")


def _string_list(value: Any, name: str) -> list[str] | None:
    if value is None:
        return None
    if type(value) is not list or not value:
        raise InvalidToolArguments(f"{name} must be a nonempty array of strings.")
    items: list[str] = []
    for index, item in enumerate(value):
        text = _string_argument({f"{name}[{index}]": item}, f"{name}[{index}]", required=True)
        assert text is not None
        items.append(text)
    return items


def _property_names(arguments: dict[str, Any]) -> list[str]:
    raw_names = arguments.get("property_names", list(DEFAULT_PROPERTIES))
    if type(raw_names) is not list or not raw_names:
        raise InvalidToolArguments("property_names must be a non-empty array.")
    if len(raw_names) > MAX_PROPERTIES_PER_READ:
        raise InvalidToolArguments(
            f"property_names accepts at most {MAX_PROPERTIES_PER_READ} names."
        )
    property_names: list[str] = []
    seen: set[str] = set()
    for index, raw_name in enumerate(raw_names):
        argument_name = f"property_names[{index}]"
        name = _string_argument(
            {argument_name: raw_name},
            argument_name,
            required=True,
            max_length=MAX_PROPERTY_NAME_LENGTH,
        )
        assert name is not None
        if name not in seen:
            seen.add(name)
            property_names.append(name)
    return property_names


def _component_read_arguments(
    values: dict[str, Any], *, extra_allowed: set[str] | None = None
) -> tuple[str | None, str | None, list[str], int]:
    allowed = {"refdes", "path", "property_names", "max_results"} | (
        extra_allowed or set()
    )
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise InvalidToolArguments(f"Unknown argument(s): {', '.join(unknown)}.")
    refdes = _string_argument(values, "refdes", max_length=256)
    path = _string_argument(values, "path", max_length=4096)
    property_names = _property_names(values)
    max_results = values.get("max_results", 500)
    if type(max_results) is not int or not 1 <= max_results <= MAX_RESULTS:
        raise InvalidToolArguments(
            f"max_results must be an integer from 1 through {MAX_RESULTS}."
        )
    return refdes, path, property_names, max_results


def read_component_properties(runtime_file: Path, arguments: Any) -> dict[str, Any]:
    values = _validate_arguments_object(arguments)
    refdes, path, property_names, max_results = _component_read_arguments(values)
    script = build_read_script(refdes, path, property_names, max_results)
    raw = _execute_capture_script(runtime_file, script)
    return _parse_read_result(raw, property_names)


def _property_value_argument(arguments: dict[str, Any]) -> str:
    if "value" not in arguments or type(arguments["value"]) is not str:
        raise InvalidToolArguments("value must be a string.")
    value = arguments["value"]
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeError as error:
        raise InvalidToolArguments("value must be valid UTF-8 text.") from error
    if b"\x00" in encoded:
        raise InvalidToolArguments("value must not contain a NUL character.")
    if len(value) > MAX_PROPERTY_VALUE_LENGTH:
        raise InvalidToolArguments("value is too long.")
    return value


def set_component_property(runtime_file: Path, arguments: Any) -> dict[str, Any]:
    values = _validate_arguments_object(arguments)
    allowed = {"refdes", "path", "property_name", "value"}
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise InvalidToolArguments(f"Unknown argument(s): {', '.join(unknown)}.")
    refdes = _string_argument(values, "refdes", required=True, max_length=256)
    path = _string_argument(values, "path", max_length=4096)
    property_name = _string_argument(
        values,
        "property_name",
        required=True,
        max_length=MAX_PROPERTY_NAME_LENGTH,
    )
    value = _property_value_argument(values)
    assert refdes is not None and property_name is not None
    script = build_set_script(refdes, path, property_name, value)
    raw = _execute_capture_script(runtime_file, script)
    return _parse_set_result(raw)


def inspect_selection(runtime_file: Path, arguments: Any) -> dict[str, Any]:
    values = _validate_arguments_object(arguments)
    allowed = {"property_names", "max_results"}
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise InvalidToolArguments(f"Unknown argument(s): {', '.join(unknown)}.")
    property_names = _property_names(values)
    max_results = values.get("max_results", 100)
    if type(max_results) is not int or not 1 <= max_results <= MAX_SELECTION_RESULTS:
        raise InvalidToolArguments(
            f"max_results must be an integer from 1 through {MAX_SELECTION_RESULTS}."
        )
    script = build_inspect_selection_script(property_names, max_results)
    raw = _execute_capture_script(runtime_file, script)
    return _parse_selection_result(raw, property_names)


INSPECT_SELECTION_TOOL = {
    "name": "capture_inspect_selection",
    "title": "Inspect the current Capture selection",
    "description": (
        "Read the schematic objects selected in the active OrCAD Capture UI at "
        "call time. Use this tool again before a write when the user refers to "
        "the current, newly selected, or just-selected object."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "property_names": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_PROPERTIES_PER_READ,
                "items": {"type": "string", "minLength": 1},
                "default": list(DEFAULT_PROPERTIES),
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_SELECTION_RESULTS,
                "default": 100,
            },
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


READ_TOOL = {
    "name": "capture_read_component_properties",
    "title": "Read Capture component properties",
    "description": (
        "Read effective string properties from components in the active OrCAD Capture "
        "design. Omit refdes/path to list components. A repeated refdes can be narrowed "
        "with the exact hierarchical path returned by this tool."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "refdes": {"type": "string", "minLength": 1},
            "path": {"type": "string", "minLength": 1},
            "property_names": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_PROPERTIES_PER_READ,
                "items": {"type": "string", "minLength": 1},
                "default": list(DEFAULT_PROPERTIES),
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_RESULTS,
                "default": 500,
            },
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}

SET_TOOL = {
    "name": "capture_set_component_property",
    "title": "Set a Capture component property",
    "description": (
        "Set one effective string property on exactly one component in the active "
        "OrCAD Capture design and verify it by immediate readback. The design is not "
        "saved. Supply path when refdes is not unique. This tool does not inspect the "
        "GUI selection; call capture_inspect_selection first when the user means the "
        "current or newly selected component."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "refdes": {"type": "string", "minLength": 1},
            "path": {"type": "string", "minLength": 1},
            "property_name": {"type": "string", "minLength": 1},
            "value": {"type": "string"},
        },
        "required": ["refdes", "property_name", "value"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


READ_DSN_TOOL = {
    "name": "capture_nogui_read_dsn_component_properties",
    "title": "Read component properties from an Offline Design",
    "description": (
        "Read effective string properties from an absolute DSN path without "
        "starting the OrCAD Capture GUI. Uses the vendored capture-dsn-cli on "
        "SPB 17.4. Omit refdes/path to list components. A sibling .DSNlck is "
        "never removed."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "dsn_path": {"type": "string", "minLength": 1},
            "refdes": {"type": "string", "minLength": 1},
            "path": {"type": "string", "minLength": 1},
            "property_names": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_PROPERTIES_PER_READ,
                "items": {"type": "string", "minLength": 1},
                "default": list(DEFAULT_PROPERTIES),
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_RESULTS,
                "default": 500,
            },
            "object_id": {"type": "integer", "minimum": 0, "maximum": 4294967295},
        },
        "required": ["dsn_path"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


SET_DSN_TOOL = {
    "name": "capture_nogui_set_dsn_component_property",
    "title": "Set an Occurrence Property in an Offline Design",
    "description": (
        "Set an occurrence property in a DSN without starting the OrCAD Capture "
        "GUI. The vendored capture-dsn-cli stages a copy, saves it, and verifies "
        "the value in a fresh SPB 17.4 tclsh process before publication. Supply "
        "output_path, or explicitly set in_place to true. A sibling .DSNlck is "
        "never removed; in-place publication fails while that lock exists."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "dsn_path": {"type": "string", "minLength": 1},
            "output_path": {"type": "string", "minLength": 1},
            "in_place": {"type": "boolean", "default": False},
            "refdes": {"type": "string", "minLength": 1},
            "path": {"type": "string", "minLength": 1},
            "property_name": {"type": "string", "minLength": 1},
            "value": {"type": "string"},
            "object_id": {"type": "integer", "minimum": 0, "maximum": 4294967295},
        },
        "required": ["dsn_path", "refdes", "property_name", "value"],
        "oneOf": [
            {
                "required": ["output_path"],
                "properties": {"in_place": {"const": False}},
            },
            {
                "required": ["in_place"],
                "properties": {"in_place": {"const": True}},
                "not": {"required": ["output_path"]},
            },
        ],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def _dsn_tool(
    name: str,
    title: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
    *,
    read_only: bool,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": schema,
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": not read_only,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }


_TRACE_PROPERTIES = {
    "netlist": {"type": "object"},
    "netlist_path": {"type": "string", "minLength": 1},
    "start": {"type": "string", "minLength": 1},
    "pin": {"type": "string", "minLength": 1},
    "depth": {"type": "integer", "minimum": 0},
    "through": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "until": {"type": "string", "minLength": 1},
    "stop_refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "auto_through": {"type": "boolean"},
    "allow_draft": {"type": "boolean"},
    "direction": {"type": "string", "enum": ["any", "downstream"]},
}

READ_BOM_TOOL = _dsn_tool(
    "capture_read_bom",
    "Read the active design as a BOM",
    "Read one BOM row per reference designator from the design open in Capture. "
    "The design is not saved. property_names adds columns besides Value, "
    "Part Reference, and Source Package.",
    {
        "refdes": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "property_names": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
    read_only=True,
)
SET_BOM_TOOL = _dsn_tool(
    "capture_set_bom",
    "Set BOM rows on the active design",
    "Create or replace occurrence properties for one or more reference designators "
    "in the design open in Capture, then read every change back. The design is not "
    "saved. If a later change fails or the readback does not match, already-changed "
    "values are restored to the values read immediately before the batch.",
    {
        "changes": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "object"},
        },
        "watch": {"type": "array", "items": {"type": "string", "minLength": 1}},
    },
    ["changes"],
    read_only=False,
)
EXTRACT_NETLIST_TOOL = _dsn_tool(
    "capture_extract_netlist",
    "Extract a netlist from the active design",
    "Extract a capture-dsn.netlist.v1 document from the design open in Capture. "
    "The design is not saved. A live session has no file hash; source.dsn is "
    "'active' and source.sha256 is empty.",
    {},
    read_only=True,
)
TRACE_TOOL = _dsn_tool(
    "capture_trace_circuit",
    "Trace a passive path on the active design",
    "Trace a passive signal path with capture_circuit. Pass a netlist object or "
    "netlist_path from an earlier extract, or omit both to extract the design "
    "open in Capture. The design is not modified.",
    _TRACE_PROPERTIES,
    ["start"],
    read_only=True,
)
SUBCKT_TOOL = _dsn_tool(
    "capture_build_subckt",
    "Build a SPICE subcircuit from the active design",
    "Trace a passive section of the design open in Capture and return the "
    "capture_circuit SPICE subcircuit. The design is not modified.",
    {**_TRACE_PROPERTIES, "name": {"type": "string", "minLength": 1}},
    ["start"],
    read_only=True,
)
PATTERNS_TOOL = _dsn_tool(
    "capture_scan_patterns",
    "Scan circuit patterns on the active design",
    "Scan capture_circuit patterns against a netlist. Omit netlist to extract "
    "the design open in Capture. The design is not modified.",
    {
        "netlist": {"type": "object"},
        "netlist_path": {"type": "string", "minLength": 1},
    },
    read_only=True,
)
DIFF_NETLISTS_TOOL = _dsn_tool(
    "capture_diff_netlists",
    "Diff two netlist documents",
    "Compare two capture-dsn.netlist.v1 documents with capture_circuit. Each of "
    "old and new is either the document object or a filesystem path. No design "
    "file is opened or saved.",
    {
        "old": {},
        "new": {},
    },
    ["old", "new"],
    read_only=True,
)

OFFLINE_BOM_READ_TOOL = _dsn_tool(
    "capture_offline_bom_read",
    "Read a DSN as a BOM without Capture GUI",
    "Run capture-dsn-cli bom-read on an absolute DSN path. SPB 17.4, output is "
    "the saved file, and a sibling .DSNlck is never removed.",
    {
        "dsn_path": {"type": "string", "minLength": 1},
        "refdes": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "property_names": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
    ["dsn_path"],
    read_only=True,
)
OFFLINE_BOM_SET_TOOL = _dsn_tool(
    "capture_offline_bom_set",
    "Set BOM rows in a DSN without Capture GUI",
    "Run capture-dsn-cli bom-set. The batch is staged, reopened in a fresh "
    "tclsh process, and published only when every change matches. Supply "
    "output_path, or set in_place to true. A sibling .DSNlck is never removed, "
    "and in-place publication fails while the source is locked.",
    {
        "dsn_path": {"type": "string", "minLength": 1},
        "output_path": {"type": "string", "minLength": 1},
        "in_place": {"type": "boolean"},
        "changes": {"type": "array", "minItems": 1, "items": {"type": "object"}},
        "expected_revision": {"type": "string", "minLength": 1},
        "watch": {"type": "array", "items": {"type": "string", "minLength": 1}},
    },
    ["dsn_path", "changes"],
    read_only=False,
)
OFFLINE_NETLIST_TOOL = _dsn_tool(
    "capture_offline_netlist",
    "Extract a netlist from a DSN without Capture GUI",
    "Run capture-dsn-cli netlist. The DSN is opened read-only and is not saved.",
    {
        "dsn_path": {"type": "string", "minLength": 1},
        "output_path": {"type": "string", "minLength": 1},
    },
    ["dsn_path"],
    read_only=True,
)
OFFLINE_NETLIST_DIFF_TOOL = _dsn_tool(
    "capture_offline_netlist_diff",
    "Diff two netlist files without Capture",
    "Run capture-dsn-cli netlist diff. No Cadence process is started.",
    {
        "old_path": {"type": "string", "minLength": 1},
        "new_path": {"type": "string", "minLength": 1},
        "output_path": {"type": "string", "minLength": 1},
    },
    ["old_path", "new_path"],
    read_only=True,
)
OFFLINE_TRACE_TOOL = _dsn_tool(
    "capture_offline_trace",
    "Trace a passive path without Capture GUI",
    "Run capture-dsn-cli trace. Pass dsn_path or netlist_path, not both.",
    {
        "dsn_path": {"type": "string", "minLength": 1},
        "netlist_path": {"type": "string", "minLength": 1},
        "start": {"type": "string", "minLength": 1},
        "pin": {"type": "string", "minLength": 1},
        "depth": {"type": "integer", "minimum": 0},
        "through": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "until": {"type": "string", "minLength": 1},
        "stop_refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "auto_through": {"type": "boolean"},
        "allow_draft": {"type": "boolean"},
        "direction": {"type": "string", "enum": ["any", "downstream"]},
        "output_path": {"type": "string", "minLength": 1},
        "save_netlist": {"type": "string", "minLength": 1},
    },
    ["start"],
    read_only=True,
)
OFFLINE_SUBCKT_TOOL = _dsn_tool(
    "capture_offline_subckt",
    "Export a SPICE subcircuit without Capture GUI",
    "Run capture-dsn-cli subckt. The result's spice field is the CLI stdout. "
    "Pass dsn_path or netlist_path, not both.",
    {
        "dsn_path": {"type": "string", "minLength": 1},
        "netlist_path": {"type": "string", "minLength": 1},
        "start": {"type": "string", "minLength": 1},
        "pin": {"type": "string", "minLength": 1},
        "depth": {"type": "integer", "minimum": 0},
        "through": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "until": {"type": "string", "minLength": 1},
        "name": {"type": "string", "minLength": 1},
        "output_path": {"type": "string", "minLength": 1},
    },
    ["start"],
    read_only=True,
)
OFFLINE_PATTERNS_TOOL = _dsn_tool(
    "capture_offline_patterns",
    "Scan or check circuit patterns without Capture GUI",
    "Run capture-dsn-cli patterns scan (or check). scan requires dsn_path or "
    "netlist_path. Patterns are not written into the design.",
    {
        "patterns_command": {"type": "string", "enum": ["scan", "check"]},
        "dsn_path": {"type": "string", "minLength": 1},
        "netlist_path": {"type": "string", "minLength": 1},
        "patterns_dir": {"type": "string", "minLength": 1},
        "output_path": {"type": "string", "minLength": 1},
    },
    read_only=True,
)

ACTIVE_DSN_TOOLS = (
    READ_BOM_TOOL,
    SET_BOM_TOOL,
    EXTRACT_NETLIST_TOOL,
    TRACE_TOOL,
    SUBCKT_TOOL,
    PATTERNS_TOOL,
    DIFF_NETLISTS_TOOL,
)
OFFLINE_DSN_TOOLS = (
    OFFLINE_BOM_READ_TOOL,
    OFFLINE_BOM_SET_TOOL,
    OFFLINE_NETLIST_TOOL,
    OFFLINE_NETLIST_DIFF_TOOL,
    OFFLINE_TRACE_TOOL,
    OFFLINE_SUBCKT_TOOL,
    OFFLINE_PATTERNS_TOOL,
)


def _server_meta() -> dict[str, Any]:
    return {SERVER_INFO_META_KEY: {"name": SERVER_NAME, "version": SERVER_VERSION}}


def _modern_request(message: dict[str, Any]) -> bool:
    params = message.get("params")
    return (
        type(params) is dict
        and type(params.get("_meta")) is dict
        and params["_meta"].get(PROTOCOL_VERSION_META_KEY) == MODERN_PROTOCOL_VERSION
    )


def _complete_result(value: dict[str, Any], modern: bool) -> dict[str, Any]:
    if not modern:
        return value
    return {"resultType": "complete", **value, "_meta": _server_meta()}


def _tool_result(value: dict[str, Any], modern: bool) -> dict[str, Any]:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return _complete_result(
        {
            "content": [{"type": "text", "text": text}],
            "structuredContent": value,
        },
        modern,
    )


def _tool_error(message: str, modern: bool) -> dict[str, Any]:
    return _complete_result(
        {"content": [{"type": "text", "text": message}], "isError": True}, modern
    )


class CaptureMcpServer:
    def __init__(self, runtime_file: Path, *, offline_adapter: Any | None = None) -> None:
        self.runtime_file = runtime_file
        self.offline_adapter = offline_adapter
        self.legacy_protocol: str | None = None

    def handle(self, message: Any) -> dict[str, Any] | None:
        if type(message) is not dict or message.get("jsonrpc") != "2.0":
            return self._error(None, -32600, "Invalid Request")
        request_id = message.get("id")
        method = message.get("method")
        if type(method) is not str:
            return self._error(request_id, -32600, "Invalid Request")
        is_notification = "id" not in message
        modern = _modern_request(message) or method == "server/discover"
        requested_protocol = self._request_protocol(message)

        if method == "notifications/initialized":
            return None
        if method.startswith("notifications/"):
            return None
        if is_notification:
            return None

        if method == "initialize":
            return self._initialize(request_id, message.get("params"))
        if method == "server/discover":
            result = {
                "supportedVersions": [MODERN_PROTOCOL_VERSION],
                "capabilities": {"tools": {}},
                "instructions": self._instructions(),
                "ttlMs": 86_400_000,
                "cacheScope": "public",
            }
            return self._success(request_id, _complete_result(result, True))
        if requested_protocol is not None and requested_protocol != MODERN_PROTOCOL_VERSION:
            return self._error(
                request_id,
                -32022,
                f"Unsupported protocol version; expected {MODERN_PROTOCOL_VERSION}.",
            )
        if modern and not self._valid_modern_envelope(message):
            return self._error(
                request_id,
                -32022,
                f"Unsupported protocol version; expected {MODERN_PROTOCOL_VERSION}.",
            )
        if method == "ping":
            return self._success(request_id, _complete_result({}, modern))
        if method == "tools/list":
            result: dict[str, Any] = {
                "tools": [
                    INSPECT_SELECTION_TOOL,
                    READ_TOOL,
                    SET_TOOL,
                    *ACTIVE_DSN_TOOLS,
                    *CONNECTIVITY_TOOLS,
                    READ_DSN_TOOL,
                    SET_DSN_TOOL,
                    *OFFLINE_DSN_TOOLS,
                ]
            }
            if modern:
                result.update({"ttlMs": 86_400_000, "cacheScope": "public"})
            return self._success(request_id, _complete_result(result, modern))
        if method == "tools/call":
            return self._call_tool(request_id, message.get("params"), modern)
        return self._error(request_id, -32601, f"Method not found: {method}")

    def _initialize(self, request_id: Any, params: Any) -> dict[str, Any]:
        if type(params) is not dict or type(params.get("protocolVersion")) is not str:
            return self._error(request_id, -32602, "Invalid initialize parameters.")
        requested = params["protocolVersion"]
        negotiated = (
            requested
            if requested in LEGACY_PROTOCOL_VERSIONS
            else LEGACY_PROTOCOL_VERSIONS[-1]
        )
        self.legacy_protocol = negotiated
        return self._success(
            request_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": self._instructions(),
            },
        )

    @staticmethod
    def _instructions() -> str:
        return (
            "Active Design tools operate only on the design open in OrCAD Capture. "
            "Offline Design tools require an explicit absolute DSN path and never infer "
            "it from the active design. When a user refers to "
            "the current, newly selected, or just-selected object, call "
            "capture_inspect_selection immediately before writing. Reuse an earlier "
            "locator only when the user clearly refers to that earlier result. If a "
            "mutation target is ambiguous, refresh the selection or ask; never guess. "
            "Property writes use the occurrence refdes and exact path, change only "
            "in-memory properties, verify readback, and never save the design. "
            "capture_set_bom restores already-changed values when a later change fails "
            "or the readback does not match. Offline tools call capture-dsn-cli against "
            "SPB 17.4: output copy is the default, a sibling .DSNlck is never removed, "
            "and in-place writes fail while that lock exists."
        )

    @staticmethod
    def _request_protocol(message: dict[str, Any]) -> Any | None:
        params = message.get("params")
        if type(params) is not dict or type(params.get("_meta")) is not dict:
            return None
        return params["_meta"].get(PROTOCOL_VERSION_META_KEY)

    @staticmethod
    def _valid_modern_envelope(message: dict[str, Any]) -> bool:
        params = message.get("params")
        if type(params) is not dict or type(params.get("_meta")) is not dict:
            return False
        return params["_meta"].get(PROTOCOL_VERSION_META_KEY) == MODERN_PROTOCOL_VERSION

    def _call_tool(
        self, request_id: Any, params: Any, modern: bool
    ) -> dict[str, Any]:
        if type(params) is not dict or type(params.get("name")) is not str:
            return self._error(request_id, -32602, "Invalid tool call parameters.")
        name = params["name"]
        arguments = params.get("arguments", {})
        try:
            if name == INSPECT_SELECTION_TOOL["name"]:
                value = inspect_selection(self.runtime_file, arguments)
            elif name in {tool["name"] for tool in CONNECTIVITY_TOOLS}:
                mode = {COMPONENT_PINS_TOOL["name"]: "component_pins",
                        PIN_NET_TOOL["name"]: "pin_net",
                        NET_PINS_TOOL["name"]: "net_pins"}[name]
                value = query_connectivity(self.runtime_file, arguments, mode)
            elif name == READ_TOOL["name"]:
                value = read_component_properties(self.runtime_file, arguments)
            elif name == SET_TOOL["name"]:
                value = set_component_property(self.runtime_file, arguments)
            elif name == READ_DSN_TOOL["name"]:
                values = _validate_arguments_object(arguments)
                _reject_unknown(
                    values,
                    {"dsn_path", "refdes", "path", "property_names", "max_results", "object_id"},
                )
                value = self._offline().read_component_properties(values)
            elif name == SET_DSN_TOOL["name"]:
                values = _validate_arguments_object(arguments)
                _reject_unknown(
                    values,
                    {
                        "dsn_path",
                        "output_path",
                        "in_place",
                        "refdes",
                        "path",
                        "property_name",
                        "value",
                        "object_id",
                    },
                )
                value = self._offline().set_component_property(values)
            elif name in {tool["name"] for tool in ACTIVE_DSN_TOOLS}:
                value = self._call_active(name, arguments)
            elif name in {tool["name"] for tool in OFFLINE_DSN_TOOLS}:
                value = self._call_offline(name, arguments)
            else:
                return self._error(request_id, -32602, f"Unknown tool: {name}")
        except (
            InvalidToolArguments,
            ToolExecutionError,
            ActiveCaptureDsnError,
            OfflineCaptureDsnError,
        ) as error:
            return self._success(request_id, _tool_error(str(error), modern))
        except Exception:
            print("capture-mcp: unexpected tool failure", file=sys.stderr)
            return self._success(
                request_id,
                _tool_error("Unexpected Capture MCP server failure.", modern),
            )
        return self._success(request_id, _tool_result(value, modern))

    def _active(self) -> ActiveDesignClient:
        def execute(script: str) -> str:
            try:
                return _execute_capture_script(self.runtime_file, script)
            except ToolExecutionError as error:
                raise ActiveCaptureDsnError(str(error)) from error

        return ActiveDesignClient(execute)

    def _offline(self) -> Any:
        if self.offline_adapter is None:
            raise ToolExecutionError("Offline DSN support is not configured.")
        return self.offline_adapter

    def _call_active(self, name: str, arguments: Any) -> dict[str, Any]:
        values = _validate_arguments_object(arguments)
        client = self._active()
        if name == READ_BOM_TOOL["name"]:
            _reject_unknown(values, {"refdes", "property_names"})
            refdes = _string_list(values.get("refdes"), "refdes")
            extra = (
                _property_names(values) if "property_names" in values else None
            )
            return client.read_bom(refdes=refdes, extra_properties=extra)
        if name == SET_BOM_TOOL["name"]:
            _reject_unknown(values, {"changes", "watch"})
            if type(values.get("changes")) is not list or not values["changes"]:
                raise InvalidToolArguments("changes must be a nonempty array.")
            watch = _string_list(values.get("watch"), "watch")
            return client.set_bom(values["changes"], watch=watch)
        if name == EXTRACT_NETLIST_TOOL["name"]:
            _reject_unknown(values, set())
            return client.extract_netlist()
        if name in {TRACE_TOOL["name"], SUBCKT_TOOL["name"]}:
            _reject_unknown(
                values,
                {
                    "netlist",
                    "netlist_path",
                    "start",
                    "pin",
                    "depth",
                    "through",
                    "until",
                    "stop_refs",
                    "auto_through",
                    "allow_draft",
                    "direction",
                    "name",
                },
            )
            netlist = self._netlist_argument(client, values)
            request = resolve_trace_request(
                netlist, trace_request_from_arguments(values)
            )
            if name == SUBCKT_TOOL["name"]:
                subckt_name = values.get("name") or "traced"
                if type(subckt_name) is not str or not subckt_name:
                    raise InvalidToolArguments("name must be a nonempty string.")
                return client.subckt(netlist, request, name=subckt_name)
            return client.trace(netlist, request)
        if name == PATTERNS_TOOL["name"]:
            _reject_unknown(values, {"netlist", "netlist_path"})
            return client.patterns(self._netlist_argument(client, values))
        if name == DIFF_NETLISTS_TOOL["name"]:
            _reject_unknown(values, {"old", "new"})
            return client.diff(
                load_netlist_document(values.get("old")),
                load_netlist_document(values.get("new")),
            )
        raise ToolExecutionError(f"Unknown tool: {name}")

    def _netlist_argument(
        self, client: ActiveDesignClient, values: dict[str, Any]
    ) -> dict[str, Any]:
        has_document = "netlist" in values
        has_path = "netlist_path" in values
        if has_document and has_path:
            raise InvalidToolArguments("Supply netlist or netlist_path, not both.")
        if has_document:
            if type(values["netlist"]) is not dict:
                raise InvalidToolArguments("netlist must be an object.")
            return values["netlist"]
        if has_path:
            return load_netlist_document(values["netlist_path"])
        return client.extract_netlist()

    def _call_offline(self, name: str, arguments: Any) -> dict[str, Any]:
        values = _validate_arguments_object(arguments)
        adapter = self._offline()
        if name == OFFLINE_BOM_READ_TOOL["name"]:
            _reject_unknown(values, {"dsn_path", "refdes", "property_names"})
            return adapter.read_bom(values)
        if name == OFFLINE_BOM_SET_TOOL["name"]:
            _reject_unknown(
                values,
                {
                    "dsn_path",
                    "output_path",
                    "in_place",
                    "changes",
                    "expected_revision",
                    "watch",
                },
            )
            return adapter.set_bom(values)
        if name == OFFLINE_NETLIST_TOOL["name"]:
            _reject_unknown(values, {"dsn_path", "output_path"})
            return adapter.netlist(values)
        if name == OFFLINE_NETLIST_DIFF_TOOL["name"]:
            _reject_unknown(values, {"old_path", "new_path", "output_path"})
            return adapter.netlist_diff(values)
        if name == OFFLINE_TRACE_TOOL["name"]:
            _reject_unknown(
                values,
                {
                    "dsn_path",
                    "netlist_path",
                    "start",
                    "pin",
                    "depth",
                    "through",
                    "until",
                    "stop_refs",
                    "auto_through",
                    "allow_draft",
                    "direction",
                    "output_path",
                    "save_netlist",
                },
            )
            return adapter.trace(values)
        if name == OFFLINE_SUBCKT_TOOL["name"]:
            _reject_unknown(
                values,
                {
                    "dsn_path",
                    "netlist_path",
                    "start",
                    "pin",
                    "depth",
                    "through",
                    "until",
                    "name",
                    "output_path",
                },
            )
            return adapter.subckt(values)
        if name == OFFLINE_PATTERNS_TOOL["name"]:
            _reject_unknown(
                values,
                {"patterns_command", "dsn_path", "netlist_path", "patterns_dir", "output_path"},
            )
            return adapter.patterns(values)
        raise ToolExecutionError(f"Unknown tool: {name}")

    @staticmethod
    def _success(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(
        request_id: Any, code: int, message: str, data: Any | None = None
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


def serve_stdio(
    server: CaptureMcpServer,
    input_stream: BinaryIO | None = None,
    output_stream: BinaryIO | None = None,
) -> int:
    input_stream = input_stream or sys.stdin.buffer
    output_stream = output_stream or sys.stdout.buffer
    while True:
        line = input_stream.readline(MAX_MESSAGE_BYTES + 1)
        if line == b"":
            return 0
        if len(line) > MAX_MESSAGE_BYTES:
            response = CaptureMcpServer._error(None, -32700, "MCP message is too large.")
            output_stream.write(
                json.dumps(response, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
                + b"\n"
            )
            output_stream.flush()
            return 1
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError):
            response = CaptureMcpServer._error(None, -32700, "Parse error")
        else:
            response = server.handle(message)
        if response is None:
            continue
        encoded = json.dumps(
            response, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8", errors="strict")
        output_stream.write(encoded + b"\n")
        output_stream.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Expose typed OrCAD Capture inspection and property tools over MCP stdio."
    )
    parser.add_argument(
        "--runtime-file",
        type=Path,
        default=default_runtime_file(),
        help="Capture Tcl bridge runtime descriptor (defaults to %%TEMP%%).",
    )
    parser.add_argument(
        "--cadence-root",
        type=Path,
        help=(
            "Cadence SPB 17.4 installation root for offline DSN tools. "
            "Defaults to CAPTURE_CADENCE_ROOT, then C:\\Cadence\\SPB_17.4."
        ),
    )
    parser.add_argument(
        "--offline-read-timeout",
        type=float,
        default=60,
        help="Timeout in seconds for each offline DSN read process.",
    )
    parser.add_argument(
        "--offline-write-timeout",
        type=float,
        default=120,
        help="Timeout in seconds for each offline DSN writer or verifier process.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if (
        not math.isfinite(arguments.offline_read_timeout)
        or not math.isfinite(arguments.offline_write_timeout)
        or arguments.offline_read_timeout <= 0
        or arguments.offline_write_timeout <= 0
    ):
        raise SystemExit("offline timeouts must be greater than zero")
    offline_adapter = OfflineDesignAdapter(
        cadence_root=arguments.cadence_root,
        read_timeout=arguments.offline_read_timeout,
        write_timeout=arguments.offline_write_timeout,
    )
    return serve_stdio(
        CaptureMcpServer(arguments.runtime_file, offline_adapter=offline_adapter)
    )


if __name__ == "__main__":
    raise SystemExit(main())
