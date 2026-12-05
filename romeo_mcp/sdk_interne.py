"""Seul point d'appui sur des API internes (non publiques) du SDK `mcp` 2.x.

INSTABLE : ces attributs et types ne font pas partie de l'API stable du SDK
et peuvent changer dans une version mineure. Tout nouvel usage interne passe
par ce module, et `missing_internal_api` doit rester couvert par un test : une
montee de version qui casse l'un de ces points echoue alors explicitement,
au lieu de casser le serveur a l'execution.

Points utilises :
- `FuncMetadata` (mcp.server.mcpserver.utilities.func_metadata) : validation bornee des arguments ;
- `MCPServer._tool_manager.get_tool(name)` et les attributs d'outil `fn`, `fn_metadata`, `is_async` ;
- `MCPServer._lowlevel_server.run` / `create_initialization_options` : annonce de `listChanged`.
"""

from __future__ import annotations

from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata

__all__ = ["FuncMetadata", "registered_tool", "lowlevel_server", "missing_internal_api"]

_TOOL_ATTRIBUTES = ("fn", "fn_metadata", "is_async", "annotations")
_METADATA_FIELDS = ("arg_model", "output_schema", "output_model", "wrap_output")


def registered_tool(server, name: str):
    """Outil enregistre (objet interne du SDK), ou None."""
    return server._tool_manager.get_tool(name)


def lowlevel_server(server):
    """Serveur bas niveau du SDK, pour lancer le transport avec nos options."""
    return server._lowlevel_server


def missing_internal_api(server, tool_name: str | None = None) -> list[str]:
    """Liste les points internes absents ; vide si le SDK installe convient."""
    missing = []
    manager = getattr(server, "_tool_manager", None)
    if manager is None or not callable(getattr(manager, "get_tool", None)):
        missing.append("MCPServer._tool_manager.get_tool")
    elif tool_name is not None:
        tool = manager.get_tool(tool_name)
        if tool is None:
            missing.append("outil enregistre : " + tool_name)
        else:
            for attribute in _TOOL_ATTRIBUTES:
                if not hasattr(tool, attribute):
                    missing.append("Tool." + attribute)
            metadata = getattr(tool, "fn_metadata", None)
            for field in _METADATA_FIELDS:
                if metadata is not None and not hasattr(metadata, field):
                    missing.append("FuncMetadata." + field)
    low = getattr(server, "_lowlevel_server", None)
    for attribute in ("run", "create_initialization_options"):
        if not callable(getattr(low, attribute, None)):
            missing.append("MCPServer._lowlevel_server." + attribute)
    if not callable(getattr(FuncMetadata, "validate_arguments", None)):
        missing.append("FuncMetadata.validate_arguments")
    return missing
