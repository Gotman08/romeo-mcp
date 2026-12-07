"""Soumettre et suivre un calcul.

Jobs isoles, balayages parametriques, chaines de segments reprenables,
enchainements d'etapes dependantes, et choix du creneau de soumission.
"""

from __future__ import annotations
from . import noyau, workload_preparation
from .parametres import Arch, CpuBind, Distributed, GpuBind, MemGb, Modules, MpiEnvironment, OmpPlaces, OmpProcBind, Partition, SpackPackages, TimeLimit
import hashlib
import json
import math
import posixpath
import shlex
import time
import uuid
from dataclasses import asdict
from typing import Any, Literal
from .cluster import (
    ARCHS,
    ClusterError,
    DEFAULT_ACCOUNT,
    require_account,
    PARTITIONS,
    PARTITION_ORDER,
    format_slurm_time,
)
from .guard import GuardError, check_path
from .registry import registry
from .job_observation import (
    LIVE_REUSE_SECONDS,
    MAX_REUSE_SECONDS,
    parse_status,
    reusable,
    stable_final,
    status_command,
)
from .observability import ReadCache
from .remote_logs import READ_LOGS
from .remote_paths import roots_for
from .sortie import decouper, marqueur, nouveau_jeton
from .pipeline import heriter, ordonner, valider_etapes
from .slurm import JobSpec, TERMINAL_STATES, parse_pipe_table, plan_job, summarize_efficiency
from .ssh import SSHError, SSHTimeout, session
from .outils_contexte import romeo_status
from .noyau import (
    MAX_WAIT_SECONDS,
    DESTRUCTIVE, MUTATING,
    READ_ONLY,
    _NOM_ENCHAINEMENT,
    _contexte_chemins,
    _error,
    _sh,
    outil,
)


# =============================================================================
# Jobs
# =============================================================================
from .plans import prepare_submission as _prepare_submission, submit_prepared as _submit_prepared, get_plan


@outil(annotations=READ_ONLY, description="Relit un plan local : scripts exacts, ressources, cible, empreinte, expiration et resultat de la tentative. Aucun acces SSH.")
def plan_get(plan_id: str) -> dict[str, Any]:
    return get_plan(plan_id)


@outil(annotations=MUTATING, description=(
    "Soumet exactement le job conserve par job_prepare. Exige plan_id et confirm=true. "
    "Ecrit le script sur ROMEO, appelle sbatch et enregistre le job. Un plan deja soumis ne relance aucun job."))
def job_submit(plan_id: str, confirm: bool = False) -> dict[str, Any]:
    return _submit_prepared("job", plan_id, confirm)


@outil(annotations=MUTATING, description=(
    "Soumet exactement le tableau conserve par job_array_prepare, avec son fichier de parametres. "
    "Exige plan_id et confirm=true ; ecrit sur ROMEO et reserve les ressources via sbatch."))
def job_array_submit(plan_id: str, confirm: bool = False) -> dict[str, Any]:
    return _submit_prepared("array", plan_id, confirm)


@outil(annotations=MUTATING, description=(
    "Soumet les scripts exacts conserves par job_pipeline_prepare, dans l'ordre et avec les dependances preparees. "
    "Exige plan_id et confirm=true. En cas d'echec, les etapes deja soumises restent actives et sont indiquees."))
def job_pipeline_submit(plan_id: str, confirm: bool = False) -> dict[str, Any]:
    return _submit_prepared("pipeline", plan_id, confirm)


@outil(annotations=MUTATING, description=(
    "Prepare un job SLURM valide : ressources, architecture, script exact et avertissements. "
    "distributed='mpi' utilise srun ; les options PyTorch, conteneur, caches et staging sont facultatives. "
    "data_files choisit jusqu'a 20 entrees a empreinter (64 Mio au total). "
    "Enregistre un plan local valable 24 h ; aucune ecriture ni soumission sur ROMEO. "
    "Relis le plan puis appelle job_submit(plan_id=..., confirm=true). "
    "Un apercu aux chemins illustratifs ne peut pas etre soumis."
))
def job_prepare(
    name: str,
    command: str,
    time_limit: TimeLimit = "1h",
    nodes: int = 1,
    ntasks_per_node: int = 1,
    cpus_per_task: int = 1,
    gpus_per_node: int = 0,
    mem_gb: MemGb = None,
    arch: Arch = None,
    partition: Partition = None,
    modules: Modules = None,
    spack_packages: SpackPackages = None,
    workdir: str | None = None,
    array: str | None = None,
    distributed: Distributed = None,
    container: str | None = None,
    redirect_caches: bool = False,
    nccl_debug: bool = False,
    stage_archive: str | None = None,
    job_tmpdir: bool = False,
    keep_patterns: list[str] | None = None,
    cpu_bind: CpuBind = None,
    secret_env_file: str | None = None,
    data_files: list[str] | None = None,
    reservation: str | None = None,
    gpus_per_task: int = 0,
    gpu_bind: GpuBind = None,
    omp_places: OmpPlaces = "cores",
    omp_proc_bind: OmpProcBind = "close",
    mpi_environment: MpiEnvironment = None,
) -> dict[str, Any]:
    """Prepare le script exact et conserve un plan local, sans soumettre."""
    require_account()
    s = session()
    spec = JobSpec(
        name=name,
        command=command,
        time=time_limit,
        nodes=nodes,
        ntasks_per_node=ntasks_per_node,
        cpus_per_task=cpus_per_task,
        gpus_per_node=gpus_per_node,
        mem_gb=mem_gb,
        arch=arch,
        partition=partition,
        modules=modules or [],
        spack_packages=spack_packages or [],
        workdir=workdir,
        array=array,
        distributed=distributed,
        container=container,
        redirect_caches=redirect_caches,
        nccl_debug=nccl_debug,
        reservation=reservation, gpus_per_task=gpus_per_task, gpu_bind=gpu_bind,
        omp_places=omp_places, omp_proc_bind=omp_proc_bind, mpi_environment=mpi_environment,
        stage_archive=stage_archive,
        job_tmpdir=job_tmpdir,
        keep_patterns=keep_patterns or [],
        cpu_bind=cpu_bind,
        secret_env_file=secret_env_file,
        data_files=data_files or [],
    )

    try:
        foyer, racine, alias, hors_ligne = _contexte_chemins(s, False)
        if workdir:
            spec.workdir = check_path(workdir, foyer, racine, alias)
        plan = plan_job(spec, racine)
    except (ClusterError, GuardError) as exc:
        return _error(str(exc))
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc))
    avertissements = list(plan.warnings)
    if hors_ligne:
        avertissements.insert(0, hors_ligne)

    resolved = {
        "partition": plan.partition,
        "arch": plan.arch,
        "constraint": ARCHS[plan.arch]["feature"],
        "target_nodes": ARCHS[plan.arch]["nodes"],
        "time": format_slurm_time(plan.seconds),
        "total_cpus": plan.total_cpus,
        "total_gpus": plan.total_gpus,
        "workdir": plan.workdir,
        "account": plan.spec.account,
        "distributed": plan.spec.distributed,
        "container": plan.spec.container,
        "redirect_caches": plan.spec.redirect_caches,
        "ntasks_per_node": plan.spec.ntasks_per_node,
        "mem_gb": plan.spec.mem_gb,
        "reservation": plan.spec.reservation, "gpus_per_task": plan.spec.gpus_per_task,
        "gpu_bind": plan.spec.gpu_bind, "cpu_bind": plan.spec.cpu_bind,
        "omp_places": plan.spec.omp_places, "omp_proc_bind": plan.spec.omp_proc_bind,
        "mpi_environment": plan.spec.mpi_environment,
    }

    return _prepare_submission("job", s, foyer, racine, hors_ligne,
        [{"plan": asdict(plan)}], {
            "resolved": resolved, "warnings": avertissements, "script": plan.script,
        })


@outil(
    annotations=READ_ONLY,
    description=(
        "Etat d'un job : file d'attente puis historique si le job est termine. "
        "Inclut le demarrage estime pour un job en attente. Pour menager le "
        "controleur Slurm, une observation de moins de max_age_seconds (20 s par "
        "defaut) est reutilisee et un etat definitif (COMPLETED, FAILED, CANCELLED, "
        "TIMEOUT, OUT_OF_MEMORY, DEADLINE) n'est plus relu ; max_age_seconds=0 force "
        "la lecture. Un job en attente se consulte toutes les quelques minutes."
    ),
)
def job_status(job_id: str, max_age_seconds: int = LIVE_REUSE_SECONDS) -> dict[str, Any]:
    """Read live state, persist its evidence, retain it on subsequent SSH failure."""
    s = session()
    jid = str(job_id).strip()
    if not 0 <= max_age_seconds <= MAX_REUSE_SECONDS:
        return _error("max_age_seconds doit etre compris entre 0 et {} ; 0 force une "
                      "lecture Slurm.".format(MAX_REUSE_SECONDS), job_id=jid)
    command = status_command(jid)
    target = {"host": s.host, "user": s.user, "account": DEFAULT_ACCOUNT}
    store = registry()
    previous = store.observation(jid, target)
    if (previous is not None and reusable(previous, max_age_seconds)
            and not store.observation_invalidated(jid, previous["observed_at"])):
        reused = dict(previous["result"])
        reused["observation"] = {
            "observed_at": previous["observed_at"], "target": target, "source": "slurm",
            "cached": True, "age_seconds": round(previous["age_seconds"], 1),
            "current_state_observed": False,
        }
        return reused
    try:
        result = _sh(s, command, timeout=40, max_chars=10_000, read_only=True)
        if not result.ok or result.truncated:
            raise SSHError("Observation Slurm incomplete ou en echec")
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc), job_id=jid, current_state_observed=False,
                      last_observation=registry().observation(jid, target),
                      next_step="Relance job_status pour une lecture ; ne soumets pas un autre job.")
    observed = parse_status(result.stdout, jid)
    if observed["ok"]:
        registry().set_state(jid, observed["state"])
        observed["observation"] = registry().save_observation(jid, target, observed)
    if jid.isdigit():
        # Accounting may contain only array tasks and no parent record. Keep
        # their actual states even when the parent's overall state is unknown.
        import re
        section = ""
        for line in result.stdout.splitlines():
            if line.startswith("###"):
                section = line[3:].strip()
                continue
            identifier = line.split("|", 1)[0].strip()
            if section in {"LIVE", "PAST"} and re.fullmatch(re.escape(jid) + r"_\d+", identifier):
                child = parse_status("###" + section + "\n" + line, identifier)
                if child.get("ok") is True:
                    registry().record_array_task(jid, identifier)
                    registry().set_state(identifier, child["state"])
                    registry().save_observation(identifier, target, child)
    return observed

@outil(
    annotations=READ_ONLY,
    description=(
        "Lit les dernieres lignes des journaux d'un job. lines (1-500), max_files "
        "(1-40 par flux) et max_chars (1-40000) bornent la sortie. Le mode "
        "stream='auto' privilegie les extraits stderr non blancs apres filtre. "
        "has_stderr_content indique la presence d'octets dans les fichiers "
        "stderr, independamment du filtre et du flux affiche."
    ),
)
def job_log_tail(
    job_id: str,
    stream: Literal["auto", "out", "err", "both"] = "auto",
    lines: int = 60,
    max_chars: int = 8000,
    max_files: int = 10,
) -> dict[str, Any]:
    """Lit la fin des fichiers de sortie d'un job."""
    return _read_job_logs(job_id, stream, lines, None, max_chars, max_files)


@outil(annotations=READ_ONLY, description=(
    "Recherche un motif grep -E obligatoire dans les journaux d'un job. "
    "Lit au plus les derniers max_bytes_per_file octets (1-16777216) de chaque fichier ; "
    "max_matches (1-500) limite les correspondances par fichier, max_files (1-40) les fichiers par flux, "
    "et max_chars (1-40000) la sortie. Les bornes appliquees sont rendues dans la reponse."))
def job_log_search(
    job_id: str,
    pattern: str,
    stream: Literal["auto", "out", "err", "both"] = "auto",
    max_matches: int = 60,
    max_chars: int = 8000,
    max_files: int = 10,
    max_bytes_per_file: int = 1048576,
) -> dict[str, Any]:
    if not pattern or len(pattern) > 4096 or "\x00" in pattern:
        return _error("pattern doit contenir 1 a 4096 caracteres, sans octet nul.")
    return _read_job_logs(job_id, stream, max_matches, pattern, max_chars,
                          max_files, max_bytes_per_file)


def _read_job_logs(job_id, stream, lines, pattern, max_chars, max_files, max_bytes_per_file=1048576):
    if stream not in {"auto", "out", "err", "both"}:
        return _error("stream doit valoir auto, out, err ou both.")
    s = session()
    jid = str(job_id).strip()
    lines = max(1, min(int(lines), 500))
    max_chars = max(1, min(int(max_chars), 40000))
    max_files = max(1, min(int(max_files), 40))
    max_bytes_per_file = max(1, min(int(max_bytes_per_file), 16777216))

    record = registry().get(jid)
    if record:
        out_glob, err_glob = record["stdout_glob"], record["stderr_glob"]
    else:
        # Job soumis hors de ce serveur : on demande les chemins a SLURM.
        try:
            info = _sh(
                s,
                "scontrol show job {} 2>/dev/null | tr ' ' '\\n' | "
                "grep -E '^(StdOut|StdErr)=' ".format(shlex.quote(jid)),
                timeout=30,
            )
        except (SSHError, SSHTimeout) as exc:
            return _error(str(exc))
        paths = dict(
            item.split("=", 1) for item in info.stdout.split() if "=" in item
        )
        out_glob = paths.get("StdOut")
        err_glob = paths.get("StdErr")
        if not out_glob:
            return _error(
                "chemins de log introuvables pour le job {}. Il n'a pas ete "
                "soumis par ce serveur et SLURM ne le connait plus.".format(jid)
            )

    try:
        targets = {label: check_path(path, s.home, s.scratch, s.path_aliases)
                   for label, path in (("err", err_glob), ("out", out_glob)) if path}
        request = dict(targets=targets, roots=roots_for(s), stream=stream, lines=lines,
                       pattern=pattern, max_chars=max_chars, max_files=max_files,
                       max_bytes_per_file=max_bytes_per_file)
        result = _sh(
            s, "python3 -c {} {}".format(shlex.quote(READ_LOGS), shlex.quote(json.dumps(request))),
            timeout=60, max_chars=24 * max_chars + 8192, read_only=True,
        )
    except (GuardError, SSHError, SSHTimeout) as exc:
        return _error(str(exc))
    if not result.ok or result.truncated:
        return _error("Lecture ou motif de recherche invalide : " + result.stdout.strip()[:500])
    try:
        observed = json.loads(result.stdout)
        logs, clipped = observed["logs"], observed["clipped"]
        if not all(isinstance(logs[label], str) and len(logs[label]) <= max_chars
                   and type(clipped[label]) is bool for label in ("err", "out")):
            raise ValueError("Journaux distants invalides")
        if any(type(observed[key]) is not bool for key in ("files_limited", "has_stderr_content")):
            raise ValueError("Indicateurs distants invalides")
    except (ValueError, KeyError, TypeError) as exc:
        return _error("Observation des journaux invalide : " + str(exc)[:500])
    err_text, out_text = logs["err"], logs["out"]

    if stream == "auto":
        chosen = "err" if err_text else "out"
        body = err_text or out_text
    elif stream == "both":
        chosen = "both"
        body = "=== stderr ===\n{}\n\n=== stdout ===\n{}".format(err_text, out_text)
    else:
        chosen = stream
        body = err_text if stream == "err" else out_text

    truncated = len(body) > max_chars or (any(clipped.values()) if chosen == "both" else clipped[chosen])
    if len(body) > max_chars:
        body = body[-max_chars:]

    response = {
        "ok": True,
        "job_id": jid,
        "stream": chosen,
        "lines_requested": lines,
        "pattern": pattern,
        "limits": {"max_chars": max_chars, "max_files_per_stream": max_files,
                   **({"max_matches_per_file": lines, "max_bytes_per_file": max_bytes_per_file,
                       "search_window": "end_of_file"} if pattern is not None else {"lines_per_file": lines})},
        "truncated": truncated,
        "files_limited": observed["files_limited"],
        "has_stderr_content": observed["has_stderr_content"],
        "content": (body or "(aucune sortie pour l'instant)")[:max_chars],
    }
    if pattern is None:
        from .privacy import redact_text
        import hashlib
        content = redact_text(response["content"])[-8000:]
        saved = {"ok": True, "job_id": jid, "stream": chosen, "content": content,
                 "truncated": truncated or len(response["content"]) > 8000,
                 "log_sha256": hashlib.sha256(content.encode()).hexdigest()}
        registry().save_observation("logs:" + jid,
            {"host": s.host, "user": s.user, "account": DEFAULT_ACCOUNT}, saved)
    return response

@outil(
    annotations=READ_ONLY,
    description=(
        "Efficacite reelle d'un job termine : CPU, memoire, GPU alloues, plus "
        "des recommandations de redimensionnement. Remplace `seff`, absent de "
        "ROMEO. A lire systematiquement apres un job pour calibrer le suivant. "
        "Le releve d'un job dans un etat definitif est reutilise sans relire sacct ; "
        "refresh=true force la lecture."
    ),
)
def job_efficiency(job_id: str, refresh: bool = False) -> dict[str, Any]:
    """Recalcule les metriques de seff depuis sacct."""
    s = session()
    jid = str(job_id).strip()
    target = {"host": s.host, "user": s.user, "account": DEFAULT_ACCOUNT}
    store = registry()
    previous = None if refresh else store.observation("efficiency:" + jid, target)
    # Un releve definitif ne change plus. La memoire des etapes doit y figurer :
    # juste apres la fin d'un job, la comptabilite des etapes peut encore manquer.
    if (previous is not None and stable_final({**previous["result"], "finished": True})
            and previous["result"].get("ok") is True and previous["result"].get("max_rss_mb") is not None
            and not store.observation_invalidated(jid, previous["observed_at"])):
        reused = dict(previous["result"])
        reused["observation"] = {"observed_at": previous["observed_at"], "source": "sacct", "cached": True,
                                 "age_seconds": round(previous["age_seconds"], 1),
                                 "current_state_observed": False}
        return reused
    command = (
        "sacct -j {} -P -o "
        "JobID,JobName,Partition,State,ExitCode,Elapsed,TotalCPU,AllocCPUS,"
        "ReqMem,MaxRSS,AllocTRES 2>/dev/null".format(shlex.quote(jid))
    )
    try:
        result = _sh(s, command, timeout=45, max_chars=20_000)
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc))

    rows = parse_pipe_table(result.stdout)
    if not result.ok or result.truncated:
        return _error("Observation d'efficacite incomplete ou en echec", job_id=jid)
    summary = summarize_efficiency(rows, jid)
    if not summary.get("found"):
        return _error(
            "aucune donnee de comptabilite pour le job {}. Il est peut-etre "
            "encore en file, ou trop ancien.".format(jid),
            job_id=jid,
        )
    summary["ok"] = True
    store.save_observation("efficiency:" + jid, target, summary)
    return summary


@outil(annotations=MUTATING, description="Associe localement un artefact existant (transfer, report, result ou job) au dossier d'un job. Aucun SSH, aucun lancement ou validation de resultat.")
def job_link_artifact(job_id: str, kind: Literal["transfer", "report", "result", "job"], artifact_id: str) -> dict[str, Any]:
    store = registry()
    if kind == "transfer":
        from .transfers import load
        load(artifact_id)
    elif kind == "report":
        from .issue_store import ReportStore
        ReportStore().get(artifact_id)
    elif kind == "result":
        if store.get_report(artifact_id) is None:
            raise ValueError("Resultat local introuvable")
    elif kind == "job":
        if store.get(artifact_id) is None:
            raise ValueError("Job associe introuvable")
    else:
        raise ValueError("Type d'artefact inconnu")
    store.link_artifact(str(job_id), kind, str(artifact_id))
    return {"ok": True, "job_id": str(job_id), "kind": kind, "artifact_id": str(artifact_id), "result_validated": False}

@outil(
    annotations=DESTRUCTIVE,
    description="Annule (scancel) un job SLURM en file ou en cours. Irreversible : un job en cours est interrompu et le calcul non sauvegarde est perdu. Ne supprime aucun fichier. Rend cancel_requested=true ; l'arret se confirme avec job_status.",
)
def cancel_job(job_id: str) -> dict[str, Any]:
    """Annule un job. Irreversible pour le calcul en cours ; aucun fichier n'est efface."""
    s = session()
    jid = str(job_id).strip()
    if not jid.replace("_", "").replace("[", "").replace("]", "").isdigit():
        return _error("identifiant de job invalide : {!r}".format(job_id))
    try:
        result = _sh(s, "scancel {}".format(shlex.quote(jid)), timeout=30)
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc))
    if not result.ok:
        return _error("scancel a echoue : {}".format(result.stdout.strip()))
    registry().set_state(jid, "CANCEL_REQUESTED")
    # Le prochain job_status doit observer l'arret, pas reprendre l'etat d'avant.
    registry().invalidate_observation(jid)
    return {"ok": True, "job_id": jid, "cancel_requested": True,
            "cancellation_observed": False, "next_step": "Consulte job_status pour confirmer l'arret."}

@outil(
    annotations=READ_ONLY,
    description=(
        "Tes jobs : ceux en file cote SLURM, et ceux soumis via ce serveur "
        "(avec leur repertoire de travail et le chemin de leurs logs, meme "
        "apres une perte de contexte)."
    ),
)
def list_jobs(limit: int = 15) -> dict[str, Any]:
    """Vue combinee de la file vivante et du registre local."""
    s = session()
    limit = max(1, min(int(limit), 50))
    try:
        result = _sh(
            s,
            "squeue -h -u $USER -o '%i|%j|%P|%T|%M|%L|%R'",
            timeout=35,
            max_chars=20_000,
        )
        live_rows = result.stdout.splitlines()
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc))

    live = []
    for line in live_rows:
        parts = line.split("|")
        if len(parts) >= 7:
            live.append(
                {
                    "job_id": parts[0].strip(),
                    "name": parts[1].strip(),
                    "partition": parts[2].strip(),
                    "state": parts[3].strip(),
                    "elapsed": parts[4].strip(),
                    "remaining": parts[5].strip(),
                    "reason_or_nodes": parts[6].strip(),
                }
            )

    known = []
    for record in registry().recent(limit):
        known.append(
            {
                "job_id": record["job_id"],
                "name": record["name"],
                "submitted_at": time.strftime(
                    "%Y-%m-%d %H:%M", time.localtime(record["submitted_at"])
                ),
                "partition": record["partition"],
                "arch": record["arch"],
                "workdir": record["workdir"],
                "last_known_state": record["last_state"],
            }
        )

    return {
        "ok": True,
        "in_queue": live,
        "submitted_via_mcp": known,
        "note": (
            "in_queue vient de SLURM ; submitted_via_mcp vient du registre "
            "local et survit a une perte de contexte."
        ),
    }

#: Bornes de l'intervalle entre deux lectures de `wait_for_job`. Chaque lecture
#: est une requete au controleur Slurm, partage par tout ROMEO : on n'y revient
#: pas plus d'une fois toutes les 30 s, et l'intervalle s'allonge ensuite.
MIN_POLL_SECONDS = 30
MAX_POLL_SECONDS = 120
POLL_BACKOFF = 1.5


@outil(
    annotations=READ_ONLY,
    description=(
        "Attend qu'un job se termine, avec un plafond strict (600 s). Lit Slurm "
        "au plus toutes les 30 s, puis de plus en plus rarement (x1,5 a chaque "
        "lecture, jusqu'a 120 s) pour menager le controleur. Utilise-le seulement "
        "pour un job court : sinon reviens interroger job_status quelques minutes "
        "plus tard."
    ),
)
def wait_for_job(job_id: str, timeout_seconds: int = 120, poll_seconds: int = MIN_POLL_SECONDS,
                 ctx: noyau.Context | None = None) -> dict[str, Any]:
    """Sondage borne et espace. Ne sequestre jamais le modele plus de MAX_WAIT_SECONDS."""
    jid = str(job_id).strip()
    budget = max(10, min(int(timeout_seconds), MAX_WAIT_SECONDS))
    interval = float(max(MIN_POLL_SECONDS, min(int(poll_seconds), MAX_POLL_SECONDS)))
    started = time.monotonic()
    deadline = started + budget

    # La premiere lecture peut reprendre une observation de moins de 20 s.
    last = job_status(jid)
    while True:
        if not last.get("ok"):
            return last
        if last.get("finished"):
            last["waited_seconds"] = round(time.monotonic() - started, 1)
            return last
        # Sans effet si le client n'a fourni aucun jeton de progression.
        noyau.report_progress_from_thread(
            ctx, min(time.monotonic() - started, budget), budget,
            "job {} : {}".format(jid, last.get("state")),
        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # Une derniere lecture a l'echeance plutot qu'une attente perdue. Apres
        # une attente, la lecture interroge Slurm : jamais une observation reprise.
        time.sleep(min(interval, remaining))
        interval = min(MAX_POLL_SECONDS, interval * POLL_BACKOFF)
        last = job_status(jid, max_age_seconds=0)

    last["ok"] = True
    last["timed_out"] = True
    last["note"] = (
        "le job tourne toujours apres {} s d'attente. Ce n'est pas une erreur : "
        "reviens interroger job_status plus tard.".format(budget)
    )
    return last

# =============================================================================
# Balayages parametriques
# =============================================================================
@outil(annotations=MUTATING, description=(
    "Prepare un tableau SLURM : une tache par ligne de parameters, exposee via $PARAMS, "
    "avec max_concurrent taches simultanees. Fige le script et le fichier de parametres. "
    "Enregistre un plan local valable 24 h ; aucune ecriture ni soumission sur ROMEO. "
    "Relis le plan puis appelle job_array_submit(plan_id=..., confirm=true). "
    "Un apercu aux chemins illustratifs ne peut pas etre soumis."
))
def job_array_prepare(
    name: str,
    command: str,
    parameters: list[str],
    max_concurrent: int = 4,
    time_limit: TimeLimit = "1h",
    cpus_per_task: int = 1,
    gpus_per_node: int = 0,
    mem_gb: MemGb = None,
    arch: Arch = None,
    modules: Modules = None,
    spack_packages: SpackPackages = None,
    workdir: str | None = None,
) -> dict[str, Any]:
    """Genere un tableau SLURM pilote par un fichier de parametres."""
    require_account()
    s = session()
    if not parameters:
        return _error("aucun jeu de parametres : le tableau serait vide.")
    if len(parameters) > 1000:
        return _error(
            "{} taches demandees : au-dela de 1000, decoupe en plusieurs "
            "tableaux.".format(len(parameters))
        )
    # La tache N lit la ligne N du fichier de parametres. Un element contenant
    # un saut de ligne decalerait toutes les taches suivantes, sans aucune
    # erreur : le balayage rendrait des resultats faux mais plausibles.
    fautifs = [
        index for index, valeur in enumerate(parameters)
        if "\n" in valeur or "\r" in valeur or not valeur.strip()
    ]
    if fautifs:
        return _error(
            "les jeux de parametres {} sont vides ou contiennent un saut de "
            "ligne. Chaque jeu doit tenir sur une ligne : la tache N lit la "
            "ligne N du fichier.".format(fautifs[:5])
        )
    max_concurrent = max(1, min(int(max_concurrent), len(parameters)))

    spec = JobSpec(
        name=name,
        command=command,
        time=time_limit,
        cpus_per_task=cpus_per_task,
        gpus_per_node=gpus_per_node,
        mem_gb=mem_gb,
        arch=arch,
        modules=modules or [],
        spack_packages=spack_packages or [],
        workdir=workdir,
        array="0-{}%{}".format(len(parameters) - 1, max_concurrent),
    )

    try:
        foyer, racine, alias, hors_ligne = _contexte_chemins(s, False)
        if workdir:
            spec.workdir = check_path(workdir, foyer, racine, alias)
        plan = plan_job(spec, racine)
        # Resoudre d'abord le dossier, puis y reserver des noms propres a cet
        # appel. N tableaux peuvent ainsi partager le meme workdir et nom.
        submission_id = uuid.uuid4().hex
        params_path = posixpath.join(plan.workdir, "parametres-{}.txt".format(submission_id))
        script_path = posixpath.join(plan.workdir, "{}-{}.sbatch".format(name, submission_id))
        spec.command = (
            'PARAMS="$(sed -n "$((SLURM_ARRAY_TASK_ID + 1))p" {})"\n'
            'echo "[romeo-mcp] tache $SLURM_ARRAY_TASK_ID : $PARAMS"\n'
        ).format(shlex.quote(params_path)) + command
        plan = plan_job(spec, racine)
    except (ClusterError, GuardError, SSHError, SSHTimeout) as exc:
        return _error(str(exc))

    resume = {
        "taches": len(parameters),
        "simultanees_max": max_concurrent,
        "partition": plan.partition,
        "arch": plan.arch,
        "workdir": plan.workdir,
        "array": spec.array,
    }

    parameters_text = "\n".join(parameters) + "\n"
    return _prepare_submission("array", s, foyer, racine, hors_ligne,
        [{"plan": asdict(plan), "script_path": script_path,
          "parameters_path": params_path, "parameters_text": parameters_text,
          "parameter_count": len(parameters)}], {
            "resolved": resume, "warnings": ([hors_ligne] if hors_ligne else []) + plan.warnings,
            "parameters_preview": parameters[:5], "parameters_file": params_path,
            "parameters_sha256": hashlib.sha256(parameters_text.encode("utf-8")).hexdigest(),
            "script": plan.script,
        })


# =============================================================================
# Resilience : chaine de segments reprenables
# =============================================================================
@outil(
    annotations=MUTATING,
    description=(
        "Prepare un plan local (24 h), sans soumettre. Decompose un calcul long sous forme de chaine de segments reprenables, "
        "pour depasser la limite de temps d'une partition rapide. Chaque "
        "segment recoit SIGUSR1 avant son expiration pour sauvegarder, et le "
        "suivant demarre apres lui via une dependance, en reprenant du dernier "
        "point de sauvegarde. Un marqueur de fin fait sauter les segments "
        "restants si le calcul se termine avant terme. Ton code doit savoir "
        "reprendre depuis checkpoint_dir et, idealement, traiter SIGUSR1."
    ),
)
def job_resilient_prepare(
    name: str,
    command: str,
    segment_time: str = "1h",
    max_total_time: str = "6h",
    checkpoint_dir: str = "",
    signal_before: int = 300,
    cpus_per_task: int = 16,
    gpus_per_node: int = 1,
    mem_gb: MemGb = None,
    arch: Arch = None,
    spack_packages: SpackPackages = None,
    stage_archive: str | None = None,
    workdir: str | None = None,
    nodes: int = 1,
    ntasks_per_node: int = 1,
    distributed: Distributed = None,
    cpu_bind: CpuBind = None,
    reservation: str | None = None,
    gpus_per_task: int = 0,
    gpu_bind: GpuBind = None,
    omp_places: OmpPlaces = "cores",
    omp_proc_bind: OmpProcBind = "close",
    mpi_environment: MpiEnvironment = None,
    checkpoint_contract: dict | None = None,
) -> dict[str, Any]:
    return workload_preparation.job_resilient_prepare(
        name=name, command=command, segment_time=segment_time,
        max_total_time=max_total_time, checkpoint_dir=checkpoint_dir, signal_before=signal_before,
        cpus_per_task=cpus_per_task, gpus_per_node=gpus_per_node, mem_gb=mem_gb,
        arch=arch, spack_packages=spack_packages, stage_archive=stage_archive,
        workdir=workdir,
        nodes=nodes, ntasks_per_node=ntasks_per_node, distributed=distributed, cpu_bind=cpu_bind,
        reservation=reservation, gpus_per_task=gpus_per_task, gpu_bind=gpu_bind,
        omp_places=omp_places, omp_proc_bind=omp_proc_bind,
        mpi_environment=mpi_environment, checkpoint_contract=checkpoint_contract,
    )


@outil(annotations=MUTATING, description="Soumet la chaine exacte conservee par job_resilient_prepare. Exige confirm=true ; rend tous les job_ids deja soumis, meme en cas d'echec partiel.")
def job_resilient_submit(plan_id: str, confirm: bool = False) -> dict[str, Any]:
    return _submit_prepared("resilient", plan_id, confirm)

# =============================================================================
# Ordonnancement : part d'usage et creneau
# =============================================================================
def _forecast_seconds(hours):
    try:
        value = float(hours)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("La duree doit etre un nombre fini representable en secondes.") from None
    seconds = max(0.0, value) * 3600.0
    if not math.isfinite(value) or not math.isfinite(seconds):
        raise ValueError("La duree doit etre un nombre fini representable en secondes.")
    return seconds


def _forecast_count(count):
    try:
        value = int(count)
        finite = math.isfinite(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Le nombre de ressources depasse les limites numeriques.") from None
    if not finite:
        raise ValueError("Le nombre de ressources depasse les limites numeriques.")
    return max(0, value)


@outil(
    annotations=READ_ONLY,
    description=(
        "Estime l'effet d'une charge envisagee sur la part d'usage du compte, "
        "donc sur la priorite des jobs suivants de l'equipe. Lit l'usage "
        "courant via sshare et le compare a la consommation projetee."
    ),
)
def romeo_fairshare_forecast(
    simulated_cpus: int = 0, simulated_gpus: int = 0, duration_hours: float = 1.0
) -> dict[str, Any]:
    """Projette l'usage supplementaire sur la part d'ordonnancement."""
    cpus = _forecast_count(simulated_cpus)
    gpus = _forecast_count(simulated_gpus)
    secondes = _forecast_seconds(duration_hours)
    try:
        ajout = cpus * secondes
    except OverflowError:
        raise ValueError("Charge simulee trop grande pour une projection numerique.") from None
    if not math.isfinite(ajout):
        raise ValueError("Charge simulee trop grande pour une projection numerique.")
    heures = max(0.0, float(duration_hours))
    require_account()
    s = session()
    try:
        resultat = _sh(
            s,
            "sshare -A {} -a -P -o Account,User,RawShares,NormShares,RawUsage,"
            "EffectvUsage,FairShare 2>/dev/null".format(shlex.quote(DEFAULT_ACCOUNT)),
            timeout=45, max_chars=12_000,
        )
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc))

    if not resultat.ok or resultat.truncated:
        return _error("Releve sshare incomplet ou indisponible.", truncated=resultat.truncated)
    lignes = parse_pipe_table(resultat.stdout)
    if not lignes:
        return _error("sshare n'a rien renvoye pour le compte {}.".format(DEFAULT_ACCOUNT))

    required = {'Account', 'User', 'RawUsage', 'EffectvUsage', 'FairShare'}
    if any(not required.issubset(line) for line in lignes):
        return _error("Releve sshare mal forme ; usage courant inconnu.")
    compte = next((l for l in lignes if l.get('Account', '').strip() == DEFAULT_ACCOUNT
                   and not (l.get("User") or "").strip()), None)
    if compte is None:
        return _error("Compte absent du releve sshare ; usage courant inconnu.")
    moi = next((l for l in lignes if (l.get("User") or "").strip() == s.user), None)

    def _nombre(valeur):
        try:
            value = float(valeur)
            return value if math.isfinite(value) and value >= 0 else None
        except (TypeError, ValueError):
            return None

    usage_brut = _nombre(compte.get("RawUsage"))
    usage_effectif = _nombre(compte.get("EffectvUsage"))
    if usage_brut is None or usage_effectif is None:
        return _error("Valeurs sshare absentes ou invalides ; usage courant inconnu.")

    # Aucune ponderation TRESBillingWeights n'est definie sur les partitions :
    # SLURM facture donc au coeur. Les GPU ne sont pas comptes a part, mais ils
    # imposent en pratique de reserver des coeurs.
    total_estime = usage_brut / usage_effectif if usage_effectif else None
    nouvel_effectif = (
        (usage_brut + ajout) / total_estime if total_estime else None
    )
    hausse_pct = (ajout / usage_brut * 100) if usage_brut else None
    if any(value is not None and not math.isfinite(value)
           for value in (total_estime, nouvel_effectif, hausse_pct)):
        return _error("Projection numerique hors limites ; reduire la charge simulee.")

    lecture = []
    if hausse_pct is None:
        lecture.append("usage courant nul : impossible de projeter une hausse relative.")
    elif hausse_pct < 5:
        lecture.append(
            "Hausse de {:.1f} % de l'usage du compte : effet negligeable sur la "
            "priorite de l'equipe.".format(hausse_pct)
        )
    elif hausse_pct < 30:
        lecture.append(
            "Hausse de {:.0f} % de l'usage du compte : la priorite des jobs "
            "suivants baissera de facon perceptible pendant quelques jours, le "
            "temps que l'usage se decroisse.".format(hausse_pct)
        )
    else:
        lecture.append(
            "Hausse de {:.0f} % de l'usage du compte : effet marque sur la "
            "priorite de toute l'equipe. Envisage d'etaler le calcul, ou "
            "previens tes collegues.".format(hausse_pct)
        )
    if gpus:
        lecture.append(
            "Les {} GPU demandes ne sont pas factures separement : aucune "
            "ponderation TRESBillingWeights n'est definie sur les partitions, "
            "la facturation se fait au coeur.".format(gpus)
        )
    lecture.append(
        "La formule exacte de priorite n'est pas publique : ces chiffres "
        "situent un ordre de grandeur, ils ne predisent pas un rang de file."
    )

    return {
        "ok": True,
        "compte": DEFAULT_ACCOUNT,
        "usage_brut_actuel": usage_brut,
        "usage_effectif_actuel": usage_effectif,
        "ma_part": {
            "utilisateur": s.user,
            "usage_brut": _nombre(moi.get("RawUsage")) if moi else None,
            "fairshare": _nombre(moi.get("FairShare")) if moi else None,
        },
        "charge_simulee": {
            "coeurs": cpus, "gpus": gpus, "heures": heures,
            "cout_coeur_secondes": round(ajout),
        },
        "usage_effectif_projete": (
            round(nouvel_effectif, 6) if nouvel_effectif is not None else None
        ),
        "hausse_relative_pct": round(hausse_pct, 1) if hausse_pct is not None else None,
        "lecture": lecture,
    }


#: Fraicheur suffisante pour orienter le choix d'une partition.
SLOT_MAX_AGE_SECONDS = 60
#: Profondeur de la file PENDING par partition, par cible SSH.
_PENDING_CACHE = ReadCache(capacity=4)

@outil(
    annotations=READ_ONLY,
    description=(
        "Recommande ou soumettre en confrontant la file d'attente a l'etat du "
        "parc : quelle partition et quelle architecture demarreraient le plus "
        "vite pour la taille de job envisagee."
    ),
)
def suggest_submission_slot(
    nodes: int = 1, gpus_per_node: int = 0, hours: float = 1.0
) -> dict[str, Any]:
    """Compare les partitions pour la forme de job demandee."""
    secondes = max(60, int(_forecast_seconds(hours)))
    nodes = _forecast_count(nodes)
    gpus_per_node = _forecast_count(gpus_per_node)
    if nodes < 1:
        return _error("nodes doit etre au moins egal a 1.")
    s = session()
    # Seul l'inventaire des noeuds sert ici : la file personnelle n'est pas lue
    # (le sshare du releve reste emis). Une vue de moins d'une minute suffit.
    etat = romeo_status(include_queue=False, max_age_seconds=SLOT_MAX_AGE_SECONDS)
    if not etat.get("ok"):
        return etat

    # La file PENDING de tout le cluster est la lecture la plus couteuse pour le
    # controleur : elle est partagee une minute entre les appels.
    cle = (s.host, s.user)
    memorise = _PENDING_CACHE.get(cle, SLOT_MAX_AGE_SECONDS)
    if memorise is not None:
        file_par_partition, age_file = memorise
    else:
        try:
            attente = _sh(
                s, "squeue -h -t PENDING -o '%P|%D' 2>/dev/null", timeout=40,
                max_chars=40_000,
            )
        except (SSHError, SSHTimeout) as exc:
            return _error(str(exc))

        if not attente.ok or attente.truncated:
            return _error("File PENDING incomplete ou indisponible ; recommandation impossible.",
                          truncated=attente.truncated)
        file_par_partition = {}
        for ligne in attente.stdout.splitlines():
            if not ligne.strip():
                continue
            morceaux = ligne.split("|")
            if len(morceaux) != 2 or not morceaux[0].strip() or not morceaux[1].strip().isdigit():
                return _error("Releve PENDING mal forme ; recommandation impossible.")
            if morceaux and morceaux[0].strip():
                nom = morceaux[0].strip().rstrip("*")
                file_par_partition[nom] = file_par_partition.get(nom, 0) + 1
        _PENDING_CACHE.put(cle, file_par_partition)
        age_file = 0.0

    arch = "armgpu" if gpus_per_node > 0 else "x64cpu"
    inventaire = (etat.get("nodes") or {}).get(arch, {})
    libres = inventaire.get("idle", 0)
    partiels = inventaire.get("mixed", 0)

    options = []
    for nom in PARTITION_ORDER:
        partition = PARTITIONS[nom]
        capacite = partition["nodes_by_arch"].get(arch, 0)
        tient = secondes <= partition["max_seconds"]
        assez = nodes <= capacite
        options.append(
            {
                "partition": nom,
                "convient": bool(tient and assez),
                "limite_temps": format_slurm_time(partition["max_seconds"]),
                "noeuds_exposes": capacite,
                "jobs_en_attente": file_par_partition.get(nom, 0),
                "raison": (
                    "temps demande superieur a la limite" if not tient
                    else "n'expose que {} noeuds {}".format(capacite, arch)
                    if not assez else "compatible"
                ),
            }
        )

    eligibles = [o for o in options if o["convient"]]
    # On vise la partition la plus courte qui convient : elle expose davantage
    # de noeuds, et l'ordonnanceur y place plus facilement un job en
    # remplissage opportuniste. La profondeur de file est indicative : trois
    # jobs de plusieurs jours bloquent plus qu'une dizaine de jobs d'une heure.
    recommandee = min(
        eligibles, key=lambda o: PARTITION_ORDER.index(o["partition"])
    ) if eligibles else None

    conseils = []
    if recommandee:
        conseils.append(
            "Vise `{}` : c'est la partition la plus courte qui couvre {} h, "
            "elle expose {} noeuds {} et l'ordonnanceur y insere plus "
            "facilement un job en remplissage. ({} job(s) en attente.)".format(
                recommandee["partition"], hours, recommandee["noeuds_exposes"],
                arch, recommandee["jobs_en_attente"],
            )
        )
        plus_calme = [
            o for o in eligibles
            if o["jobs_en_attente"] * 3 < recommandee["jobs_en_attente"]
        ]
        if plus_calme:
            conseils.append(
                "`{}` est nettement moins encombree ({} en attente contre {}) : "
                "a considerer si ta demande est volumineuse.".format(
                    plus_calme[0]["partition"], plus_calme[0]["jobs_en_attente"],
                    recommandee["jobs_en_attente"],
                )
            )
    else:
        conseils.append(
            "Aucune partition ne convient a {} noeud(s) {} pendant {} h. Reduis "
            "la taille ou la duree.".format(nodes, arch, hours)
        )
    if libres >= nodes:
        conseils.append(
            "{} noeuds {} sont entierement libres : un job de cette taille peut "
            "demarrer immediatement.".format(libres, arch)
        )
    elif libres + partiels >= nodes:
        conseils.append(
            "Seulement {} noeuds {} entierement libres, mais {} sont "
            "partiellement occupes : un job plus modeste y demarrerait tout de "
            "suite.".format(libres, arch, partiels)
        )
    else:
        conseils.append(
            "Le parc {} est charge ({} libres pour {} demandes) : attends-toi a "
            "patienter en file.".format(arch, libres, nodes)
        )

    return {
        "ok": True, "arch": arch, "nodes_demandes": nodes,
        "noeuds_libres": libres, "noeuds_partiels": partiels,
        "options": options,
        "recommandation": recommandee["partition"] if recommandee else None,
        "conseils": conseils,
        "queue_observation": {"cached": memorise is not None, "age_seconds": round(age_file, 1),
                              "cluster_cached": bool((etat.get("observation") or {}).get("cached"))},
    }

# =============================================================================
# Enchainements de jobs
# =============================================================================
@outil(annotations=MUTATING, description=(
    "Prepare et valide toutes les etapes d'un pipeline SLURM, leur ordre et leurs dependances. "
    "Les etapes heritent de l'architecture et des logiciels declares. Fige tous les scripts. "
    "Enregistre un plan local valable 24 h ; aucune ecriture ni soumission sur ROMEO. "
    "Relis le plan puis appelle job_pipeline_submit(plan_id=..., confirm=true). "
    "Un apercu aux chemins illustratifs ne peut pas etre soumis."
))
def job_pipeline_prepare(
    name: str,
    stages: list[dict],
    arch: Arch = None,
    spack_packages: SpackPackages = None,
    modules: Modules = None,
) -> dict[str, Any]:
    """Valide et conserve les scripts et dependances d'un pipeline."""
    require_account()
    s = session()
    if not _NOM_ENCHAINEMENT.match(name or ""):
        return _error(
            "nom d'enchainement invalide : {!r}. Attendu 1 a 48 caracteres "
            "parmi lettres, chiffres, point, tiret et souligne.".format(name)
        )

    try:
        etapes = ordonner(valider_etapes(stages))
    except ClusterError as exc:
        return _error(str(exc))

    try:
        foyer, racine, alias, hors_ligne = _contexte_chemins(s, False)
    except (SSHError, SSHTimeout) as exc:
        return _error(str(exc))

    defauts = {"arch": arch, "spack_packages": spack_packages, "modules": modules}
    plans, resume, avertissements = [], [], ([hors_ligne] if hors_ligne else [])

    for etape in etapes:
        fusionnee = heriter(etape, defauts)
        spec = JobSpec(
            name="{}-{}".format(name, fusionnee["name"])[:64],
            command=fusionnee["command"],
            time=fusionnee.get("time_limit") or "1h",
            nodes=int(fusionnee.get("nodes") or 1),
            ntasks_per_node=int(fusionnee.get("ntasks_per_node") or 1),
            cpus_per_task=int(fusionnee.get("cpus_per_task") or 1),
            gpus_per_node=int(fusionnee.get("gpus_per_node") or 0),
            mem_gb=fusionnee.get("mem_gb"),
            arch=fusionnee.get("arch"),
            partition=fusionnee.get("partition"),
            modules=fusionnee.get("modules") or [],
            spack_packages=fusionnee.get("spack_packages") or [],
            workdir=posixpath.join(racine, "mcp-pipelines", name, fusionnee["name"]),
            array=fusionnee.get("array"),
            distributed=fusionnee.get("distributed"),
            container=fusionnee.get("container"),
            redirect_caches=bool(fusionnee.get("redirect_caches")),
            job_tmpdir=bool(fusionnee.get("job_tmpdir")),
        )
        try:
            plan = plan_job(spec, racine)
        except (ClusterError, GuardError) as exc:
            return _error(
                "etape {!r} : {}. Rien n'a ete soumis : un enchainement est "
                "valide en entier avant que la premiere etape ne parte.".format(
                    etape["name"], exc)
            )
        plans.append((etape, plan))
        avertissements.extend(
            "etape {} : {}".format(etape["name"], a) for a in plan.warnings
        )
        resume.append({
            "stage": etape["name"],
            "depends_on": etape["depends_on"],
            "condition": etape["condition"],
            "partition": plan.partition,
            "arch": plan.arch,
            "time": format_slurm_time(plan.seconds),
            "total_cpus": plan.total_cpus,
            "total_gpus": plan.total_gpus,
            "workdir": plan.workdir,
        })

    return _prepare_submission("pipeline", s, foyer, racine, hors_ligne,
        [{"stage": etape, "plan": asdict(plan)} for etape, plan in plans], {
            "pipeline": name, "order": [e["name"] for e, _ in plans],
            "stages": resume, "warnings": avertissements,
            "scripts": {e["name"]: p.script for e, p in plans},
        })
