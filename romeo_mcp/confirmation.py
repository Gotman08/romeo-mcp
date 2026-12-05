"""Confirmation humaine par elicitation MCP avant de reserver ou d'interrompre du calcul.

`confirm=true` peut etre passe par le modele seul. Quand le client annonce la
capacite `elicitation`, le serveur demande en plus l'accord de l'utilisateur.
Sans cette capacite, sans contexte MCP, ou si la requete ne peut pas etre
envoyee (pas de canal retour), le parcours `confirm=true` reste le repli.
Un refus ou une annulation explicite bloque l'action. En mode non interactif
(`claude -p`, Agent SDK sans hook), ROMEO_ELICITATION=0 desactive la demande.
"""

from __future__ import annotations

import logging

import anyio
from mcp.server.mcpserver import Context  # noqa: F401 - reexporte pour les annotations des outils
from pydantic import BaseModel, Field

from .config import setting
from .execution_backend import _error

_LOG = logging.getLogger(__name__)


class Confirmation(BaseModel):
    confirm: bool = Field(default=False, description="Cocher pour autoriser l'action decrite.")


def elicitation_enabled() -> bool:
    return setting("ROMEO_ELICITATION", "1").strip().lower() not in {"0", "false", "off", "no", "non"}


def client_supports_elicitation(ctx) -> bool:
    try:
        capabilities = ctx.client_capabilities
    except Exception:  # noqa: BLE001 - contexte hors requete
        return False
    return capabilities is not None and getattr(capabilities, "elicitation", None) is not None


def confirm_with_user(ctx, message: str, **fields) -> dict | None:
    """Rend None si l'action peut continuer, sinon la reponse de refus de l'outil.

    Appele depuis le fil de travail d'un outil synchrone (voir
    ProfiledServer.add_tool) : la requete d'elicitation est renvoyee vers la
    boucle d'evenements.
    """
    if ctx is None or not elicitation_enabled() or not client_supports_elicitation(ctx):
        return None
    try:
        answer = anyio.from_thread.run(ctx.elicit, message, Confirmation)
    except Exception as exc:  # noqa: BLE001 - repli documente sur confirm=true
        _LOG.warning("elicitation impossible, repli sur confirm=true : %s", type(exc).__name__)
        return None
    if answer.action == "accept" and answer.data.confirm is True:
        return None
    return _error("Action non confirmee par l'utilisateur (elicitation : {}). Rien n'a ete fait."
                  .format("non cochee" if answer.action == "accept" else answer.action),
                  elicitation=answer.action, user_confirmed=False,
                  next_step="Ne relance pas sans nouvel accord explicite de l'utilisateur.", **fields)


def submission_message(kind: str, plan_id: str, saved: dict | None) -> str | None:
    """Resume lisible du plan a soumettre, ou None si le plan n'est pas soumettable."""
    if not saved or saved.get("state") != "ready" or saved["payload"].get("kind") != kind:
        return None
    payload = saved["payload"]
    preview = payload.get("preview") or {}
    target = payload.get("target") or {}
    parts = []
    resolved = preview.get("resolved") or {}
    for key, label in (("partition", "partition"), ("arch", "architecture"), ("time", "duree"),
                       ("total_cpus", "coeurs"), ("total_gpus", "GPU"), ("taches", "taches")):
        if resolved.get(key) not in (None, ""):
            parts.append("{} {}".format(label, resolved[key]))
    stages = preview.get("stages") or []
    if stages:
        parts.append("{} etape(s) : {}".format(len(stages), ", ".join(
            "{} ({} {})".format(s.get("stage"), s.get("partition"), s.get("time")) for s in stages[:6])))
    return "Soumettre sur ROMEO le plan {} ({}) pour le compte {} : {}. Les ressources seront reservees.".format(
        plan_id, kind, target.get("account", "?"), "; ".join(parts) or "voir plan_get")[:1000]


CANCEL_MESSAGE = ("Annuler le job SLURM {} (scancel) ? Un job en cours est interrompu et le calcul "
                  "non sauvegarde est perdu. Aucun fichier n'est supprime.")
