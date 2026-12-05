"""Decouverte des outils et conservation des preuves d'un calcul."""

from typing import Any, Literal

from mcp.server.mcpserver import Context
from .profiles import EXPERT_AT_LAUNCH, notify_tools_changed
from .noyau import MUTATING, READ_ONLY, outil, server
from .reproducibility import collect_report, export_snapshot, report_get
from .resource_locks import ResourceBusy


@outil(annotations=READ_ONLY, description=(
    "Consulte le profil et le catalogue d'outils de cette connexion, sans les modifier."))
async def tool_profile_get() -> dict[str, Any]:
    tools = await server.list_tools()
    return {"ok": True, "profile": server.tool_profile, "tools": [t.name for t in tools],
            "count": len(tools), "scope": "current_stdio_process", "persistent": False}


@outil(annotations=MUTATING, description=(
    "Change le profil d'outils de ce process MCP : essential ou full. full affiche les outils metier. "
    "expert (executeurs de shell arbitraire) n'est accessible que si le serveur a ete lance en expert. Aucun job ni fichier distant n'est modifie."))
async def tool_profile_set(profile: Literal["essential", "full", "expert"],
                           ctx: Context | None = None) -> dict[str, Any]:
    if profile not in {"essential", "full", "expert"}:
        raise ValueError("Profil inconnu : essential, full ou expert.")
    # Un process stdio peut servir plusieurs fils ou sous-agents (connexions
    # partagees) : elever l'un vers expert l'ouvrirait aux autres.
    if profile == "expert" and server.launch_profile != "expert":
        raise ValueError(EXPERT_AT_LAUNCH)
    if not server._profile_change.acquire(blocking=False):
        raise ResourceBusy('Conflit de concurrence : un changement de profil est deja en cours.')
    try:
        changed = profile != server.tool_profile
        server.tool_profile = profile
        # Le choix est applique meme si aucune voie de notification n'aboutit ;
        # les echecs sont journalises par notify_tools_changed.
        channels = await notify_tools_changed(ctx) if changed else []
        return {**await tool_profile_get(), "changed": changed, "client_notified": bool(channels),
                "notification_channels": channels,
                "next_step": "Relire tools/list. Pour conserver ce choix au prochain lancement : configure --profile essential, full ou expert."}
    finally:
        server._profile_change.release()


@outil(annotations=MUTATING, description=(
    "Collecte un releve date du job : observations SSH, comptabilite Slurm et empreintes des fichiers choisis. "
    "Enregistre un releve local immuable et rend report_id. Ne cree aucun fichier d'export et ne modifie pas ROMEO."))
def job_report_collect(job_id: str, code_dir: str = "", data_files: list[str] | None = None) -> dict[str, Any]:
    return collect_report(job_id, code_dir=code_dir, data_files=data_files)


@outil(annotations=MUTATING, description="Cree un releve immuable a partir du registre local uniquement. Aucun acces SSH ; les observations distantes manquantes sont indiquees.")
def job_report_from_record(job_id: str) -> dict[str, Any]:
    return collect_report(job_id, live=False)


@outil(annotations=READ_ONLY, description="Relit exactement un releve conserve, son horodatage et son empreinte. Aucun acces SSH ni nouvelle collecte.")
def job_report_get(report_id: str) -> dict[str, Any]:
    return report_get(report_id)


@outil(annotations=MUTATING, description="Exporte exactement le releve report_id en JSON, Markdown et script filtre. Cree des fichiers locaux prives hors de Git, sans SSH ni collecte supplementaire.")
def job_report_export(report_id: str, output_dir: str = "") -> dict[str, Any]:
    return export_snapshot(report_id, output_dir=output_dir)
