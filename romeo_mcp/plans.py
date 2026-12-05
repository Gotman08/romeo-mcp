"""Regles de preparation et d'execution des plans exacts, sans interface MCP."""
from dataclasses import asdict
import hashlib
import json
import time
from .resource_locks import ResourceLease, ResourceBusy
from .cluster import DEFAULT_HOST, require_account
from .guard import GuardError, check_path, check_project_write
from .confirmation import confirm_with_user, submission_message
from .pipeline import clause_dependance
from .registry import PLAN_TTL_SECONDS, registry
from .remote_paths import ensure_private_folder
from .slurm import JobSpec, Plan, plan_job
from .ssh import SSHError, session
from .execution_backend import (_contexte_chemins, _controle_du_script_genere,
                                _doublon_recent, _error, _soumettre_sbatch)

_SUBMIT_TOOLS = {
    "job": "job_submit", "array": "job_array_submit", "pipeline": "job_pipeline_submit",
    "resilient": "job_resilient_submit", "profile": "job_profile_submit",
    "dataset": "dataset_download", "service": "service_start",
    "python_env": "python_env_create", "python_packages": "python_packages_install",
    "python_wheel": "python_wheel_build", "allocation": "cluster_allocation_start",
    "command": "compute_command_run",
    "resume": "job_resume_submit", "checkpoint_protect": "checkpoint_protect_submit",
}


def _submission_target(s, home: str, scratch: str) -> dict:
    return {"host": getattr(s, "host", DEFAULT_HOST), "account": require_account(),
            "home": home, "scratch": scratch}


def _written_paths(plan, preview) -> list[str]:
    """Dossiers qu'un job ecrira : travail, checkpoints, copies et environnement."""
    contract = plan.spec.checkpoint_contract or {}
    candidates = (plan.workdir, plan.spec.checkpoint_dir, contract.get("backup_dir"), preview.get("env_path"))
    return [path for path in candidates if path]


def prepare_submission(kind, s, home, scratch, offline, entries, preview) -> dict:
    """Fige les scripts ; une simulation illustrative ne devient jamais executable."""
    from .checkpoint_jobs import runtime_files
    generated = {}
    for entry in entries:
        value = entry["plan"]
        plan = Plan(**{**value, "spec": JobSpec(**value["spec"])})
        if not offline:
            for path in _written_paths(plan, preview):
                check_project_write(path, s)
        for item in runtime_files(plan):
            previous = generated.get(item["path"])
            if previous and previous["sha256"] != item["sha256"]:
                raise ValueError("Deux etapes declarent des fichiers runtime differents au meme chemin")
            generated[item["path"]] = item
    files = list(generated.values())
    metadata = [{k: v for k, v in item.items() if k != "content"} for item in files]
    result = {"ok": True, "submitted": False, "mode": "prepared", **preview,
              "runtime_artifacts": metadata,
              "submittable": not bool(offline)}
    if offline:
        return {**result, "mode": "simulation", "plan_id": None,
                "next_step": "Reconnecte-toi ou configure ROMEO_SCRATCH, puis prepare un nouveau plan."}
    payload = {"kind": kind, "target": _submission_target(s, home, scratch),
               "entries": entries, "preview": preview, "runtime_files": files}
    identity = registry().prepare_submission(payload)
    return {**result, **identity, "storage": str(registry().path),
            "next_step": "Relis les scripts et avertissements, puis appelle {} avec ce plan_id et confirm=true."
                         .format(_SUBMIT_TOOLS[kind])}


def submit_prepared(kind: str, plan_id: str, confirm: bool, ctx=None) -> dict:
    if confirm is not True:
        return _error("La soumission exige confirm=true apres lecture du plan.", submitted=False)
    try:
        saved = registry().prepared_submission(plan_id)
        # confirm=true peut venir du modele seul : si le client sait demander,
        # l'utilisateur confirme le resume du plan avant toute reservation.
        message = submission_message(kind, plan_id, saved) if ctx is not None else None
        if message is not None:
            refusal = confirm_with_user(ctx, message, submitted=False, plan_id=plan_id)
            if refusal is not None:
                return refusal
        if saved is None:
            return _submit_prepared(kind, plan_id, confirm)
        payload = saved['payload']
        intent = {'target': payload['target'], 'scripts': [entry['plan']['script'] for entry in payload['entries']]}
        fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
        with ResourceLease([('action:submission:' + fingerprint, True)]):
            return _submit_prepared(kind, plan_id, confirm, fingerprint)
    except (ResourceBusy, ValueError) as exc:
        return _error(str(exc), submitted=False)


def _submit_prepared(kind: str, plan_id: str, confirm: bool, fingerprint=None) -> dict:
    """Execute une seule fois le contenu conserve, sans regenerer de script."""
    if confirm is not True:
        return _error("La soumission exige confirm=true apres lecture du plan.", submitted=False)
    store = registry()
    try:
        saved = store.prepared_submission(plan_id)
    except ValueError as exc:
        return _error(str(exc), submitted=False)
    if not saved or saved["payload"]["kind"] != kind:
        return _error("Plan introuvable ou incompatible avec cet outil. Prepare un nouveau plan.", submitted=False)
    if saved["state"] != "ready":
        if saved["state"] == "submitted":
            return {**saved["result"], "already_submitted": True}
        return _error("Ce plan a deja fait l'objet d'une tentative de soumission. "
                      "Consulte list_jobs avant de preparer un autre plan.",
                      plan_id=plan_id, state=saved["state"], previous_result=saved["result"])
    if saved["created_at"] <= time.time() - PLAN_TTL_SECONDS:
        return _error("Plan expire (24 h). Prepare un nouveau plan.", submitted=False)
    require_account()
    s = session()
    home, scratch, _, _ = _contexte_chemins(s, True)
    payload = saved["payload"]
    if payload["target"] != _submission_target(s, home, scratch):
        return _error("La cible SSH, le compte ou les racines ont change. Prepare un nouveau plan.", submitted=False)
    plans = []
    for entry in payload["entries"]:
        serialized = entry["plan"]
        plan = Plan(**{**serialized, "spec": JobSpec(**serialized["spec"])})
        problems = _controle_du_script_genere(plan.script)
        if problems:
            return _error("Controle du script : " + " ; ".join(problems), submitted=False)
        plans.append((entry, plan))
    from .checkpoint_jobs import RUNTIME_MODULES, runtime_directory
    allowed_files = {runtime_directory(plan.spec, plan.workdir) + "/" + name
                     for _, plan in plans if plan.spec.checkpoint_contract is not None or plan.spec.mpi_environment is not None
                     for name in (*RUNTIME_MODULES, "config.json")}
    files = payload.get("runtime_files", [])
    if {item["path"] for item in files} != allowed_files or any(
        hashlib.sha256(item["content"].encode()).hexdigest() != item["sha256"] for item in files
    ):
        return _error("Fichiers runtime absents, alteres ou hors du plan", submitted=False)
    if kind == "job":
        previous = _doublon_recent(plans[0][1].script)
        if previous:
            return _error("Un job identique est deja actif. Consulte job_status.",
                          duplicate_of=previous["job_id"], submitted=False)
    try:
        # Avant la reservation : un plan refuse reste consultable et rien n'est ecrit.
        for _, plan in plans:
            for path in _written_paths(plan, payload["preview"]):
                check_project_write(path, s)
                ensure_private_folder(s, path)
    except (GuardError, SSHError) as exc:
        return _error(str(exc), submitted=False)
    if not store.claim_submission(plan_id, fingerprint):
        return _error("Plan ou intention identique deja reserve, actif, incertain ou expire. "
                      "Consulte list_jobs et job_status avant une nouvelle tentative.", plan_id=plan_id, submitted=False)

    submitted, identifiers = [], {}
    result = {}
    previous_script = None
    try:
        for item in files:
            check_path(item["path"], home, scratch, getattr(s, "path_aliases", []))
            s.write_file(item["path"], item["content"], mode="400")
        for entry, plan in plans:
            artifacts = {"runtime": [{k: v for k, v in item.items() if k != "content"} for item in files]} if files else {}
            if "parameters_path" in entry:
                s.write_file(entry["parameters_path"], entry["parameters_text"], mode="400")
                artifacts["parameters"] = {
                    "path": entry["parameters_path"], "source": "generated_content",
                    "sha256": hashlib.sha256(entry["parameters_text"].encode("utf-8")).hexdigest(),
                    "rows": entry["parameter_count"],
                }
            stage = entry.get("stage")
            clause = clause_dependance(stage, identifiers) if stage else ""
            submission = _soumettre_sbatch(
                s, plan, plan.spec.name, options=(clause,) if clause else (),
                ecrire=not entry.get("reuse_previous_script", False),
                script_path=previous_script if entry.get("reuse_previous_script") else entry.get("script_path"), artifacts=artifacts,
                note="plan {} ({})".format(plan_id, kind))
            if not submission["ok"]:
                result = {**submission, "submitted_stages": submitted,
                          "job_ids": list(identifiers.values()),
                          "next_step": "Consulte list_jobs avant une nouvelle preparation ; "
                                       "les etapes deja soumises restent actives."}
                if stage:
                    result["failed_stage"] = stage["name"]
                break
            previous_script = submission["script_path"]
            if stage:
                identifiers[stage["name"]] = submission["job_id"]
                submitted.append({"stage": stage["name"], "job_id": submission["job_id"],
                                  "depends_on": [identifiers[d] for d in stage["depends_on"]]})
                # Une interruption entre deux etapes ne doit pas effacer les
                # identifiants deja obtenus ni permettre de relancer le plan.
                store.update_submission(plan_id, "submitting", {"submitted_stages": submitted})
        else:
            preview = payload["preview"]
            result = {"ok": True, "submitted": True, "submission_observed": True,
                      "scheduler_completed": False, "result_validated": False, "warnings": preview["warnings"],
                      "next_step": "Consulte job_status, job_log_tail puis job_efficiency."}
            if kind in {"pipeline", "resilient"}:
                result.update(pipeline=preview.get("pipeline", "resilient"), stages=submitted,
                              job_ids=list(identifiers.values()))
                if "resolved" in preview:
                    result["resolved"] = preview["resolved"]
            else:
                result.update(submission, resolved=preview["resolved"])
                if kind == "service":
                    result["service_id"] = plan_id
                    result["next_step"] = "Consulte service_status(service_id), puis service_connection_info quand pret."
                if kind == "array":
                    result["parameters_file"] = plans[0][0]["parameters_path"]
    except Exception as exc:
        # La tentative reste consommee : apres une coupure reseau, l'absence
        # d'accuse de reception n'est pas une preuve d'absence du job.
        result = _error("Soumission interrompue : {}. Verifie list_jobs avant toute nouvelle tentative."
                        .format(exc), submitted_stages=submitted, job_ids=list(identifiers.values()),
                        submission_outcome="unknown", retry_safe=False)
    result.update(plan_id=plan_id, plan_sha256=saved["sha256"])
    state = "submitted" if result["ok"] else "uncertain" if result.get("submission_outcome") == "unknown" else "failed"
    store.update_submission(plan_id, state, result)
    return result



def prepare_spec(kind: str, spec: JobSpec, *, details: dict | None = None,
                 connection=None, context: tuple | None = None) -> dict:
    require_account()
    s = connection or session()
    home, scratch, aliases, offline = context if context is not None else _contexte_chemins(s, False)
    if spec.workdir:
        spec.workdir = check_path(spec.workdir, home, scratch, aliases)
    plan = plan_job(spec, scratch)
    details = dict(details or {})
    extra_warnings = details.pop("warnings", [])
    preview = {"script": plan.script, "warnings": plan.warnings + extra_warnings,
               "resolved": {"arch": plan.arch, "partition": plan.partition, "workdir": plan.workdir},
               **(details or {})}
    return prepare_submission(kind, s, home, scratch, offline, [{"plan": asdict(plan)}], preview)


def get_plan(plan_id: str) -> dict:
    saved = registry().prepared_submission(plan_id)
    if saved is None:
        return _error("Plan introuvable.")
    return {"ok": True, "plan_id": plan_id, "plan_sha256": saved["sha256"],
            "created_at": saved["created_at"], "expires_at": saved["created_at"] + PLAN_TTL_SECONDS,
            "expired": saved["created_at"] + PLAN_TTL_SECONDS <= time.time(),
            "state": saved["state"], "result": saved["result"], "plan": saved["payload"],
            "storage": str(registry().path)}
