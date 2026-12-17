#!/usr/bin/env python3
"""Lance toutes les suites de tests et agrege leurs verdicts.

Chaque suite tourne dans son propre processus : une suite qui plante ou qui
appelle `sys.exit` n'emporte pas les autres, et l'etat global d'un module
(session SSH, caches) ne fuit pas d'une suite a la suivante.

Par defaut, seules les suites hors ligne sont executees. Les suites qui
parlent au cluster soumettent de vrais jobs et prennent plusieurs minutes :
elles s'ajoutent explicitement avec `--live`.

Usage :
    python tests/run_all.py              # suites hors ligne
    python tests/run_all.py --live       # + suites cluster
    python tests/run_all.py --only units # une seule suite
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RACINE = Path(__file__).resolve().parents[1]

#: (cle, chemin, description, besoin du cluster)
SUITES = [
    ("rtk", "tests/test_rtk.py",
     "reecriture RTK, garde-fous, delai global, absence de replay et statistiques", False),
    ("romeollm", "tests/test_romeollm.py",
     "CLI RomeoLLMTool simulee, plans, gateway, limites et protocole MCP", False),
    ("units", "tests/test_units.py",
     "durees, partitions, architectures, sbatch, garde-fous", False),
    ("project-spaces", "tests/test_project_spaces.py",
     "dossier par login, cours, dossier prive, commandes du login et plans de jobs", False),
    ("workloads", "tests/test_workloads.py",
     "diagnostic, lanceurs, gabarits, materiel", False),
    ("regressions", "tests/test_regressions.py",
     "defauts constates : ils doivent rester corriges", False),
    ("mcp-boundaries", "tests/test_mcp_boundaries.py",
     "cadrage SSH, catalogues Spack, enveloppes shell et fichiers bornes", False),
    ("context-boundaries", "tests/test_context_boundaries.py",
     "diagnostics bornes, observations completes et limites numeriques", False),
    ("confined-paths", "tests/test_confined_paths.py",
     "noms litteraux, liens symboliques, substitutions et transferts confines", False),
    ("job-io", "tests/test_job_io.py",
     "tableaux concurrents dans un meme dossier et contenu reel des journaux", False),
    ("tool-actions", "tests/test_tool_actions.py",
     "effets MCP, plans persistants, soumission exacte et recherches bornees", False),
    ("lifecycles", "tests/test_lifecycles.py",
     "services, configurations typees, fichiers atomiques et releves immuables", False),
    ("observability", "tests/test_observable_operations.py",
     "fraicheur, coupures SSH, operations persistantes, transferts et annulation", False),
    ("concurrency", "tests/test_concurrency.py",
     "reservations interprocessus, collisions, publication privee et recuperation apres arret", False),
    ("context-concurrency", "tests/test_context_concurrency.py",
     "lectures reservees, workers distincts, saturation stdio et annulations comptabilisees", False),
    ("checkpoints", "tests/test_checkpoints.py",
     "reprise prouvee, rangs/signaux, quotas, protection et ressources paralleles", False),
    ("evenements", "tests/test_evenements.py",
     "evenements MCP de fin de job : opt-in, curseur, contenu structure et arret du sondage", False),
    ("ajouts", "tests/test_ajouts.py",
     "enchainements de jobs, controle de derive du modele", False),
    ("docs", "tests/test_docs.py",
     "recherche, contexte, pagination, portabilite et protocole documentaire", False),
    ("setup", "tests/test_setup.py",
     "configuration privee, allocation explicite et confidentialite", False),
    ("accompagnement", "tests/test_accompagnement.py",
     "profils MCP, diagnostic distant simule et reproductibilite privee", False),
    ("updates", "tests/test_updates.py",
     "releases, confirmation, activation, retour et isolation des mises a jour", False),
    ("update-tools", "tests/test_update_tools.py",
     "automatisme autorise, workers, interruptions, retour et protocole MCP", False),
    ("issue-reports", "tests/test_issue_reports.py",
     "accord persistant, filtrage, GitHub simule, doublons et publication incertaine", False),
    ("energy", "tests/test_energy.py",
     "compteurs attribuables, energie inconnue, facteurs RTE dates et perimetres", False),
    ("tool-docs", "tools/check_tool_docs.py",
     "tous les exemples JSON et liens source compares aux contrats MCP", False),
    ("terminal", "tests/test_terminal.py",
     "tableau Ratatui optionnel, lecture seule, traces datees et isolation", False),
    ("terminal-catalog", "tests/test_terminal_catalog.py",
     "historique complet, pagination, caches, ressources et preuves locales", False),
    ("terminal-workspace", "tests/test_terminal_workspace.py",
     "dossiers, historique, reprise, groupes, sessions, filtres et presentation", False),
    # `protocol` appelle romeo_status a travers le protocole : la poignee de
    # main est hors ligne, l'appel d'outil ne l'est pas. Le classer hors ligne
    # rendait un checkout neuf rouge pour une raison qui n'est pas un defaut.
    ("protocol", "tests/smoke_protocol.py",
     "poignee de main MCP en stdio", True),
    # Le corpus est livre avec le projet : aucune collecte reseau necessaire.
    ("corpus", "tools/verify_corpus.py",
     "integrite de la documentation embarquee", False),
    ("ssh", "tests/smoke_ssh.py",
     "transport SSH persistant", True),
    ("live", "tests/smoke_live.py",
     "bout en bout : soumission, suivi, efficacite", True),
    ("repro-live", "tests/smoke_repro_live.py",
     "fiche de reproductibilite d'un petit calcul CPU reel", True),
    ("project-spaces-live", "tests/smoke_project_spaces_live.py",
     "vrai serveur, GPFS et job Slurm : dossier prive et ecritures refusees (ROMEO_TEST_PROJECT)", True),
    ("rtk-install-live", "tests/smoke_rtk_install_live.py",
     "vrais serveur, GitHub et GPFS : installation de RTK au premier besoin dans un HOME de test, retire ensuite", True),
    ("update-chain-live", "tests/smoke_update_chain_live.py",
     "vrais GitHub, Sigstore et pip : attestations, verrous et installation", True),
    ("workloads-live", "tests/smoke_workloads_live.py",
     "jobs defaillants, tableaux, telemetrie", True),
]


def executer(chemin: str, live: bool = False) -> tuple[int, float]:
    """Execute une suite et rend son code de sortie et sa duree."""
    debut = time.monotonic()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "ROMEO_UPDATE_CHECK": "0"}
    if not live:
        env.update(ROMEO_ACCOUNT="test-project", ROMEO_HOST="invalid-offline-host", ROMEO_QOS="normal",
                   ROMEO_TOOL_PROFILE="full")
    # `PYTHONIOENCODING` : les suites impriment des accents, et la console
    # Windows par defaut ne les encode pas.
    with tempfile.TemporaryDirectory(prefix='romeo-test-state-') as state:
        if not live:
            env['ROMEO_CONCURRENCY_ROOT'] = str(Path(state) / 'concurrency')
        proc = subprocess.run(
            [sys.executable, chemin],
            cwd=str(RACINE),
            env=env,
        )
    return proc.returncode, time.monotonic() - debut


def main() -> int:
    parseur = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parseur.add_argument("--live", action="store_true",
                         help="inclure les suites qui parlent au cluster")
    parseur.add_argument("--only", default="",
                         help="ne lancer qu'une suite : {}".format(
                             ", ".join(cle for cle, *_ in SUITES)))
    args = parseur.parse_args()

    if args.only:
        choisies = [s for s in SUITES if s[0] == args.only]
        if not choisies:
            raise SystemExit("suite inconnue : {}. Valeurs : {}".format(
                args.only, ", ".join(cle for cle, *_ in SUITES)))
    else:
        # Les suites qui parlent au cluster soumettent de vrais jobs : elles ne
        # tournent que sur demande explicite.
        choisies = [s for s in SUITES if args.live or not s[3]]

    print("=" * 68)
    print("Suites a executer : {}".format(", ".join(c for c, *_ in choisies)))
    if not args.live and not args.only:
        print("(suites cluster ignorees ; ajoute --live pour les inclure)")
    print("=" * 68)

    resultats = []
    for cle, chemin, description, live in choisies:
        print("\n>>> {} : {}".format(cle, description))
        print("-" * 68)
        if not (RACINE / chemin).exists():
            print("  ABSENTE : {}".format(chemin))
            resultats.append((cle, 2, 0.0))
            continue
        code, duree = executer(chemin, live)
        resultats.append((cle, code, duree))

    print()
    print("=" * 68)
    print("BILAN")
    print("=" * 68)
    for cle, code, duree in resultats:
        etat = "OK" if code == 0 else "ECHEC (code {})".format(code)
        print("  {:<16} {:<18} {:.1f} s".format(cle, etat, duree))

    echecs = [cle for cle, code, _ in resultats if code != 0]
    print()
    if echecs:
        print("{} suite(s) en echec : {}".format(len(echecs), ", ".join(echecs)))
        return 1
    print("Toutes les suites passent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
