"""Tests that run without KiCad installed.

Anything touching the live IPC API needs a running KiCad, so these cover the
parts that must be right on their own: the S-expression codec, schematic
editing, library-table resolution and project discovery.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_buddy import config, libs, schdoc, sexpr
from kicad_buddy.schdoc import Schematic
from kicad_buddy.sexpr import Sym

SAMPLE_SCH = """\
(kicad_sch
	(version 20250114)
	(generator "eeschema")
	(generator_version "9.0")
	(uuid "1111aaaa-0000-0000-0000-000000000001")
	(paper "A4")
	(lib_symbols
		(symbol "Device:R"
			(pin_numbers (hide yes))
			(property "Reference" "R" (at 2.032 0 90))
			(property "Value" "R" (at 0 0 90))
			(symbol "R_0_1"
				(rectangle (start -1.016 -2.54) (end 1.016 2.54))
			)
		)
	)
	(wire
		(pts (xy 100 100) (xy 120 100))
		(stroke (width 0) (type default))
		(uuid "2222bbbb-0000-0000-0000-000000000002")
	)
	(label "VBUS" (at 100 100 0) (uuid "3333cccc-0000-0000-0000-000000000003"))
	(symbol
		(lib_id "Device:R")
		(at 110 90 0)
		(unit 1)
		(in_bom yes)
		(on_board yes)
		(dnp no)
		(uuid "4444dddd-0000-0000-0000-000000000004")
		(property "Reference" "R1" (at 112 88 0))
		(property "Value" "10k" (at 112 92 0))
		(property "Footprint" "Resistor_SMD:R_0402_1005Metric" (at 110 90 0))
		(pin "1" (uuid "5555eeee-0000-0000-0000-000000000005"))
		(pin "2" (uuid "6666ffff-0000-0000-0000-000000000006"))
		(instances
			(project "demo"
				(path "/1111aaaa-0000-0000-0000-000000000001" (reference "R1") (unit 1))
			)
		)
	)
)
"""

SAMPLE_SYM_LIB = """\
(kicad_symbol_lib
	(version 20241209)
	(generator "kicad_symbol_editor")
	(symbol "MyPart"
		(property "Reference" "U" (at 0 0 0))
		(property "Value" "MyPart" (at 0 0 0))
		(property "Description" "A test part" (at 0 0 0))
		(property "ki_keywords" "test widget" (at 0 0 0))
		(symbol "MyPart_1_1"
			(pin bidirectional line (at 0 5.08 270) (length 2.54)
				(name "IO") (number "1")
			)
		)
	)
)
"""


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / "demo.kicad_sch").write_text(SAMPLE_SCH)
    (tmp_path / "demo.kicad_pcb").write_text('(kicad_pcb (version 20241229) (generator "pcbnew"))')
    (tmp_path / "demo.kicad_pro").write_text("{}")
    return tmp_path


# ---------------------------------------------------------------- sexpr


def test_sexpr_roundtrip_preserves_structure():
    root = sexpr.parse(SAMPLE_SCH)
    again = sexpr.parse(sexpr.dumps(root))
    assert root == again


def test_sexpr_distinguishes_symbols_from_strings():
    root = sexpr.parse('(demo (flag yes) (name "yes"))')
    flag = sexpr.find_first(root, "flag")
    name = sexpr.find_first(root, "name")
    assert isinstance(flag[1], Sym)
    assert isinstance(name[1], str) and not isinstance(name[1], Sym)
    assert '(name "yes")' in sexpr.dumps(root)
    assert "(flag yes)" in sexpr.dumps(root)


def test_sexpr_escapes_quotes_and_newlines():
    root = [Sym("text"), 'a "quoted" line\nand another']
    assert sexpr.parse(sexpr.dumps(root))[1] == 'a "quoted" line\nand another'


def test_sexpr_keeps_the_backslash_on_an_unknown_escape():
    """An unrecognised escape must not silently lose its backslash.

    KiCad escapes backslashes when it writes, so well-formed files never hit
    this. Hand-edited ones and files from other tools do: a Windows path such as
    C:\\Users\\me came back as C:Users me, one character short with nothing to
    show for it. Note "\\r" is still a real escape - a raw native Windows path in
    a quoted string is ambiguous no matter how lenient the reader is, which is
    why library tables use forward slashes.
    """
    assert sexpr.parse(r'(uri "C:\Users\me")')[1] == r"C:\Users\me"
    # round-tripping through our own writer is unaffected: it escapes them
    node = [Sym("uri"), r"C:\Users\me"]
    assert sexpr.parse(sexpr.dumps(node))[1] == r"C:\Users\me"
    # and the escapes that are real still work
    assert sexpr.parse(r'(t "a\nb\tc\\d")')[1] == "a\nb\tc\\d"


def test_sexpr_rejects_unbalanced_input():
    with pytest.raises(ValueError):
        sexpr.parse("(a (b)")


def test_set_value_creates_missing_node():
    root = [Sym("thing")]
    sexpr.set_value(root, "dnp", Sym("yes"))
    assert sexpr.get_value(root, "dnp") == "yes"


# ------------------------------------------------------------- schematic


def test_schematic_reads_symbols_and_skips_lib_cache(project: Path):
    document = Schematic.load(project / "demo.kicad_sch")
    symbols = list(document.symbols())
    assert len(symbols) == 1
    data = schdoc.describe_symbol(symbols[0])
    assert data["reference"] == "R1"
    assert data["value"] == "10k"
    assert data["footprint"].endswith("R_0402_1005Metric")
    assert data["position"] == {"x_mm": 110.0, "y_mm": 90.0, "rotation_deg": 0.0}
    assert data["in_bom"] is True and data["dnp"] is False


def test_set_property_updates_and_creates(project: Path):
    from kicad_buddy.tools.schematic import _set_property

    document = Schematic.load(project / "demo.kicad_sch")
    symbol = document.find_symbol("R1")
    _set_property(symbol, "Value", "22k")
    _set_property(symbol, "MPN", "RC0402FR-0722KL")
    document.save()

    reloaded = Schematic.load(project / "demo.kicad_sch")
    props = sexpr.prop_dict(reloaded.find_symbol("R1"))
    assert props["Value"] == "22k"
    assert props["MPN"] == "RC0402FR-0722KL"
    assert (project / "demo.kicad_sch.bak").exists()


def test_save_output_is_reparseable(project: Path):
    document = Schematic.load(project / "demo.kicad_sch")
    document.save()
    Schematic.load(project / "demo.kicad_sch")  # must not raise


def test_make_symbol_instance_is_wellformed():
    node = schdoc.make_symbol_instance(
        lib_id="Device:C",
        reference="C7",
        value="100n",
        x_mm=50.8,
        y_mm=76.2,
        footprint="Capacitor_SMD:C_0402_1005Metric",
        extra_properties={"MPN": "CL05B104KO5NNNC"},
        project_name="demo",
    )
    props = sexpr.prop_dict(node)
    assert props["Reference"] == "C7"
    assert props["MPN"] == "CL05B104KO5NNNC"
    assert sexpr.get_value(node, "lib_id") == "Device:C"
    instances = sexpr.find_first(node, "instances")
    assert instances is not None
    path = sexpr.find_first(sexpr.find_first(instances, "project"), "path")
    assert sexpr.get_value(path, "reference") == "C7"
    # writing is idempotent: parse(dump(x)) dumps identically
    text = sexpr.dumps(node)
    assert sexpr.dumps(sexpr.parse(text)) == text


def test_find_and_delete_by_uuid(project: Path):
    document = Schematic.load(project / "demo.kicad_sch")
    found = document.find_by_uuid("2222bbbb-0000-0000-0000-000000000002")
    assert found is not None
    parent, node = found
    assert str(node[0]) == "wire"
    parent.remove(node)
    document.save()
    assert Schematic.load(project / "demo.kicad_sch").find_by_uuid(
        "2222bbbb-0000-0000-0000-000000000002"
    ) is None


def test_label_constructors():
    local = schdoc.make_label("VBUS", 10, 20)
    glob = schdoc.make_label("VBUS", 10, 20, kind="global", shape="output")
    assert str(local[0]) == "label"
    assert str(glob[0]) == "global_label"
    assert sexpr.get_value(glob, "shape") == "output"
    with pytest.raises(ValueError):
        schdoc.make_label("X", 0, 0, kind="nonsense")


# ------------------------------------------------------------- libraries


def test_library_table_parsing_and_variable_expansion(tmp_path: Path, monkeypatch):
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    (lib_dir / "MyLib.kicad_sym").write_text(SAMPLE_SYM_LIB)
    (tmp_path / "sym-lib-table").write_text(
        '(sym_lib_table (version 7)\n'
        '  (lib (name "MyLib")(type "KiCad")(uri "${KIPRJMOD}/lib/MyLib.kicad_sym")'
        '(options "")(descr "test"))\n)'
    )
    # libs does `from .config import kicad_config_dirs`, so the name must be
    # patched on libs - patching config leaves the machine's real global
    # library table in play and the assertions below pick up its ~85 entries.
    monkeypatch.setattr(libs, "kicad_config_dirs", lambda: [])
    libs.kicad_path_vars.cache_clear()

    entries = libs.library_tables("sym", tmp_path)
    assert [e.nickname for e in entries] == ["MyLib"]

    resolved = libs.resolve_library("MyLib", "sym", tmp_path)
    assert resolved == lib_dir / "MyLib.kicad_sym"

    found = libs.search_symbols("widget", tmp_path)
    assert found and found[0]["lib_id"] == "MyLib:MyPart"

    definition = libs.extract_symbol_definition("MyLib:MyPart", tmp_path)
    assert definition is not None
    assert definition[1] == "MyLib:MyPart"
    # sub-unit symbols get renamed to match the new key
    child_names = [
        str(c[1]) for c in sexpr.find_all(definition, "symbol") if len(c) > 1
    ]
    assert child_names == ["MyLib:MyPart_1_1"]


def test_extract_symbol_definition_returns_a_copy(tmp_path: Path, monkeypatch):
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    library = lib_dir / "MyLib.kicad_sym"
    library.write_text(SAMPLE_SYM_LIB)
    # as_posix, because KiCad writes library-table URIs with forward slashes on
    # every platform. Interpolating a native Windows path here instead puts raw
    # backslashes inside a quoted s-expression, where "\r" of "...\runneradmin"
    # is a legitimate escape - the URI then parses to a different path and the
    # lookup below returns None.
    (tmp_path / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "MyLib")(type "KiCad")'
        f'(uri "{library.as_posix()}")(options "")(descr "")))'
    )
    # libs does `from .config import kicad_config_dirs`, so the name must be
    # patched on libs - patching config leaves the machine's real global
    # library table in play and the assertions below pick up its ~85 entries.
    monkeypatch.setattr(libs, "kicad_config_dirs", lambda: [])
    libs.kicad_path_vars.cache_clear()

    definition = libs.extract_symbol_definition("MyLib:MyPart", tmp_path)
    definition.append([Sym("mutation"), 1])
    on_disk = libs.load_symbol_library(library)
    assert sexpr.find_first(sexpr.find_first(on_disk, "symbol"), "mutation") is None


# ---------------------------------------------------------------- config


def test_resolve_project_from_directory(project: Path):
    session = config.resolve_project(str(project))
    assert Path(session.project_dir) == project
    assert session.board_file.endswith("demo.kicad_pcb")
    assert session.schematic_file.endswith("demo.kicad_sch")


def test_resolve_project_from_board_file(project: Path):
    session = config.resolve_project(str(project / "demo.kicad_pcb"))
    assert session.schematic_file.endswith("demo.kicad_sch")


def test_resolve_project_rejects_empty_dir(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        config.resolve_project(str(tmp_path))


def test_session_roundtrip(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(config, "SESSION_FILE", tmp_path / "session.json")
    config.write_session(config.Session(project_dir="/tmp/x", source="test"))
    restored = config.read_session()
    assert restored.project_dir == "/tmp/x"
    assert restored.updated_at > 0


# ----------------------------------------------------------------- tools


def test_tool_registration_is_complete():
    import asyncio

    from kicad_buddy.server import build_server

    tools = asyncio.run(build_server().list_tools())
    names = {t.name for t in tools}
    for expected in (
        "kicad_status", "kicad_run_action", "pcb_summary", "pcb_place_footprints",
        "sch_set_properties", "pcb_run_drc", "pcb_fabrication_package",
        "lib_search_symbols",
    ):
        assert expected in names
    for tool in tools:
        assert tool.description, f"{tool.name} has no description"


def test_tools_return_structured_errors_without_kicad(tmp_path: Path, monkeypatch):
    """A tool that cannot reach KiCad must explain itself, not raise."""
    from kicad_buddy.tools.common import wrap
    from kicad_buddy.ipc import KiCadNotRunning

    @wrap
    def boom():
        raise KiCadNotRunning("KiCad is not running")

    result = boom()
    assert result["ok"] is False
    assert result["kind"] == "kicad_not_running"


def test_cli_flag_flattening():
    from kicad_buddy.kcli import _flatten

    flags = _flatten(
        {"layers": ["F.Cu", "B.Cu"], "exclude_dnp": True, "no_x2": False, "precision": 6}
    )
    assert flags == ["--layers", "F.Cu,B.Cu", "--exclude-dnp", "--precision", "6"]


def test_action_catalogue_is_bundled_and_searchable():
    from kicad_buddy import actions

    branches = actions.available_branches()
    assert "10.0" in branches and "9.0" in branches

    catalogue = actions.load_catalogue("10.0")
    assert catalogue["count"] > 700, "catalogue looks truncated"

    # Names really are what KiCad calls them, verified against KiCad's source.
    known = catalogue["actions"]
    for name in (
        "pcbnew.ZoneFiller.zoneFillAll",
        "pcbnew.InteractiveRouter.SingleTrack",
        "common.Control.updatePcbFromSchematic",
        "eeschema.InspectionTool.runERC",
        "pcbnew.DRCTool.runDRC",
    ):
        assert name in known, name
        assert known[name].get("label")

    # Plain-language search hits the right action via label/tooltip, not just name.
    result = actions.list_actions("fill all zones")
    assert any(a["action"] == "pcbnew.ZoneFiller.zoneFillAll" for a in result["actions"])

    scoped = actions.list_actions("route", app="pcbnew")
    assert scoped["count"] >= 1
    assert all(a["app"] == "pcbnew" for a in scoped["actions"])


def test_action_suggestions_for_a_wrong_name():
    from kicad_buddy import actions

    hints = actions.suggest("pcbnew.Control.zoneFillAll")
    assert any("zoneFill" in h["action"] for h in hints)


def test_catalogues_differ_between_kicad_versions():
    """Version-specific catalogues exist because the names genuinely move."""
    from kicad_buddy import actions

    ten = set(actions.load_catalogue("10.0")["actions"])
    nine = set(actions.load_catalogue("9.0")["actions"])
    assert ten - nine and nine - ten


def test_add_symbol_uses_root_sheet_uuid_and_hides_custom_fields(project: Path, monkeypatch):
    """A placed symbol must carry the root sheet's uuid in its instance path, and
    custom fields must not be drawn on the sheet."""
    import asyncio
    import json as _json

    from kicad_buddy.server import build_server

    monkeypatch.setenv("KICAD_BUDDY_PROJECT", str(project))
    server = build_server()
    result = asyncio.run(
        server.call_tool(
            "sch_add_symbol",
            {
                "lib_id": "Device:R",
                "reference": "R99",
                "value": "1k",
                "x_mm": 130.0,
                "y_mm": 90.0,
                "properties": {"MPN": "RC0402FR-071KL"},
            },
        )
    )
    payload = _json.loads(result[0][0].text) if isinstance(result, tuple) else None
    document = Schematic.load(project / "demo.kicad_sch")
    symbol = document.find_symbol("R99")
    assert symbol is not None, payload

    root_uuid = str(sexpr.get_value(document.root, "uuid"))
    instances = sexpr.find_first(symbol, "instances")
    path = sexpr.find_first(sexpr.find_first(instances, "project"), "path")
    assert str(path[1]) == f"/{root_uuid}"

    for prop in sexpr.find_all(symbol, "property"):
        if str(prop[1]) == "MPN":
            effects = sexpr.find_first(prop, "effects")
            assert sexpr.find_first(effects, "hide") is not None
            break
    else:
        raise AssertionError("MPN field was not written")


# ------------------------------------------------------------ plugin manifest


def test_plugin_manifest_meets_kicads_runtime_rules():
    """The bundled plugin.json must satisfy KiCad's own validation.

    KiCad's published JSON schema is laxer than the code that reads it: the
    schema accepts any dotted string, but API_PLUGIN::IsValidIdentifier demands
    reverse-DNS with at least three segments. A two-segment identifier passes
    the schema, ships happily, and is then rejected at load time with no
    toolbar button and only a line in the Plugins preferences panel.
    """
    import json
    import re
    from pathlib import Path as _Path

    manifest_path = (
        _Path(__file__).resolve().parent.parent
        / "src"
        / "kicad_buddy"
        / "plugin"
        / "plugin.json"
    )
    manifest = json.loads(manifest_path.read_text())

    identifier = manifest["identifier"]

    # Two different rules, both from common/api/api_plugin.cpp - the released
    # 10.0.5 tag and the 10.0 branch do not agree, so the identifier has to
    # satisfy both or it breaks on one of them.
    #
    # Released 10.0.5: unanchored, and wxRegEx \w is [alnum_], so hyphens are
    # rejected anywhere in the three matched segments. Existing plugins such as
    # com.github.adamws.kicad-via-patterns only pass because the match is
    # unanchored and their hyphens sit in a trailing fourth segment.
    shipped_re = re.compile(r"[A-Za-z0-9_]{2,}\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+")
    # 10.0 branch: anchored, allows hyphens between segments, disallows "_".
    branch_re = re.compile(
        r"^[a-zA-Z]{2,}(\.([a-zA-Z0-9][a-zA-Z0-9-]*[a-zA-Z0-9]|[a-zA-Z0-9])){2,}$"
    )
    assert shipped_re.search(identifier), (
        f"identifier {identifier!r} is rejected by released KiCad 10.0.5: it needs "
        "three or more dot-separated segments of letters/digits only - no hyphens"
    )
    assert branch_re.match(identifier), (
        f"identifier {identifier!r} is rejected by the KiCad 10.0 branch: it needs "
        "at least three reverse-DNS segments and no underscores"
    )

    action_re = re.compile(r"^[a-zA-Z][-_a-zA-Z0-9.]{0,48}[a-zA-Z0-9]$")
    scopes = {"pcb", "schematic", "footprint", "symbol", "project_manager", "footprint_wizard"}
    assert manifest["runtime"]["type"] in {"python", "exec"}
    assert manifest["actions"], "a plugin with no actions gets no toolbar button"

    for action in manifest["actions"]:
        for key in ("identifier", "name", "description", "entrypoint"):
            assert action.get(key), f"action is missing required key {key!r}"
        assert action_re.match(action["identifier"]), action["identifier"]
        assert set(action.get("scopes", [])) <= scopes, action.get("scopes")
        entrypoint = manifest_path.parent / action["entrypoint"]
        assert entrypoint.exists(), f"entrypoint {entrypoint} does not exist"
        for icon in action.get("icons-light", []) + action.get("icons-dark", []):
            assert (manifest_path.parent / icon).exists(), f"missing icon {icon}"


# ------------------------------------------------------- copper size defaults


class _FakeNetClass:
    def __init__(self, name, track_width=0, via_diameter=0, via_drill=0):
        self.name = name
        self.track_width = track_width
        self.via_diameter = via_diameter
        self.via_drill = via_drill


class _FakeBoard:
    """Just enough board to exercise netclass lookup."""

    def __init__(self, mapping, explode=False):
        self._mapping = mapping
        self._explode = explode

    def get_nets(self):
        return list(self._mapping)

    def get_netclass_for_nets(self, nets):
        if self._explode:
            raise RuntimeError("older kipy has no netclass query")
        return self._mapping


def test_new_copper_is_sized_from_the_netclass():
    """A track or via created without a size must not land on the board at zero.

    kipy defaults Track.width and Via.diameter to 0, and the board accepts it -
    KiCad renders the geometry and DRC then rejects it, which is a slow way to
    find out. Sizes fall back to the net's netclass instead.
    """
    from kicad_buddy.tools.pcb import _netclass_sizes, _netclass_value

    default = _FakeNetClass("Default", track_width=250000, via_diameter=600000, via_drill=300000)
    power = _FakeNetClass("Power", track_width=500000, via_diameter=800000, via_drill=400000)
    board = _FakeBoard({"GND": default, "VBUS": power})

    by_net, fallback = _netclass_sizes(board)
    assert fallback is default, "the class named Default is the board-wide fallback"

    # a net with its own class wins
    assert _netclass_value(by_net, fallback, "VBUS", "track_width") == 500000
    assert _netclass_value(by_net, fallback, "VBUS", "via_diameter") == 800000
    # an unknown or absent net falls back to Default
    assert _netclass_value(by_net, fallback, "NOT_A_NET", "track_width") == 250000
    assert _netclass_value(by_net, fallback, "", "via_drill") == 300000
    # a missing attribute reports None so the caller can raise rather than write 0
    assert _netclass_value(by_net, fallback, "GND", "microvia_drill") is None


def test_netclass_lookup_degrades_quietly_on_older_kipy():
    from kicad_buddy.tools.pcb import _netclass_sizes, _netclass_value

    by_net, fallback = _netclass_sizes(_FakeBoard({}, explode=True))
    assert by_net == {} and fallback is None
    # and then every lookup is None, so the tools raise instead of writing zeros
    assert _netclass_value(by_net, fallback, "GND", "track_width") is None


def test_sheet_path_text_renders_kiid_messages_as_a_plain_path():
    """kipy hands back KIID protobuf messages; str() of the list leaked
    protobuf text format (``[value: "..."\\n]``) into tool output."""
    from types import SimpleNamespace as NS

    from kicad_buddy import ipc

    def footprint(*parts):
        return NS(sheet_path=NS(path=list(parts)))

    assert ipc.sheet_path_text(footprint(NS(value="aaa"), NS(value="bbb"))) == "/aaa/bbb"
    assert ipc.sheet_path_text(footprint("aaa")) == "/aaa"
    assert ipc.sheet_path_text(footprint()) == ""
    assert ipc.sheet_path_text(NS()) == ""


def test_describe_stackup_is_json_safe_and_omits_unset_values():
    """pcb_stackup guessed attribute names and returned raw protobuf values;
    this pins the shape observed on KiCad 10.0.8 (kipy BoardStackup)."""
    from types import SimpleNamespace as NS

    import kipy.board_types as bt
    from kipy.proto.board import board_pb2 as pb

    from kicad_buddy import ipc

    BL, LT, DT = bt.BoardLayer, pb.BoardStackupLayerType, pb.BoardStackupDielectricType
    no_colour = NS(red=0.0, green=0.0, blue=0.0, alpha=0.0)

    def layer(kind, thickness_nm, **kw):
        base = dict(
            layer=BL.BL_UNDEFINED, enabled=True, type=kind, thickness=thickness_nm,
            user_name="", material_name="", color=no_colour,
            dielectric=None, soldermask=None, silkscreen=None,
        )
        base.update(kw)
        return NS(**base)

    copper = layer(LT.BSLT_COPPER, 35000, layer=BL.BL_F_Cu, user_name="F.Cu",
                   material_name="copper", color=NS(red=1.0, green=0.5, blue=0.0, alpha=1.0))
    mask = layer(LT.BSLT_SOLDERMASK, 10000, layer=BL.BL_F_Mask, user_name="F.Mask",
                 soldermask=NS(epsilon_r=3.3, loss_tangent=0.0, material_name="Not specified",
                               thickness=10000))
    silk = layer(LT.BSLT_SILKSCREEN, 0, layer=BL.BL_F_SilkS, user_name="F.Silkscreen",
                 silkscreen=NS(material_name="Not specified"))
    fr4 = NS(epsilon_r=4.4, loss_tangent=0.02, material_name="FR4", thickness=210400)
    prepreg = layer(LT.BSLT_DIELECTRIC, 210400,
                    dielectric=NS(type=DT.BSDT_PREPREG, layers=[fr4]))
    mixed = layer(LT.BSLT_DIELECTRIC, 300000, enabled=False,
                  dielectric=NS(type=DT.BSDT_CORE, layers=[
                      NS(epsilon_r=4.4, loss_tangent=0.0, material_name="FR4", thickness=100000),
                      NS(epsilon_r=3.5, loss_tangent=0.0, material_name="", thickness=200000)]))

    stackup = NS(
        layers=[silk, mask, copper, prepreg, mixed],
        finish=NS(type_name="ENIG"),
        impedance=NS(is_controlled=True),
    )
    result = ipc.describe_stackup(stackup)
    json.dumps(result)  # must not raise

    silk_d, mask_d, copper_d, pre_d, mixed_d = result["layers"]
    assert silk_d == {"type": "silkscreen", "enabled": True, "layer": "F.SilkS",
                      "user_name": "F.Silkscreen", "thickness_mm": 0.0}
    assert mask_d["epsilon_r"] == 3.3 and "material" not in mask_d  # "Not specified" dropped
    assert copper_d["material"] == "copper" and copper_d["color"] == "#ff8000"
    assert pre_d["type"] == "dielectric" and "layer" not in pre_d and "user_name" not in pre_d
    assert pre_d["dielectric_type"] == "prepreg"
    assert (pre_d["material"], pre_d["epsilon_r"], pre_d["loss_tangent"]) == ("FR4", 4.4, 0.02)
    assert [s["thickness_mm"] for s in mixed_d["sublayers"]] == [0.1, 0.2]
    assert result["total_thickness_mm"] == 0.2554  # disabled layer excluded
    assert result["finish"] == "ENIG" and result["impedance_controlled"] is True
