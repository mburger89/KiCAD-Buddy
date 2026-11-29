"""Live connection to a running KiCad instance via the IPC (protobuf/nng) API.

Requires KiCad 9 or newer with *Preferences -> Plugins -> Enable KiCad API server*
turned on. Everything here degrades gracefully: if KiCad is not running, callers
get a clear ``KiCadNotRunning`` error rather than a socket traceback.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Iterable, Sequence

NM_PER_MM = 1_000_000


class KiCadNotRunning(RuntimeError):
    """Raised when the IPC API is unreachable."""


class _Connection:
    """Lazily-created, thread-safe kipy client with automatic reconnection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kicad: Any = None

    def get(self, timeout_ms: int = 5000, force_reconnect: bool = False) -> Any:
        with self._lock:
            if self._kicad is not None and not force_reconnect:
                try:
                    self._kicad.ping()
                    return self._kicad
                except Exception:
                    self._kicad = None
            try:
                from kipy import KiCad
            except ImportError as exc:  # pragma: no cover
                raise KiCadNotRunning(
                    "kicad-python is not installed. Run: pip install kicad-python"
                ) from exc
            try:
                kicad = KiCad(
                    socket_path=os.environ.get("KICAD_API_SOCKET") or None,
                    kicad_token=os.environ.get("KICAD_API_TOKEN") or None,
                    timeout_ms=timeout_ms,
                )
                kicad.ping()
            except Exception as exc:
                raise KiCadNotRunning(
                    "Could not reach KiCad's IPC API. Check that KiCad is running and that "
                    "Preferences -> Plugins -> 'Enable KiCad API server' is ticked "
                    f"(underlying error: {exc})"
                ) from exc
            self._kicad = kicad
            return kicad

    def reset(self) -> None:
        with self._lock:
            self._kicad = None


_CONNECTION = _Connection()


def kicad(timeout_ms: int = 5000, force_reconnect: bool = False) -> Any:
    return _CONNECTION.get(timeout_ms=timeout_ms, force_reconnect=force_reconnect)


def reset_connection() -> None:
    _CONNECTION.reset()


def board() -> Any:
    """Return the open board document, or raise a helpful error."""
    try:
        return kicad().get_board()
    except KiCadNotRunning:
        raise
    except Exception as exc:
        raise KiCadNotRunning(
            f"KiCad is running but no board is open in the PCB editor ({exc})"
        ) from exc


# --------------------------------------------------------------------------
# Units and enums
# --------------------------------------------------------------------------


def mm(value_nm: int | float) -> float:
    """KiCad internal nanometers -> millimetres."""
    return round(float(value_nm) / NM_PER_MM, 6)


def nm(value_mm: float) -> int:
    """Millimetres -> KiCad internal nanometers."""
    return int(round(float(value_mm) * NM_PER_MM))


def vec(x_mm: float, y_mm: float) -> Any:
    from kipy.geometry import Vector2

    return Vector2.from_xy(nm(x_mm), nm(y_mm))


def angle(degrees: float) -> Any:
    from kipy.geometry import Angle

    return Angle.from_degrees(float(degrees))


def point_dict(position: Any) -> dict[str, float]:
    return {"x_mm": mm(position.x), "y_mm": mm(position.y)}


def layer_id(name_or_id: str | int) -> int:
    """Resolve ``"F.Cu"`` / ``"BL_F_Cu"`` / ``0`` to a BoardLayer enum value."""
    import kipy.board_types as bt

    if isinstance(name_or_id, int):
        return name_or_id
    token = str(name_or_id).strip()
    candidates = [token, f"BL_{token.replace('.', '_')}", token.replace(".", "_")]
    lookup = {name: value for name, value in bt.BoardLayer.items()}
    lower = {name.lower(): value for name, value in bt.BoardLayer.items()}
    for candidate in candidates:
        if candidate in lookup:
            return lookup[candidate]
        if candidate.lower() in lower:
            return lower[candidate.lower()]
    raise ValueError(
        f"Unknown layer {name_or_id!r}. Use names like 'F.Cu', 'B.SilkS', 'Edge.Cuts'."
    )


def layer_name(layer_value: int) -> str:
    """BoardLayer enum value -> friendly KiCad layer name (``F.Cu``)."""
    import kipy.board_types as bt

    for name, value in bt.BoardLayer.items():
        if value == layer_value:
            return name[3:].replace("_", ".") if name.startswith("BL_") else name
    return str(layer_value)


def enum_name(enum_type: Any, value: int, strip: str = "") -> str:
    for name, item in enum_type.items():
        if item == value:
            return name[len(strip):] if strip and name.startswith(strip) else name
    return str(value)


# --------------------------------------------------------------------------
# Serialisation of board items to plain JSON-able dicts
# --------------------------------------------------------------------------


def item_id(item: Any) -> str:
    try:
        return str(item.id.value)
    except Exception:
        return ""


def describe_footprint(footprint: Any, include_pads: bool = False) -> dict[str, Any]:
    import kipy.board_types as bt

    definition = getattr(footprint, "definition", None)
    lib_id = ""
    ident = getattr(definition, "id", None)
    if ident is not None:
        # kipy 0.7.1 spells these .library / .name; older drafts used
        # .library_nickname / .entry_name. str() already renders "lib:entry".
        library = getattr(ident, "library", None) or getattr(
            ident, "library_nickname", None
        )
        entry = getattr(ident, "name", None) or getattr(ident, "entry_name", None)
        lib_id = f"{library}:{entry}" if library and entry else str(ident)

    data: dict[str, Any] = {
        "id": item_id(footprint),
        "reference": field_text(footprint, "reference_field"),
        "value": field_text(footprint, "value_field"),
        "datasheet": field_text(footprint, "datasheet_field"),
        "description": field_text(footprint, "description_field"),
        "lib_id": lib_id,
        "layer": layer_name(footprint.layer),
        "position": point_dict(footprint.position),
        "orientation_deg": round(footprint.orientation.degrees, 4),
        "locked": bool(footprint.locked),
    }
    sheet_path = sheet_path_text(footprint)
    if sheet_path:
        data["sheet_path"] = sheet_path
    try:
        attrs = footprint.attributes
        data["attributes"] = {
            "not_in_schematic": bool(getattr(attrs, "not_in_schematic", False)),
            "exclude_from_bom": bool(getattr(attrs, "exclude_from_bill_of_materials", False)),
            "exclude_from_position_files": bool(
                getattr(attrs, "exclude_from_position_files", False)
            ),
            "do_not_populate": bool(getattr(attrs, "do_not_populate", False)),
        }
    except Exception:
        pass
    if include_pads and definition is not None:
        try:
            data["pads"] = [describe_pad(p) for p in definition.pads]
        except Exception:
            data["pads"] = []
    return data


def field_text(footprint: Any, attribute: str) -> str:
    """The string in a footprint field.

    In kipy 0.7.1 ``Field.text`` is a ``BoardText``, not a str - the string sits
    on ``.value``. Taking ``str()`` of the field yields the object repr, which
    is how "BoardText(value=C1, position=...)" used to end up in tool output.
    """
    try:
        text = getattr(footprint, attribute).text
    except Exception:
        return ""
    if isinstance(text, str):
        return text
    return str(getattr(text, "value", "") or "")


def sheet_path_text(footprint: Any) -> str:
    """A footprint's sheet path as KiCad writes it: ``/<uuid>/<uuid>``.

    In kipy 0.7.1 ``SheetPath.path`` is a list of ``KIID`` protobuf messages,
    not strings - the uuid sits on ``.value``. Taking ``str()`` of the list
    yields protobuf text format, which is how ``[value: "..."\n]`` used to end
    up in tool output.
    """
    try:
        parts = footprint.sheet_path.path
    except Exception:
        return ""
    uuids = [p if isinstance(p, str) else str(getattr(p, "value", "") or "") for p in parts]
    uuids = [u for u in uuids if u]
    return "/" + "/".join(uuids) if uuids else ""


def describe_pad(pad: Any) -> dict[str, Any]:
    import kipy.board_types as bt

    return {
        "id": item_id(pad),
        "number": str(pad.number),
        "net": pad.net.name if pad.net else "",
        "position": point_dict(pad.position),
        "type": enum_name(bt.PadType, pad.pad_type, "PT_"),
    }


def describe_track(track: Any) -> dict[str, Any]:
    data = {
        "id": item_id(track),
        "kind": type(track).__name__,
        "layer": layer_name(track.layer),
        "net": track.net.name if track.net else "",
        "width_mm": mm(track.width),
        "start": point_dict(track.start),
        "end": point_dict(track.end),
        "locked": bool(track.locked),
    }
    try:
        data["length_mm"] = mm(track.length())
    except Exception:
        pass
    try:
        data["mid"] = point_dict(track.mid)
    except Exception:
        pass
    return data


def describe_via(via: Any) -> dict[str, Any]:
    import kipy.board_types as bt

    return {
        "id": item_id(via),
        "position": point_dict(via.position),
        "net": via.net.name if via.net else "",
        "diameter_mm": mm(via.diameter),
        "drill_mm": mm(via.drill_diameter),
        "type": enum_name(bt.ViaType, via.type, "VT_"),
        "locked": bool(via.locked),
    }


def describe_zone(zone: Any) -> dict[str, Any]:
    import kipy.board_types as bt

    data: dict[str, Any] = {
        "id": item_id(zone),
        "name": str(zone.name or ""),
        "net": zone.net.name if zone.net else "",
        "layers": [layer_name(layer) for layer in zone.layers],
        "type": enum_name(bt.ZoneType, zone.type, "ZT_"),
        "filled": bool(zone.filled),
        "priority": int(zone.priority),
        "is_rule_area": bool(zone.is_rule_area()),
    }
    try:
        box = zone.bounding_box()
        data["bounding_box"] = box_dict(box)
    except Exception:
        pass
    return data


_UNSET_MATERIALS = ("", "Not specified")


def _material_props(source: Any) -> dict[str, Any]:
    """epsilon_r / loss_tangent / material / thickness_mm of a stackup record, unset ones omitted."""
    out: dict[str, Any] = {}
    material = getattr(source, "material_name", "")
    if material not in _UNSET_MATERIALS:
        out["material"] = material
    for attribute in ("epsilon_r", "loss_tangent"):
        value = getattr(source, attribute, 0)
        if value:
            out[attribute] = round(value, 6)
    thickness = getattr(source, "thickness", 0)
    if thickness:
        out["thickness_mm"] = mm(thickness)
    return out


def describe_stackup_layer(layer: Any) -> dict[str, Any]:
    """One ``BoardStackupLayer`` as a JSON-safe dict (mm). Unset values are omitted."""
    import kipy.board_types as board_types
    from kipy.proto.board import board_pb2

    entry: dict[str, Any] = {
        "type": enum_name(board_pb2.BoardStackupLayerType, layer.type, "BSLT_").lower(),
        "enabled": bool(layer.enabled),
    }
    # Dielectrics sit between copper layers and report BL_UNDEFINED.
    if layer.layer != board_types.BoardLayer.BL_UNDEFINED:
        entry["layer"] = layer_name(layer.layer)
    if layer.user_name:
        entry["user_name"] = layer.user_name
    # Copper carries its material on the layer itself; dielectrics, mask and
    # silk carry it on the type-specific details object below.
    entry.update(_material_props(layer))
    entry["thickness_mm"] = mm(layer.thickness)

    details = layer.soldermask or layer.silkscreen
    if details is not None:
        for key, value in _material_props(details).items():
            entry.setdefault(key, value)

    dielectric = layer.dielectric
    if dielectric is not None:
        kind = enum_name(board_pb2.BoardStackupDielectricType, dielectric.type, "BSDT_").lower()
        if kind not in ("unknown", "none"):
            entry["dielectric_type"] = kind
        sublayers = [_material_props(sub) for sub in dielectric.layers]
        if len(sublayers) == 1:
            for key, value in sublayers[0].items():
                if key != "thickness_mm":
                    entry[key] = value
        elif sublayers:
            entry["sublayers"] = sublayers

    color = layer.color
    if color.alpha > 0:
        entry["color"] = "#" + "".join(
            f"{round(channel * 255):02x}" for channel in (color.red, color.green, color.blue)
        )
    return entry


def describe_stackup(stackup: Any) -> dict[str, Any]:
    """A ``BoardStackup`` as a JSON-safe dict: layers, finish, impedance flag, thickness (mm)."""
    layers = [describe_stackup_layer(layer) for layer in stackup.layers]
    result: dict[str, Any] = {
        "layers": layers,
        "total_thickness_mm": round(
            sum(item["thickness_mm"] for item in layers if item["enabled"]), 6
        ),
        "impedance_controlled": bool(stackup.impedance.is_controlled),
    }
    finish = stackup.finish.type_name
    if finish:
        result["finish"] = finish
    return result


def describe_text(text: Any) -> dict[str, Any]:
    return {
        "id": item_id(text),
        "value": str(text.value),
        "layer": layer_name(text.layer),
        "position": point_dict(text.position),
    }


def box_dict(box: Any) -> dict[str, float]:
    return {
        "x_mm": mm(box.pos.x),
        "y_mm": mm(box.pos.y),
        "width_mm": mm(box.size.x),
        "height_mm": mm(box.size.y),
    }


def describe_any(item: Any) -> dict[str, Any]:
    """Best-effort description of any board item."""
    import kipy.board_types as bt

    if isinstance(item, bt.FootprintInstance):
        return describe_footprint(item)
    if isinstance(item, (bt.Track, bt.ArcTrack)):
        return describe_track(item)
    if isinstance(item, bt.Via):
        return describe_via(item)
    if isinstance(item, bt.Zone):
        return describe_zone(item)
    if isinstance(item, (bt.BoardText, bt.BoardTextBox)):
        return describe_text(item)
    if isinstance(item, bt.Pad):
        return describe_pad(item)
    return {"id": item_id(item), "kind": type(item).__name__}


def resolve_net(brd: Any, name: str) -> Any:
    for net in brd.get_nets():
        if net.name == name:
            return net
    raise ValueError(f"No net named {name!r} on this board")


def find_footprints(brd: Any, references: Iterable[str]) -> dict[str, Any]:
    wanted = {str(r).upper() for r in references}
    found: dict[str, Any] = {}
    for footprint in brd.get_footprints():
        ref = field_text(footprint, "reference_field")
        if ref.upper() in wanted:
            found[ref] = footprint
    return found
