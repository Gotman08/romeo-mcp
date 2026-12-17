"""Evenements MCP de fin de job (extension `io.modelcontextprotocol/events`, SEP-3415).

Desactive par defaut : `ROMEO_MCP_EVENTS=1` l'active (voir `profiles.py`).
Ce module n'est importe qu'a l'activation : il exige l'API d'extensions du
SDK `mcp` (SEP-2133, presente en 2.3.0). Le client s'abonne a
`job.finished` ou `job.state_changed` pour un job_id via `events/stream`
(revision 2026-07-28). Chaque abonnement sonde seulement son job, avec la
meme lecture que `job_status`, jamais toute la file `squeue`.

Le curseur est le dernier etat Slurm vu (`RUNNING`, `COMPLETED`...). Un client
qui reprend avec ce curseur recoit l'evenement manque si l'etat a change.

Le contenu d'un evenement est structure et borne : job_id, etat, termine,
code de sortie. Aucun texte libre venant du job (nom, raison, sortie) n'y
figure, pour ne pas ouvrir de voie d'injection dans le contexte du modele.

`wait_for_job` et `job_status` restent le repli des clients sans evenements.
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any, Callable

import anyio
from pydantic import BaseModel

from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import RequestParams

IDENTIFIER = "io.modelcontextprotocol/events"
SUBSCRIPTION_ID_META_KEY = "io.modelcontextprotocol/subscriptionId"
MODERN_VERSIONS = frozenset({"2026-07-28"})

JOB_FINISHED = "job.finished"
JOB_STATE_CHANGED = "job.state_changed"

# Codes d'erreur JSON-RPC et SEP-3415.
INVALID_PARAMS = -32602
NOT_FOUND = -32023
RESOURCE_EXHAUSTED = -32025
OBSERVATION_FAILED = -32603

#: Intervalle entre deux lectures Slurm d'un abonnement.
POLL_SECONDS = 30.0
#: Bornes du battement de coeur demande par le client (heartbeatMs).
HEARTBEAT_DEFAULT_SECONDS = 30.0
HEARTBEAT_MIN_SECONDS = 5.0
HEARTBEAT_MAX_SECONDS = 300.0
#: Nombre maximal d'abonnements ouverts en meme temps.
MAX_STREAMS = 32

_JOB_ID = re.compile(r"\d+(?:_\d+)?")
_STATE = re.compile(r"[A-Z_]{1,32}")
_EXIT_CODE = re.compile(r"\d{1,5}:\d{1,5}")


_JOB_ARGUMENTS = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string", "pattern": "^" + _JOB_ID.pattern + "$",
                   "description": "Identifiant Slurm rendu par job_submit (job ou tache de tableau)."},
    },
    "required": ["job_id"],
    "additionalProperties": False,
}

_PAYLOAD = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string"},
        "state": {"type": "string", "description": "Etat Slurm normalise, ex. RUNNING ou COMPLETED."},
        "finished": {"type": "boolean"},
        "exit_code": {"type": ["string", "null"], "description": "Code Slurm N:M, connu apres la fin."},
    },
    "required": ["job_id", "state", "finished", "exit_code"],
    "additionalProperties": False,
}

EVENT_TYPES = [
    {
        "name": JOB_FINISHED,
        "description": ("Un job Slurm a quitte la file : etat final et code de sortie. "
                        "Lire ensuite job_log_tail et job_efficiency. Un job deja termine "
                        "a l'abonnement produit l'evenement tout de suite."),
        "delivery": ["push"],
        "inputSchema": _JOB_ARGUMENTS,
        "payloadSchema": _PAYLOAD,
    },
    {
        "name": JOB_STATE_CHANGED,
        "description": "L'etat Slurm d'un job a change (PENDING, RUNNING, COMPLETED...).",
        "delivery": ["push"],
        "inputSchema": _JOB_ARGUMENTS,
        "payloadSchema": _PAYLOAD,
    },
]
_NAMES = frozenset(event["name"] for event in EVENT_TYPES)


class EventsListParams(RequestParams):
    cursor: str | None = None


class EventsStreamParams(RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    cursor: str | None = None
    max_age_ms: int | None = None
    heartbeat_ms: int | None = None


class _Notification(BaseModel):
    """Notification hors vocabulaire du SDK : la session ne fait que la serialiser."""

    method: str
    params: dict[str, Any]


def _job_id(arguments: dict[str, Any] | None) -> str:
    value = (arguments or {}).get("job_id")
    if not isinstance(value, str) or not _JOB_ID.fullmatch(value.strip()):
        raise MCPError(INVALID_PARAMS, "arguments.job_id doit etre un identifiant Slurm numerique.")
    return value.strip()


def _cursor(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _STATE.fullmatch(value):
        raise MCPError(INVALID_PARAMS, "cursor invalide : reprendre avec un curseur rendu par ce serveur.")
    return value


def _heartbeat_seconds(heartbeat_ms: int | None) -> float:
    if heartbeat_ms is None:
        return HEARTBEAT_DEFAULT_SECONDS
    return max(HEARTBEAT_MIN_SECONDS, min(HEARTBEAT_MAX_SECONDS, heartbeat_ms / 1000.0))


def payload(job_id: str, observed: dict[str, Any]) -> dict[str, Any] | None:
    """Reduit une observation job_status aux champs publiables, ou rend None."""
    raw = str(observed.get("state") or "").split()
    state = raw[0].rstrip("+") if raw else ""
    if not _STATE.fullmatch(state):
        return None
    exit_code = observed.get("exit_code")
    return {
        "job_id": job_id,
        "state": state,
        "finished": observed.get("finished") is True,
        "exit_code": exit_code if isinstance(exit_code, str) and _EXIT_CODE.fullmatch(exit_code) else None,
    }


class JobEvents(Extension):
    """Sert events/list et events/stream pour les jobs Slurm."""

    identifier = IDENTIFIER

    def __init__(self, observe: Callable[[str], dict[str, Any]] | None = None,
                 limiter: anyio.CapacityLimiter | None = None):
        self._observe = observe
        self._limiter = limiter
        self._open_streams = 0

    def settings(self) -> dict[str, Any]:
        return {}

    def methods(self):
        return (
            MethodBinding("events/list", EventsListParams, self.list_events, MODERN_VERSIONS),
            MethodBinding("events/stream", EventsStreamParams, self.stream, MODERN_VERSIONS),
        )

    async def list_events(self, ctx, params: EventsListParams) -> dict[str, Any]:
        return {"events": [dict(event) for event in EVENT_TYPES]}

    async def _read(self, job_id: str) -> dict[str, Any]:
        observe = self._observe
        if observe is None:
            # Import tardif : outils_calcul importe noyau, qui construit le serveur.
            from .outils_calcul import job_status as observe
        return await anyio.to_thread.run_sync(observe, job_id, limiter=self._limiter,
                                              abandon_on_cancel=True)

    async def stream(self, ctx, params: EventsStreamParams) -> dict[str, Any]:
        if params.name not in _NAMES:
            raise MCPError(NOT_FOUND, "Evenement inconnu : voir events/list.")
        if ctx.request_id is None:
            raise MCPError(INVALID_PARAMS, "events/stream exige un identifiant de requete.")
        job_id = _job_id(params.arguments)
        cursor = _cursor(params.cursor)
        heartbeat = _heartbeat_seconds(params.heartbeat_ms)
        if self._open_streams >= MAX_STREAMS:
            raise MCPError(RESOURCE_EXHAUSTED, "Trop d'abonnements ouverts ; en fermer un avant d'en ouvrir un autre.")
        self._open_streams += 1
        try:
            await self._serve(ctx, params.name, job_id, cursor, heartbeat)
        finally:
            self._open_streams -= 1
        return {"_meta": {SUBSCRIPTION_ID_META_KEY: ctx.request_id}}

    async def _serve(self, ctx, name: str, job_id: str, cursor: str | None, heartbeat: float) -> None:
        meta = {SUBSCRIPTION_ID_META_KEY: ctx.request_id}

        async def notify(method: str, params: dict[str, Any]) -> None:
            await ctx.session.send_notification(
                _Notification(method=method, params={**params, "_meta": meta}),
                related_request_id=ctx.request_id)

        async def emit(current: dict[str, Any]) -> None:
            await notify("notifications/events/event", {
                "eventId": "evt_" + uuid.uuid4().hex,
                "name": name,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "data": current,
                "cursor": current["state"],
            })

        def wanted(previous: str | None, current: dict[str, Any]) -> bool:
            if current["state"] == previous:
                return False
            return name == JOB_STATE_CHANGED or current["finished"]

        async def unavailable() -> None:
            await notify("notifications/events/error", {"error": {
                "code": OBSERVATION_FAILED,
                "message": "Observation Slurm indisponible ; nouvel essai au prochain sondage."}})

        first = await self._read(job_id)
        current = payload(job_id, first) if first.get("ok") else None
        if current is None and first.get("current_state_observed") is not False:
            # Job inconnu de Slurm ou observation inexploitable : rien a suivre.
            raise MCPError(NOT_FOUND, "Job {} inconnu de Slurm.".format(job_id))

        # cursor null : on part de maintenant. Exception pour job.finished deja
        # atteint, sinon un client abonne trop tard attendrait pour rien.
        seen = cursor
        if current is not None and cursor is None and not (name == JOB_FINISHED and current["finished"]):
            seen = current["state"]
        await notify("notifications/events/active", {
            "cursor": current["state"] if current is not None else cursor,
            "truncated": False, "heartbeatMs": int(heartbeat * 1000)})
        if current is None:
            await unavailable()
        else:
            if wanted(seen, current):
                await emit(current)
            seen = current["state"]

        finished = current is not None and current["finished"]
        now = time.monotonic()
        next_poll, next_beat = now + POLL_SECONDS, now + heartbeat
        while True:
            wake = next_beat if finished else min(next_beat, next_poll)
            await anyio.sleep(max(0.0, wake - time.monotonic()))
            now = time.monotonic()
            if not finished and now >= next_poll:
                next_poll = now + POLL_SECONDS
                observed = await self._read(job_id)
                current = payload(job_id, observed) if observed.get("ok") else None
                if current is None:
                    await unavailable()
                else:
                    if wanted(seen, current):
                        await emit(current)
                    seen = current["state"]
                    # Un etat final ne change plus : on cesse de sonder Slurm.
                    finished = current["finished"]
                now = time.monotonic()
            if now >= next_beat:
                next_beat = now + heartbeat
                await notify("notifications/events/heartbeat", {"cursor": seen})
