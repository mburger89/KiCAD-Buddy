"""PCB layout tools driven through KiCad's live IPC API.

Every mutating tool runs inside a KiCad commit, so each change lands as a single
undoable step in the PCB editor rather than a pile of un-undoable edits.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from .. import ipc
from .common import ToolError, limit, ok, wrap


@contextmanager
def commit(brd: Any, message: str) -> Iterator[None]:
    """Group edits into one undo step in KiCad."""
    handle = brd.begin_commit()
    try:
        yield
    except Exception:
        try:
            brd.drop_commit(handle)
        except Exception:
            pass
        raise
    brd.push_commit(handle, message)


def register(mcp: Any) -> None:
    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------

    @mcp.tool()
    @wrap
    def pcb_summary() -> dict[str, Any]:
        """Overview of the open board: counts, layers, size, nets and net classes.

        A cheap first call before any layout work.
        """
        brd = ipc.board()
        footprints = list(brd.get_footprints())
        tracks = list(brd.get_tracks())
        vias = list(brd.get_vias())
        zones = list(brd.get_zones())
        nets = list(brd.get_nets())

        summary: dict[str, Any] = {
            "board_name": brd.name,
            "counts": {
                "footprints": len(footprints),
                "tracks": len(tracks),
                "vias": len(vias),
                "zones": len(zones),
                "nets": len(nets),
                "pads": len(list(brd.get_pads())),
            },
            "copper_layers": brd.get_copper_layer_count(),
            "enabled_layers": [ipc.layer_name(layer) for layer in brd.get_enabled_layers()],
            "active_layer": ipc.layer_name(brd.get_active_layer()),
        }

        by_side: dict[str, int] = {}
        for footprint in footprints:
            side = ipc.layer_name(footprint.layer)
            by_side[side] = by_side.get(side, 0) + 1
        summary["footprints_by_side"] = by_side

        total_length = 0
        for track in tracks:
            try:
                total_length += track.length()
            except Exception:
                pass
        summary["total_track_length_mm"] = ipc.mm(total_length)

        try:
            boxes = [
                brd.get_item_bounding_box(item)
                for item in footprints
            ]
            boxes = [b for b in boxes if b is not None]
            if boxes:
                min_x = min(b.pos.x for b in boxes)
                min_y = min(b.pos.y for b in boxes)
                max_x = max(b.pos.x + b.size.x for b in boxes)
                max_y = max(b.pos.y + b.size.y for b in boxes)
                summary["component_extents_mm"] = {
                    "x": ipc.mm(min_x),
                    "y": ipc.mm(min_y),
                    "width": ipc.mm(max_x - min_x),
                    "height": ipc.mm(max_y - min_y),
                }
        except Exception:
            pass

        try:
            title = brd.get_title_block_info()
            summary["title_block"] = {
                "title": title.title,
                "date": title.date,
                "revision": title.revision,
                "company": title.company,
            }
        except Exception:
            pass
        return summary

    @mcp.tool()
    @wrap
    def pcb_list_footprints(
        filter: str = "",
        layer: str = "",
        include_pads: bool = False,
        max_items: int = 200,
    ) -> dict[str, Any]:
        """List footprints on the board.

        `filter` matches case-insensitively against reference, value and library id
        (e.g. "C" matches every capacitor refdes, "0402" matches by footprint name).
        `layer` restricts to a side, e.g. "F.Cu" or "B.Cu".
        """
        brd = ipc.board()
        wanted_layer = ipc.layer_id(layer) if layer else None
        needle = filter.lower()

        results = []
        for footprint in brd.get_footprints():
            if wanted_layer is not None and footprint.layer != wanted_layer:
                continue
            data = ipc.describe_footprint(footprint, include_pads=include_pads)
            if needle:
                haystack = " ".join(
                    str(data.get(key, "")) for key in ("reference", "value", "lib_id")
                ).lower()
                if needle not in haystack:
                    continue
            results.append(data)

        results.sort(key=lambda d: _refdes_key(d["reference"]))
        return limit(results, max_items, "footprints")

    @mcp.tool()
    @wrap
    def pcb_get_footprint(reference: str) -> dict[str, Any]:
        """Full detail for one footprint including every pad and its net."""
        brd = ipc.board()
        found = ipc.find_footprints(brd, [reference])
        if not found:
            raise ToolError(f"No footprint with reference {reference!r} on this board.")
        footprint = next(iter(found.values()))
        data = ipc.describe_footprint(footprint, include_pads=True)
        try:
            box = brd.get_item_bounding_box(footprint, include_text=False)
            if box is not None:
                data["bounding_box"] = ipc.box_dict(box)
        except Exception:
            pass
        return data

    @mcp.tool()
    @wrap
    def pcb_list_nets(filter: str = "", netclass: str = "", max_items: int = 300) -> dict[str, Any]:
        """List nets on the board, optionally filtered by name substring or net class."""
        brd = ipc.board()
        nets = brd.get_nets(netclass_filter=netclass or None)
        needle = filter.lower()
        results = [
            {"name": net.name, "code": net.code}
            for net in nets
            if not needle or needle in net.name.lower()
        ]
        results.sort(key=lambda d: d["name"])
        return limit(results, max_items, "nets")

    @mcp.tool()
    @wrap
    def pcb_net_report(net: str) -> dict[str, Any]:
        """Everything on one net: pads, tracks, vias, zones, and total routed length.

        Use this to answer "is this net routed?", "how long is the clock trace?" or
        "which parts are on VBUS?".
        """
        brd = ipc.board()
        net_obj = ipc.resolve_net(brd, net)
        items = list(brd.get_items_by_net(net_obj))

        import kipy.board_types as bt

        pads, tracks, vias, zones, other = [], [], [], [], []
        total_length = 0
        for item in items:
            if isinstance(item, bt.Pad):
                pads.append(ipc.describe_pad(item))
            elif isinstance(item, (bt.Track, bt.ArcTrack)):
                tracks.append(ipc.describe_track(item))
                try:
                    total_length += item.length()
                except Exception:
                    pass
            elif isinstance(item, bt.Via):
                vias.append(ipc.describe_via(item))
            elif isinstance(item, bt.Zone):
                zones.append(ipc.describe_zone(item))
            else:
                other.append(ipc.describe_any(item))

        pad_owner = _pad_owner_index(brd) if pads else {}
        connected_refs = sorted(
            {pad_owner[pad["id"]] for pad in pads if pad["id"] in pad_owner},
            key=_refdes_key,
        )

        return {
            "net": net_obj.name,
            "code": net_obj.code,
            "pad_count": len(pads),
            "track_count": len(tracks),
            "via_count": len(vias),
            "zone_count": len(zones),
            "total_track_length_mm": ipc.mm(total_length),
            "routed": bool(tracks or zones),
            "connected_references": connected_refs,
            "pads": pads[:100],
            "tracks": tracks[:100],
            "vias": vias[:100],
            "zones": zones[:20],
            "other": other[:20],
        }

    @mcp.tool()
    @wrap
    def pcb_list_tracks(
        net: str = "", layer: str = "", max_items: int = 200
    ) -> dict[str, Any]:
        """List copper tracks, optionally filtered by net and/or layer."""
        brd = ipc.board()
        wanted_layer = ipc.layer_id(layer) if layer else None
        results = []
        for track in brd.get_tracks():
            if wanted_layer is not None and track.layer != wanted_layer:
                continue
            if net and (not track.net or track.net.name != net):
                continue
            results.append(ipc.describe_track(track))
        return limit(results, max_items, "tracks")

    @mcp.tool()
    @wrap
    def pcb_list_zones(max_items: int = 100) -> dict[str, Any]:
        """List copper zones and rule areas with their nets, layers and fill state."""
        brd = ipc.board()
        return limit([ipc.describe_zone(z) for z in brd.get_zones()], max_items, "zones")

    @mcp.tool()
    @wrap
    def pcb_stackup() -> dict[str, Any]:
        """Board stackup: every layer with its material, thickness and dielectric."""
        brd = ipc.board()
        stackup = brd.get_stackup()
        layers = []
        for layer in getattr(stackup, "layers", []):
            entry: dict[str, Any] = {}
            for attribute in (
                "name", "type", "material", "thickness", "epsilon_r", "loss_tangent", "color",
            ):
                value = getattr(layer, attribute, None)
                if value not in (None, "", 0):
                    entry[attribute] = ipc.mm(value) if attribute == "thickness" else value
            try:
                entry["layer"] = ipc.layer_name(layer.layer)
            except Exception:
                pass
            layers.append(entry)
        return {
            "copper_layers": brd.get_copper_layer_count(),
            "layers": layers,
        }

    @mcp.tool()
    @wrap
    def pcb_layers() -> dict[str, Any]:
        """Which layers are enabled, which are visible, and which one is active."""
        brd = ipc.board()
        return {
            "active": ipc.layer_name(brd.get_active_layer()),
            "enabled": [ipc.layer_name(layer) for layer in brd.get_enabled_layers()],
            "visible": [ipc.layer_name(layer) for layer in brd.get_visible_layers()],
            "copper_layer_count": brd.get_copper_layer_count(),
        }

    @mcp.tool()
    @wrap
    def pcb_set_active_layer(layer: str) -> dict[str, Any]:
        """Switch the PCB editor's active layer, e.g. "F.Cu" or "B.SilkS"."""
        brd = ipc.board()
        brd.set_active_layer(ipc.layer_id(layer))
        return ok(f"Active layer is now {layer}.")

    @mcp.tool()
    @wrap
    def pcb_get_selection() -> dict[str, Any]:
        """What the user currently has selected in the PCB editor.

        Handy for "do this to what I've got selected" requests.
        """
        brd = ipc.board()
        items = list(brd.get_selection())
        return limit([ipc.describe_any(item) for item in items], 200, "selection")

    @mcp.tool()
    @wrap
    def pcb_select(references: list[str] | None = None, clear_first: bool = True) -> dict[str, Any]:
        """Select footprints by reference in the PCB editor, so the user can see them."""
        brd = ipc.board()
        if clear_first:
            brd.clear_selection()
        if not references:
            return ok("Selection cleared.")
        found = ipc.find_footprints(brd, references)
        missing = sorted({r.upper() for r in references} - {r.upper() for r in found})
        if found:
            brd.add_to_selection(list(found.values()))
        return ok(
            f"Selected {len(found)} footprint(s).",
            selected=sorted(found),
            missing=missing,
        )

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------

    @mcp.tool()
    @wrap
    def pcb_place_footprints(placements: list[dict[str, Any]]) -> dict[str, Any]:
        """Move, rotate, flip or lock footprints.

        Each placement is a dict with `reference` plus any of:
        `x_mm`, `y_mm`, `rotation_deg`, `layer` ("F.Cu"/"B.Cu" to flip side), `locked`.
        Omitted keys are left untouched. All changes land as one undo step.

        Example: [{"reference": "U1", "x_mm": 50, "y_mm": 40, "rotation_deg": 90}]
        """
        if not placements:
            raise ToolError("No placements given.")
        brd = ipc.board()
        references = [str(p["reference"]) for p in placements if p.get("reference")]
        found = ipc.find_footprints(brd, references)
        missing = sorted({r.upper() for r in references} - {r.upper() for r in found})

        changed = []
        with commit(brd, f"Agent bridge: place {len(found)} footprint(s)"):
            updates = []
            for placement in placements:
                reference = str(placement.get("reference", ""))
                footprint = next(
                    (f for ref, f in found.items() if ref.upper() == reference.upper()), None
                )
                if footprint is None:
                    continue
                if "x_mm" in placement or "y_mm" in placement:
                    current = footprint.position
                    footprint.position = ipc.vec(
                        float(placement.get("x_mm", ipc.mm(current.x))),
                        float(placement.get("y_mm", ipc.mm(current.y))),
                    )
                if "rotation_deg" in placement:
                    footprint.orientation = ipc.angle(float(placement["rotation_deg"]))
                if placement.get("layer"):
                    footprint.layer = ipc.layer_id(str(placement["layer"]))
                if "locked" in placement:
                    footprint.locked = bool(placement["locked"])
                updates.append(footprint)
                changed.append(reference)
            if updates:
                brd.update_items(updates)

        return ok(
            f"Updated {len(changed)} footprint(s).", updated=changed, missing=missing
        )

    @mcp.tool()
    @wrap
    def pcb_add_tracks(segments: list[dict[str, Any]]) -> dict[str, Any]:
        """Add copper track segments.

        Each segment: `start_x_mm`, `start_y_mm`, `end_x_mm`, `end_y_mm`, `layer`,
        and optionally `width_mm` and `net` (net name). Omitting `width_mm` takes
        the net's netclass width, matching what the interactive router would draw.

        This draws exactly what you specify - it is not an autorouter and does no
        DRC. Run `pcb_run_drc` afterwards.
        """
        if not segments:
            raise ToolError("No segments given.")
        import kipy.board_types as bt

        brd = ipc.board()
        nets = {net.name: net for net in brd.get_nets()}
        by_net, fallback = _netclass_sizes(brd)

        items = []
        for spec in segments:
            track = bt.Track()
            track.start = ipc.vec(float(spec["start_x_mm"]), float(spec["start_y_mm"]))
            track.end = ipc.vec(float(spec["end_x_mm"]), float(spec["end_y_mm"]))
            track.layer = ipc.layer_id(spec.get("layer", "F.Cu"))
            net_name = str(spec.get("net") or "")
            if net_name:
                if net_name not in nets:
                    raise ToolError(f"No net named {net_name!r} on this board.")
                track.net = nets[net_name]
            if spec.get("width_mm"):
                track.width = ipc.nm(float(spec["width_mm"]))
            else:
                width = _netclass_value(by_net, fallback, net_name, "track_width")
                if not width:
                    raise ToolError(
                        "No width_mm given and no netclass track width to fall back on. "
                        "Pass width_mm - a zero-width track passes silently here and "
                        "then fails DRC."
                    )
                track.width = width
            items.append(track)

        with commit(brd, f"Agent bridge: add {len(items)} track(s)"):
            created = brd.create_items(items)
        return ok(f"Added {len(created)} track segment(s).")

    @mcp.tool()
    @wrap
    def pcb_add_vias(vias: list[dict[str, Any]]) -> dict[str, Any]:
        """Add vias.

        Each via: `x_mm`, `y_mm`, and optionally `diameter_mm`, `drill_mm`, `net`.
        Sizes you leave out come from the net's netclass, matching what the
        interactive router would place.
        """
        if not vias:
            raise ToolError("No vias given.")
        import kipy.board_types as bt

        brd = ipc.board()
        nets = {net.name: net for net in brd.get_nets()}
        by_net, fallback = _netclass_sizes(brd)

        items = []
        for spec in vias:
            via = bt.Via()
            via.position = ipc.vec(float(spec["x_mm"]), float(spec["y_mm"]))
            net_name = str(spec.get("net") or "")
            if net_name:
                if net_name not in nets:
                    raise ToolError(f"No net named {net_name!r} on this board.")
                via.net = nets[net_name]
            for key, attribute, target in (
                ("diameter_mm", "via_diameter", "diameter"),
                ("drill_mm", "via_drill", "drill_diameter"),
            ):
                if spec.get(key):
                    setattr(via, target, ipc.nm(float(spec[key])))
                    continue
                value = _netclass_value(by_net, fallback, net_name, attribute)
                if not value:
                    raise ToolError(
                        f"No {key} given and no netclass value to fall back on. "
                        f"Pass {key} - a zero-sized via passes silently here and "
                        "then fails DRC."
                    )
                setattr(via, target, value)
            items.append(via)

        with commit(brd, f"Agent bridge: add {len(items)} via(s)"):
            created = brd.create_items(items)
        return ok(f"Added {len(created)} via(s).")

    @mcp.tool()
    @wrap
    def pcb_add_text(
        text: str,
        x_mm: float,
        y_mm: float,
        layer: str = "F.SilkS",
        size_mm: float = 1.0,
        thickness_mm: float = 0.15,
        rotation_deg: float = 0.0,
        knockout: bool = False,
    ) -> dict[str, Any]:
        """Place a text item on any layer - silkscreen labels, fab notes, version stamps."""
        import kipy.board_types as bt

        brd = ipc.board()
        item = bt.BoardText()
        item.value = text
        item.position = ipc.vec(x_mm, y_mm)
        item.layer = ipc.layer_id(layer)
        try:
            item.attributes.size = ipc.vec(size_mm, size_mm)
            item.attributes.stroke_width = ipc.nm(thickness_mm)
            if rotation_deg:
                item.attributes.angle = ipc.angle(rotation_deg)
        except Exception:
            pass

        with commit(brd, "Agent bridge: add text"):
            brd.create_items([item])
        return ok(f"Placed text {text!r} on {layer}.")

    @mcp.tool()
    @wrap
    def pcb_add_graphics(shapes: list[dict[str, Any]]) -> dict[str, Any]:
        """Draw graphic shapes - board outlines, keepout markings, fab drawings.

        Each shape has a `type` of line | rect | circle | arc | polygon, a `layer`,
        an optional `width_mm`, and coordinates:
          line:    start_x_mm, start_y_mm, end_x_mm, end_y_mm
          rect:    x1_mm, y1_mm, x2_mm, y2_mm
          circle:  center_x_mm, center_y_mm, radius_mm
          arc:     start_x_mm, start_y_mm, mid_x_mm, mid_y_mm, end_x_mm, end_y_mm
          polygon: points = [[x_mm, y_mm], ...]

        Draw a board outline by putting four lines (or a rect) on "Edge.Cuts".
        """
        if not shapes:
            raise ToolError("No shapes given.")
        import kipy.board_types as bt

        brd = ipc.board()
        items = []
        for spec in shapes:
            kind = str(spec.get("type", "line")).lower()
            layer = ipc.layer_id(spec.get("layer", "Edge.Cuts"))
            width = spec.get("width_mm", 0.1)

            if kind == "line":
                shape = bt.BoardSegment()
                shape.start = ipc.vec(float(spec["start_x_mm"]), float(spec["start_y_mm"]))
                shape.end = ipc.vec(float(spec["end_x_mm"]), float(spec["end_y_mm"]))
            elif kind in ("rect", "rectangle"):
                shape = bt.BoardRectangle()
                shape.top_left = ipc.vec(float(spec["x1_mm"]), float(spec["y1_mm"]))
                shape.bottom_right = ipc.vec(float(spec["x2_mm"]), float(spec["y2_mm"]))
            elif kind == "circle":
                shape = bt.BoardCircle()
                cx, cy = float(spec["center_x_mm"]), float(spec["center_y_mm"])
                shape.center = ipc.vec(cx, cy)
                shape.radius_point = ipc.vec(cx + float(spec["radius_mm"]), cy)
            elif kind == "arc":
                shape = bt.BoardArc()
                shape.start = ipc.vec(float(spec["start_x_mm"]), float(spec["start_y_mm"]))
                shape.mid = ipc.vec(float(spec["mid_x_mm"]), float(spec["mid_y_mm"]))
                shape.end = ipc.vec(float(spec["end_x_mm"]), float(spec["end_y_mm"]))
            elif kind in ("polygon", "poly"):
                points = spec.get("points") or []
                if len(points) < 3:
                    raise ToolError("A polygon needs at least three points.")
                shape = bt.BoardPolygon()
                outline = bt.PolygonWithHoles()
                for x_mm, y_mm in points:
                    outline.outline.append(ipc.vec(float(x_mm), float(y_mm)))
                shape.polygons.append(outline)
            else:
                raise ToolError(
                    f"Unknown shape type {kind!r}. Use line, rect, circle, arc or polygon."
                )

            shape.layer = layer
            try:
                shape.attributes.stroke.width = ipc.nm(float(width))
            except Exception:
                pass
            items.append(shape)

        with commit(brd, f"Agent bridge: add {len(items)} graphic(s)"):
            created = brd.create_items(items)
        return ok(f"Added {len(created)} graphic item(s).")

    @mcp.tool()
    @wrap
    def pcb_paste_kicad_text(contents: str) -> dict[str, Any]:
        """Create board items from raw KiCad S-expression text.

        This is the same format the PCB editor puts on the clipboard, so anything
        KiCad can copy, this can create - complete footprints, groups of tracks,
        dimension objects, whatever. Pair it with `pcb_export_as_text` to copy
        geometry between boards.
        """
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        brd = ipc.board()
        command = ec.ParseAndCreateItemsFromString()
        command.document.CopyFrom(brd.document)
        command.contents = contents
        response = brd.client.send(command, ec.CreateItemsResponse)
        created = len(getattr(response, "created_items", []))
        return ok(f"Created {created} item(s) from pasted text.")

    @mcp.tool()
    @wrap
    def pcb_export_as_text(
        selection_only: bool = False, max_chars: int = 120_000, save_to: str = ""
    ) -> dict[str, Any]:
        """Return the board (or just the current selection) as KiCad S-expression text.

        Useful for exact inspection of geometry the structured tools do not model,
        and as the source side of a copy between boards. Whole boards are large, so
        prefer `selection_only`, or pass `save_to` to write it to a file instead.
        """
        brd = ipc.board()
        content = brd.get_selection_as_string() if selection_only else brd.get_as_string()

        payload: dict[str, Any] = {
            "characters": len(content),
            "selection_only": selection_only,
        }
        if save_to:
            from pathlib import Path

            Path(save_to).write_text(content, encoding="utf-8")
            payload["saved_to"] = save_to
            return payload

        if max_chars and len(content) > max_chars:
            payload["content"] = content[:max_chars]
            payload["truncated"] = True
            payload["hint"] = (
                "Output truncated. Use selection_only=true, raise max_chars, or pass "
                "save_to to write the full text to a file."
            )
        else:
            payload["content"] = content
            payload["truncated"] = False
        return payload

    @mcp.tool()
    @wrap
    def pcb_delete_items(item_ids: list[str]) -> dict[str, Any]:
        """Delete board items by id (ids come back from the list/report tools)."""
        if not item_ids:
            raise ToolError("No item ids given.")
        from kipy.proto.common.types.base_types_pb2 import KIID

        brd = ipc.board()
        kiids = []
        for value in item_ids:
            kiid = KIID()
            kiid.value = value
            kiids.append(kiid)
        with commit(brd, f"Agent bridge: delete {len(kiids)} item(s)"):
            brd.remove_items_by_id(kiids)
        return ok(f"Deleted {len(kiids)} item(s).")

    @mcp.tool()
    @wrap
    def pcb_refill_zones() -> dict[str, Any]:
        """Refill every copper zone and wait for it to finish.

        Do this before exporting gerbers or running DRC after moving copper.
        """
        brd = ipc.board()
        brd.refill_zones(block=True)
        filled = sum(1 for zone in brd.get_zones() if zone.filled)
        return ok(f"Zones refilled ({filled} filled).")

    @mcp.tool()
    @wrap
    def pcb_align_footprints(
        references: list[str], mode: str = "left", spacing_mm: float = 0.0
    ) -> dict[str, Any]:
        """Align or evenly distribute a group of footprints.

        `mode`: left | right | top | bottom | center_x | center_y | row | column.
        `row`/`column` lay parts out evenly using `spacing_mm` between centres.
        """
        brd = ipc.board()
        found = ipc.find_footprints(brd, references)
        if not found:
            raise ToolError("None of those references are on the board.")
        ordered = [found[ref] for ref in sorted(found, key=_refdes_key)]
        positions = [(ipc.mm(f.position.x), ipc.mm(f.position.y)) for f in ordered]
        xs = [p[0] for p in positions]
        ys = [p[1] for p in positions]

        targets: list[tuple[float, float]]
        if mode == "left":
            targets = [(min(xs), y) for _, y in positions]
        elif mode == "right":
            targets = [(max(xs), y) for _, y in positions]
        elif mode == "top":
            targets = [(x, min(ys)) for x, _ in positions]
        elif mode == "bottom":
            targets = [(x, max(ys)) for x, _ in positions]
        elif mode == "center_x":
            mid = sum(xs) / len(xs)
            targets = [(mid, y) for _, y in positions]
        elif mode == "center_y":
            mid = sum(ys) / len(ys)
            targets = [(x, mid) for x, _ in positions]
        elif mode in ("row", "column"):
            if spacing_mm <= 0:
                raise ToolError("spacing_mm must be greater than zero for row/column layout.")
            x0, y0 = positions[0]
            targets = [
                (x0 + i * spacing_mm, y0) if mode == "row" else (x0, y0 + i * spacing_mm)
                for i in range(len(positions))
            ]
        else:
            raise ToolError(
                f"Unknown mode {mode!r}. Use left, right, top, bottom, center_x, "
                "center_y, row or column."
            )

        with commit(brd, f"Agent bridge: align {len(ordered)} footprint(s) ({mode})"):
            for footprint, (x_mm, y_mm) in zip(ordered, targets):
                footprint.position = ipc.vec(x_mm, y_mm)
            brd.update_items(ordered)

        return ok(
            f"Aligned {len(ordered)} footprint(s) using mode {mode!r}.",
            references=sorted(found, key=_refdes_key),
        )

    @mcp.tool()
    @wrap
    def pcb_set_title_block(
        title: str = "",
        revision: str = "",
        company: str = "",
        date: str = "",
    ) -> dict[str, Any]:
        """Update the board's title block. Empty fields are left unchanged."""
        brd = ipc.board()
        info = brd.get_title_block_info()
        if title:
            info.title = title
        if revision:
            info.revision = revision
        if company:
            info.company = company
        if date:
            info.date = date
        brd.set_title_block_info(info)
        return ok("Title block updated.")

    @mcp.tool()
    @wrap
    def pcb_save(save_as: str = "") -> dict[str, Any]:
        """Save the open board. Pass `save_as` to write a copy to a new path instead."""
        brd = ipc.board()
        if save_as:
            brd.save_as(save_as, overwrite=True, include_project=True)
            return ok(f"Board saved to {save_as}.")
        brd.save()
        return ok("Board saved.")

    @mcp.tool()
    @wrap
    def pcb_revert() -> dict[str, Any]:
        """Discard unsaved changes and reload the board from disk. Not undoable."""
        brd = ipc.board()
        brd.revert()
        return ok("Board reverted to its last saved state.")


def _refdes_key(reference: str) -> tuple[str, int, str]:
    """Sort R1, R2, R10 in human order rather than R1, R10, R2."""
    prefix = "".join(ch for ch in reference if ch.isalpha())
    digits = "".join(ch for ch in reference if ch.isdigit())
    return (prefix, int(digits) if digits else 0, reference)


def _netclass_sizes(brd: Any) -> tuple[dict[str, Any], Any]:
    """``(net name -> NetClass, fallback NetClass)`` for sizing new copper.

    kipy leaves a fresh ``Track``'s width and a fresh ``Via``'s diameter and
    drill at zero, and the board accepts them - KiCad draws the geometry and
    then DRC rejects it. So any size the caller does not give is taken from the
    net's netclass, which is the same default the interactive router uses.
    """
    try:
        by_net = brd.get_netclass_for_nets(list(brd.get_nets())) or {}
    except Exception:
        return {}, None
    fallback = next(
        (nc for nc in by_net.values() if getattr(nc, "name", "") == "Default"), None
    )
    if fallback is None and by_net:
        fallback = next(iter(by_net.values()))
    return by_net, fallback


def _netclass_value(
    by_net: dict[str, Any], fallback: Any, net_name: str, attribute: str
) -> int | None:
    for source in (by_net.get(net_name) if net_name else None, fallback):
        value = getattr(source, attribute, 0) if source is not None else 0
        if value:
            return int(value)
    return None


def _pad_owner_index(brd: Any) -> dict[str, str]:
    """Map pad id -> owning footprint reference, built in a single pass."""
    index: dict[str, str] = {}
    try:
        for footprint in brd.get_footprints():
            definition = footprint.definition
            if definition is None:
                continue
            reference = ipc.field_text(footprint, "reference_field")
            for pad in definition.pads:
                index[ipc.item_id(pad)] = reference
    except Exception:
        pass
    return index
