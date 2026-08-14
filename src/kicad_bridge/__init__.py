"""KiCad Agent Bridge - drive KiCad from an MCP client.

Three layers, used in this order of preference:

* ``ipc``      - live control of a running KiCad via its protobuf IPC API
* ``kcli``     - headless ``kicad-cli`` for checks, exports and jobsets
* ``sexpr`` / ``schdoc`` / ``libs`` - direct file access for schematics and
  libraries, which the IPC API does not yet cover

``actions`` adds a general escape hatch: any named KiCad TOOL_ACTION can be fired
by name, which reaches the parts of the application with no dedicated API.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
