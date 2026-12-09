"""Transferts de fichiers entre la machine locale et ROMEO.

``rsync`` est prefere quand il est present (transfert incremental, utile pour
resynchroniser un repertoire de resultats), avec repli sur ``scp`` qui est
toujours livre avec OpenSSH.

Ces transferts ouvrent leur propre connexion SSH : ils ne passent pas par la
session persistante, dont le protocole a sentinelles est concu pour du texte.
"""

from __future__ import annotations

import hashlib
import posixpath
import shlex
import shutil
import subprocess
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .ssh import SSHError
from .resource_locks import ResourceLease
from .transfer_progress import DestinationProgress, LocalDestination, MAX_BYTES, regular_file_signature

_TRANSFER_TIMEOUT = 900  # 15 min : un resultat de simulation peut etre lourd.
_RUNNER = ContextVar("romeo_transfer_runner", default=None)
_CONFINEMENT = ContextVar("romeo_transfer_confinement", default=None)
_CANCEL_CHECK = ContextVar("romeo_transfer_cancel_check", default=None)
_PROGRESS_PROBE = ContextVar("romeo_transfer_progress_probe", default=None)


@contextmanager
def _copy_probe(probe):
    """Expose measurements only to the runner while the copy process runs."""
    token = _PROGRESS_PROBE.set(probe if _RUNNER.get() is not None else None)
    try:
        yield
    finally:
        _PROGRESS_PROBE.reset(token)


def _source_signature(path):
    try:
        current = regular_file_signature(path)
        return current if current is not None and 0 < current[2] <= MAX_BYTES else None
    except (OSError, ValueError):
        return None


def _upload_probe(guard, source, original):
    if original is None or _RUNNER.get() is None:
        return None
    def sample(final=False):
        if _source_signature(source) != original:
            return {'valid': False}
        return guard.finish_sample() if final else guard.sample()
    return DestinationProgress(original[2], sample, lambda: sample(final=True))


def _download_probe(guard, destination):
    total = guard.ready.get('bytes_total')
    if _RUNNER.get() is None or type(total) is not int or not 0 < total <= MAX_BYTES:
        return None
    local = LocalDestination(destination)
    def sample(final=False):
        remote = guard.finish_sample() if final else guard.sample()
        if remote is None:
            return None
        done = local.sample() if remote.get('valid') is True else None
        return {**remote, 'valid': remote.get('valid') is True and done is not None, 'bytes_present': done}
    return DestinationProgress(total, sample, lambda: sample(final=True))


@contextmanager
def confined_paths(roots, verify=True):
    token = _CONFINEMENT.set((roots, verify))
    try:
        yield
    finally:
        _CONFINEMENT.reset(token)


@contextmanager
def transfer_runner(executor, cancellation_check=None):
    """Inject supervision in a detached worker without changing synchronous callers."""
    token = _RUNNER.set(executor)
    cancel_token = _CANCEL_CHECK.set(cancellation_check)
    try:
        yield
    finally:
        _CANCEL_CHECK.reset(cancel_token)
        _RUNNER.reset(token)


def _has_rsync() -> bool:
    return shutil.which("rsync") is not None


def _run(argv: list[str], what: str) -> str:
    executor = _RUNNER.get()
    if executor is not None:
        return executor(argv, what)
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TRANSFER_TIMEOUT,
            # stdin du serveur = tube JSON-RPC MCP : l'enfant ne doit pas en heriter.
            stdin=subprocess.DEVNULL,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
    except subprocess.TimeoutExpired as exc:
        raise SSHError(
            "{} a depasse {} s. Pour un volume important, lance plutot une "
            "archive cote cluster puis transfere-la.".format(what, _TRANSFER_TIMEOUT)
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        # Le rappel post-quantique d'OpenSSH 10 pollue toutes les sorties.
        detail = "\n".join(
            line
            for line in detail.splitlines()
            if "post-quantum" not in line
            and "store now" not in line
            and line.strip() not in ("", "**")
        )
        raise SSHError("{} a echoue (code {}) :\n{}".format(what, proc.returncode, detail))
    return (proc.stdout or "").strip()


def empreinte_locale(chemin: Path, algorithme: str = "sha256") -> str:
    """Empreinte d'un fichier local, calculee par blocs."""
    resume = hashlib.new(algorithme)
    with chemin.open("rb") as flux:
        for bloc in iter(lambda: flux.read(1 << 20), b""):
            resume.update(bloc)
    return resume.hexdigest()


def commande_empreinte(chemin: str, algorithme: str = "sha256") -> str:
    """Commande distante donnant l'empreinte d'un fichier.

    Sans tube : dans `... | cut`, le code de retour lu est celui de `cut`, qui
    reussit toujours. Un fichier absent ou illisible passait donc pour un
    transfert corrompu, et l'appelant relançait indefiniment un transfert qui
    ne pouvait pas aboutir. Le decoupage se fait cote Python.
    """
    return "{}sum {}".format(algorithme, shlex.quote(chemin))


def empreinte_depuis_sortie(sortie: str) -> str:
    """Extrait l'empreinte de la sortie de `<algo>sum`, ou rend une chaine vide."""
    premier = (sortie or "").strip().split()
    # `sha256sum` ecrit « <empreinte>  <chemin> » ; toute autre forme signale
    # une erreur qu'il ne faut pas prendre pour une empreinte.
    if premier and len(premier[0]) >= 32 and all(
        c in "0123456789abcdefABCDEF" for c in premier[0]
    ):
        return premier[0].lower()
    return ""


def upload(host: str, local_path: str, remote_path: str) -> dict:
    """Envoie un fichier ou un repertoire local vers ROMEO."""
    if not local_path:
        raise SSHError("local_path doit designer explicitement une source locale.")
    source = Path(local_path).expanduser()
    if not source.exists():
        raise SSHError("fichier local introuvable : {}".format(source))

    policy = _CONFINEMENT.get()
    if policy is not None:
        from .confined_transfers import TransferGuard
        original = _source_signature(source) if _RUNNER.get() is not None else None
        with TransferGuard(host, remote_path, policy[0], 'upload', source.name, source.is_dir(), policy[1],
                           bytes_total=original[2] if original is not None else None) as guard:
            expected = empreinte_locale(source) if policy[1] and source.is_file() else None
            argv = ['scp', '-q', '-o', 'BatchMode=yes']
            if source.is_dir():
                argv.append('-r')
            with _copy_probe(_upload_probe(guard, source, original)):
                _run([*argv, str(source), '{}:{}'.format(host, guard.ready['proxy'])], 'envoi confine')
            observed = guard.commit(expected)
        size = sum(f.stat().st_size for f in source.rglob('*') if f.is_file()) if source.is_dir() else source.stat().st_size
        return {'sent': str(source), 'to': observed['actual_path'], 'bytes': size,
                'transport': 'scp', 'remote_sha256': observed['sha256']}

    target = "{}:{}".format(host, remote_path)
    if _has_rsync():
        argv = ["rsync", "-az", "--partial", str(source), target]
        mode = "rsync"
    else:
        argv = ["scp", "-q", "-o", "BatchMode=yes"]
        if source.is_dir():
            argv.append("-r")
        argv += [str(source), target]
        mode = "scp"

    _run(argv, "envoi de {}".format(source.name))
    size = (
        sum(f.stat().st_size for f in source.rglob("*") if f.is_file())
        if source.is_dir()
        else source.stat().st_size
    )
    return {
        "sent": str(source),
        "to": remote_path,
        "bytes": size,
        "transport": mode,
    }


def _destination(remote_path, local_path):
    destination = Path(local_path).expanduser().resolve()
    return destination / posixpath.basename(remote_path) if destination.is_dir() else destination


def _version(path):
    try:
        info = os.stat(path, follow_symlinks=False)
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except FileNotFoundError:
        return None


def _publish_local(source, target):
    if source.is_symlink() or target.is_symlink():
        raise SSHError('La publication locale refuse les liens symboliques.')
    if source.is_dir() and target.is_dir():
        for child in source.iterdir():
            _publish_local(child, target / child.name)
    else:
        os.replace(source, target)


def download(host: str, remote_path: str, local_path: str, recursive: bool = False) -> dict:
    """Copy privately, then publish under an exclusive local reservation."""
    if not local_path:
        raise SSHError("local_path doit designer explicitement une destination locale.")
    destination = _destination(remote_path, local_path)
    with ResourceLease([(destination, True)]):
        destination.parent.mkdir(parents=True, exist_ok=True)
        previous = _version(destination)
        with tempfile.TemporaryDirectory(prefix='.romeo-download-', dir=destination.parent) as temporary:
            staged = Path(temporary) / 'payload'
            result = _download(host, remote_path, str(staged), recursive)
            checker = _CANCEL_CHECK.get()
            if checker is not None:
                checker()
            if previous != _version(destination):
                raise SSHError('La destination locale a change pendant le transfert ; publication refusee.')
            if not staged.exists():
                raise SSHError('Le processus de transfert n\'a pas cree la copie locale attendue.')
            checksum = result.get('remote_sha256')
            if checksum and staged.is_file() and empreinte_locale(staged) != checksum:
                raise SSHError('Empreinte de la copie locale differente ; publication refusee.')
            _publish_local(staged, destination)
            return {**result, 'to': str(destination),
                    'bytes': destination.stat().st_size if destination.is_file() else None}


def _download(host: str, remote_path: str, local_path: str, recursive: bool = False) -> dict:
    """Rapatrie un fichier ou un repertoire depuis ROMEO."""
    if not local_path:
        raise SSHError("local_path doit designer explicitement une destination locale.")
    destination = Path(local_path).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)

    policy = _CONFINEMENT.get()
    if policy is not None:
        from .confined_transfers import TransferGuard
        name = posixpath.basename(remote_path)
        with TransferGuard(host, remote_path, policy[0], 'download', name, recursive, policy[1]) as guard:
            if not guard.ready['is_dir'] and destination.is_dir():
                destination = destination / name
            argv = ['scp', '-q', '-o', 'BatchMode=yes']
            if recursive:
                argv.append('-r')
            with _copy_probe(_download_probe(guard, destination)):
                _run([*argv, '{}:{}'.format(host, guard.ready['proxy']), str(destination)], 'recuperation confinee')
            observed = guard.commit()
        return {'downloaded': remote_path, 'to': str(destination),
                'bytes': destination.stat().st_size if destination.is_file() else None,
                'transport': 'scp', 'remote_sha256': observed['sha256']}

    source = "{}:{}".format(host, remote_path)
    if _has_rsync():
        argv = ["rsync", "-az", "--partial", source, str(destination)]
        mode = "rsync"
    else:
        argv = ["scp", "-q", "-o", "BatchMode=yes"]
        if recursive:
            argv.append("-r")
        argv += [source, str(destination)]
        mode = "scp"

    _run(argv, "recuperation de {}".format(remote_path))
    size = destination.stat().st_size if destination.is_file() else None
    return {
        "downloaded": remote_path,
        "to": str(destination),
        "bytes": size,
        "transport": mode,
    }
