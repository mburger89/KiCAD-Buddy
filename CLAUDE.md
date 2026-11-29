# KiCad Buddy — working notes

An MCP server (62 tools) plus a companion in-KiCad plugin that exposes KiCad 9/10
to an AI assistant. Built from scratch in a prior session; this file is the
handoff so a new session doesn't relearn it.

## Commands

Homebrew Python is externally managed (PEP 668), so this repo uses a venv at
`.venv/` (already gitignored):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest tests/ -q   # 24 tests, no KiCad needed
.venv/bin/kicad-buddy --check         # environment diagnostic
.venv/bin/kicad-buddy --install-plugin
.venv/bin/kicad-buddy                 # run the MCP server on stdio
```

## Architecture: three surfaces, one escape hatch

KiCad has no single API that covers the application. Each module owns one route in:

| Module | Route | Notes |
|---|---|---|
| `ipc.py` | IPC API via `kicad-python` (kipy) | Live board editing. Needs KiCad running **and** Preferences → Plugins → "Enable KiCad API server" |
| `kcli.py` | `kicad-cli` subprocess | Headless. DRC/ERC, all exports, jobsets. The dependable path |
| `sexpr.py` / `schdoc.py` / `libs.py` | Direct file editing | Schematics and libraries |
| `actions.py` | `run_action` by name | Anything with no dedicated API |

`tools/` holds the MCP surface — one module per area, each exposing `register(mcp)`.
`server.py` wires them into FastMCP.

## Facts established by investigation — do not re-derive

**kipy 0.7.1 (latest on PyPI) has no schematic commands.** `kipy/proto/schematic/`
ships `schematic_types_pb2` (labels, lines, text) but `schematic_commands_pb2` is
*empty* — verified by introspection, not docs. This is the whole reason schematic
editing is file-level. Re-check on each kicad-python release; if commands appear,
`tools/schematic.py` should migrate to them.

**`board_jobs_pb2` fails to import** in 0.7.1 — `couldn't resolve name
'.kiapi.common.types.Units'`. The jobs protos are unusable, which is why exports
go through `kicad-cli` rather than the IPC jobs API.

**mcp 2.0 renamed FastMCP.** `mcp.server.fastmcp.FastMCP` is gone; it is now
`mcp.server.mcpserver.MCPServer`. The surface used here (`.tool()`,
`.list_tools()`, `.run()`) is unchanged, so `server.py` imports one then falls
back to the other. Without that shim nothing starts at all under mcp >= 2.

**kipy 0.7.1 attribute names — verified against a live KiCad 10.0.5, not docs.**
Guessed names were wrong in several places and `except Exception: pass` hid it,
so anything new should be introspected against a running KiCad first:

- `Field.text` is a **`BoardText`, not a str** — the string is `field.text.value`.
  `str(field.text)` yields `"BoardText(value=C1, position=...)"`. Use
  `ipc.field_text(footprint, "reference_field")`.
- `LibraryIdentifier` has `.library` / `.name`, *not* `.library_nickname` /
  `.entry_name`. `str(ident)` already renders `"kbd:RC_0603"`.
- **Only PCB documents carry `project.path`.** A schematic document reports
  `project.path == ""` and `project.name == ""`, with just a bare filename in
  `board_filename`. Never treat that as a directory — `Path("")` is `Path(".")`,
  which *is* a directory, so it silently resolves to the working directory.
- **Stackup** (`board.get_stackup()`, verified on 10.0.8 / kipy 0.9.2): `BoardStackup`
  has `layers, finish.type_name, impedance.is_controlled, edge`. Each
  `BoardStackupLayer` has `layer, user_name, type, enabled, thickness` (nm, int),
  `material_name, color` (`.red/.green/.blue/.alpha`, all 0 when unset), plus one of
  `dielectric` (`.type` core/prepreg, `.layers[]` sub-layers with `epsilon_r,
  loss_tangent, material_name, thickness`), `soldermask` (`epsilon_r, loss_tangent,
  material_name, thickness`) or `silkscreen` (`material_name`), else `None`. Dielectrics
  report `layer == BL_UNDEFINED` and an empty `user_name`; `type` is a plain int
  (`BSLT_*`). The details objects need KiCad 10.0.6+. See `ipc.describe_stackup`.
- `GetOpenDocuments(DOCTYPE_PROJECT)` has **no handler** on 10.0.5.
- `RefreshEditor` has **no handler** on 10.0.5, so `kicad_refresh_editor` cannot
  work there. It now raises an actionable error instead of falsely reporting
  success. `common.Control.revert` reloads from disk but discards unsaved editor
  changes and may raise a modal, so it is offered, never fired automatically.

**Power symbols are identified by a `#` refdes prefix, not by lib_id.** Testing
`lib_id.startswith("power:")` only catches the stock library; a project with its
own symbol library (`kbd:+3V3`) files them elsewhere. That is how 90 ground
symbols were counted as parts and reported as `missing_footprints`. See
`tools/schematic._is_power_symbol`.

**Test isolation:** `libs.py` does `from .config import kicad_config_dirs`, so
tests must patch `libs.kicad_config_dirs`. Patching `config.*` leaves the real
global library table live — invisible on a machine without KiCad, an 85-entry
failure on one with it.

**Action names in the bundled catalogue are verified against KiCad's source.**
An earlier hand-written list was ~40% wrong (38 of 96 names invalid). Real names
that read wrong but are correct:

- `pcbnew.ZoneFiller.zoneFillAll` (not `pcbnew.Control.zoneFillAll`)
- `pcbnew.InteractiveRouter.SingleTrack` (capital S, no "route" prefix)
- `common.Control.updatePcbFromSchematic` (`common`, not `pcbnew`)
- `pcbnew.GlobalEdit.cleanupTracksAndVias` (not `pcbnew.Control.*`)

Never hand-write an action name. Search the catalogue.

**`plugin.json` validates against KiCad's official schema.** Fetched from
`go.kicad.org/api/schemas/v1`. Required: `identifier, name, description, runtime,
actions`; each action requires `identifier, name, description, entrypoint`.
`scopes` enum is exactly: `pcb, schematic, footprint, symbol, project_manager,
footprint_wizard`.

**Passing that schema is not enough — the identifier rule is stricter, and it
differs between releases.** `API_PLUGIN::IsValidIdentifier` in
`common/api/api_plugin.cpp` is the real gate, and the released 10.0.5 tag and the
10.0 branch do not agree:

| Source | Regex | Effect |
|---|---|---|
| released `10.0.5` | `[\w\d]{2,}\.[\w\d]+\.[\w\d]+` | unanchored; wxRegEx `\w` is `[alnum_]`, so **no hyphens** in the three matched segments |
| `10.0` branch | `^[a-zA-Z]{2,}(\.([a-zA-Z0-9][a-zA-Z0-9-]*[a-zA-Z0-9]\|[a-zA-Z0-9])){2,}$` | anchored; hyphens allowed, **underscores rejected** |

The published JSON schema accepts far more than either. `org.kicad-buddy`
failed both (only two segments); `org.kicad-buddy.plugin` passed the
branch and still failed the shipped binary. The identifier is now
**`org.kicadbuddy.plugin`** — letters and dots only, which is the sole
shape that satisfies both. `tests/test_bridge.py` encodes both regexes so this
cannot regress. Plugins like `com.github.adamws.kicad-via-patterns` get away with
hyphens only because 10.0.5's match is unanchored and the hyphens sit in a fourth
trailing segment.

A rejected manifest is quiet: no button, no dialog, just a line in Preferences →
Plugins. Always check that panel first.

**Plugin install mechanics (verified on macOS, KiCad 10.0.5).**

- Install dir `~/Documents/KiCad/10.0/plugins/<anything>/` is correct — the
  directory name need not match the identifier. (`3rdparty/plugins/` is where the
  Plugin and Content Manager puts its own installs; both are scanned.)
- KiCad builds a **per-plugin virtualenv** from `requirements.txt` at
  `~/Library/Caches/KiCad/10.0/python-environments/<identifier>/`, and runs the
  entrypoint with **Python 3.9**. Keep the plugin 3.9-compatible — the rest of
  the project does not have to be.
- `kicad_run_action("common.API.pluginsReload")` re-reads and re-validates
  manifests live, so identifier fixes can be iterated without restarting. It does
  **not** rebuild toolbars — a new button only appears after a KiCad restart.
- A saved toolbar customisation can also suppress new plugin buttons; a default
  layout is `{"toolbars": []}` in
  `~/Library/Preferences/kicad/10.0/toolbars/<app>-toolbars.json`.

**Network:** `gitlab.com` was proxy-blocked from the cloud sandbox;
`raw.githubusercontent.com/KiCad/kicad-source-mirror` works and serves byte-identical
files. Branches `10.0` and `9.0` exist there. On a local machine either should work.

## Regenerating the action catalogue

`src/kicad_buddy/data/actions-{10.0,9.0}.json` are extracted from `TOOL_ACTION`
definitions in KiCad source. For a new release, re-run the extraction against the
matching branch over these files:

```
common/tool/actions.cpp
pcbnew/tools/pcb_actions.cpp
eeschema/tools/sch_actions.cpp      # was ee_actions.cpp before KiCad 10
gerbview/tools/gerbview_actions.cpp
pagelayout_editor/tools/pl_actions.cpp
3d-viewer/3d_viewer/tools/eda_3d_actions.cpp
```

Parse `TOOL_ACTION \w+::\w+\s*\((.*?)\);` blocks, then `.Name("...")`,
`.FriendlyName(_("..."))` / `.MenuText(...)`, `.Tooltip(_("..."))`. Counts as of
now: 850 actions for 10.0, 775 for 9.0 (122 added / 47 removed between them —
this drift is why catalogues are per-version).

## Conventions

- **Units:** every tool argument and return value is millimetres and degrees.
  KiCad's internal nanometres stay inside `ipc.py` (`ipc.mm()` / `ipc.nm()`).
- **Errors:** every tool is wrapped in `tools/common.wrap`, which converts
  exceptions into `{"ok": false, "error": ..., "kind": ...}`. Tools should raise
  `ToolError` with a message the model can act on, never leak a traceback.
- **Board edits** go inside `tools/pcb.commit(board, message)` so each change is
  one undo step in KiCad.
- **File edits** write a `.bak` and call `schdoc.guard_open_document()` to warn
  when KiCad has the file open. That guard keys off KiCad's `~<name>.lck` lock
  file, which is on disk and version-proof; the IPC route behind it is only a
  fallback (see the schematic `project.path` note above). Always tell the caller
  to run `kicad_refresh_editor` afterwards — though on 10.0.5 it cannot work.
- **Long lists** go through `tools/common.limit()` so a big board can't flood context.

## Live verification status

Exercised against KiCad 10.0.5 on macOS with a real, fully-routed 4-layer board.
**All 8 steps of the original checklist now pass.**

| # | Check | Result |
|---|---|---|
| 1 | `--check` | kicad-cli 10.0.5, IPC connected, 849 actions |
| 2 | `kicad_status` | works |
| 3 | plugin install | **works end to end** — button appears in the PCB editor's top toolbar, and clicking it writes `session.json` with `source: kicad-ipc-plugin`. Confirmed genuine by `api_socket` being populated (`ipc:///tmp/kicad/api.sock`); only KiCad sets that, manual runs leave it `""` |
| 4 | `pcb_summary`, `pcb_list_footprints` | work (after the `field_text` / `lib_id` fixes) |
| 5 | `pcb_place_footprints` + undo | moves, and **one** undo restores it exactly |
| 6 | `pcb_run_drc` | parses correctly |
| 7 | `sch_set_properties` | round-trips; `.bak` written; open-document guard fires |
| 8 | `zoneFillAll` | `RAS_OK`, zones fill |

### Known problems, not yet fixed

- **Schematic writes reformat the whole file.** The s-expression codec's
  pretty-printer differs from KiCad's, so setting a single property re-serialises
  the entire document — on a mid-sized schematic that was a 23,000-line diff for
  a one-field change. Parse trees were verified equivalent, so nothing is lost,
  but it destroys reviewability for anyone version-controlling their design.
  Making the writer preserve original formatting is the highest-value fix left.
  Until then, prefer a targeted edit for small changes such as a title block.
- **`kicad-cli` stderr floods tool results.** Every CLI call carries ~45 lines of
  Fontconfig warnings straight into the model's context. Filter stderr in
  `kcli.py`.
- `kicad_refresh_editor` cannot work on 10.0.5 (no handler) — see above.

### Still unverified

- `pcb_add_graphics` polygon construction (`PolygonWithHoles` outline API).
- `sch_add_symbol` instance paths on **hierarchical** designs — only flat
  schematics (`sheets: []`) have been exercised, so the multi-sheet path still
  writes the root sheet uuid untested.

### Debugging the plugin — what does and does not work

- **The Plugins preferences panel appends to a log, it does not replace it.**
  A stale error from a previous manifest stays on screen and reads exactly like a
  current failure. To get a trustworthy reading, restart KiCad and look again.
- **`WXTRACE=KICAD_API` yields nothing on macOS.** `wxLogTrace` goes to
  `wxLogGui` in a GUI build, which discards trace records — they reach neither
  stderr, stdout, nor unified logging. Don't waste time here.
- **Plugin actions are not reachable via `kicad_run_action`.** They live in
  `API_PLUGIN_MANAGER::m_actionsCache` and are invoked from toolbar bindings, not
  registered as `TOOL_ACTION`s, so `RunAction` returns `RAS_INVALID` for them
  whether or not the plugin loaded. This is not a useful health check.
- **`RunAction` needs an editor frame.** With only the project manager open it
  fails with "no handler available" — open the board before testing actions.
- The button is appended to the **TOP_MAIN** toolbar, last, after
  `showEeschema`. On a narrow window it hides behind the overflow chevron.
- To prove a `session.json` came from KiCad rather than a manual run, check
  `api_socket`: KiCad populates it from `KICAD_API_SOCKET`, manual runs leave it
  empty.

## Repo note

`.git/_stale/` holds lock files and temp objects stranded by committing through a
mounted folder from a cloud session. Safe to `rm -rf .git/_stale`. Not an issue
when running git locally.
