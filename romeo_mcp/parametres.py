"""Types annotes des parametres d'outils : descriptions et valeurs publiees.

Le schema d'entree MCP est derive de ces annotations. Les enums ne figurent que
dans le schema publie : a l'execution, chaque parametre reste une chaine libre
et le controle reste dans `slurm.plan_job`, `cluster.resolve_arch` et
`romeo_software`, dont les refus nomment la valeur recue et les valeurs
admises. Une validation par `Literal` serait reduite par `profiles` a
« N erreur(s) d'arguments », sans nom de parametre, et refuserait la chaine
vide que ces controles traitent comme une omission.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

#: Noms canoniques ; les alias de `cluster._ARCH_ALIASES` restent acceptes.
ARCHS = ("x64cpu", "armgpu")
#: Doit rester egal aux cles de `cluster.PARTITIONS` (verifie par les tests).
PARTITIONS = ("instant", "short", "long")
#: Doit rester egal a `templates.FAMILLES_DISTRIBUEES` (verifie par les tests).
DISTRIBUTED = ("mpi", "openmp", "ddp", "accelerate", "deepspeed", "srun")
#: Doivent rester egaux a `slurm.OMP_PLACES` et `slurm.OMP_PROC_BIND` (idem).
OMP_PLACES = ("cores", "threads", "sockets")
OMP_PROC_BIND = ("false", "true", "master", "close", "spread")


def _parmi(valeurs: tuple[str, ...]):
    """Chaine libre a l'execution, enum dans le schema publie."""
    return Annotated[str, Field(json_schema_extra={"enum": list(valeurs)})]


Arch = Annotated[_parmi(ARCHS) | None, Field(description=(
    "Architecture cible : 'x64cpu' (noeuds CPU x86_64) ou 'armgpu' (aarch64 + 4 GPU H100). "
    "Omettre pour la deduire (armgpu si des GPU sont demandes, sinon x64cpu avec un avertissement). "
    "Le login est en x86_64 : un binaire ou un environnement construit sur armgpu ne tourne que sur armgpu."))]

SoftwareArch = Annotated[_parmi(ARCHS), Field(description=(
    "Catalogue Spack a interroger : 'armgpu' (aarch64, noeuds GPU) ou 'x64cpu' (x86_64). "
    "Les catalogues different : chercher dans celui de l'architecture du job."))]

Partition = Annotated[_parmi(PARTITIONS) | None, Field(description=(
    "Partition explicite : instant (1 h), short (1 jour), long (30 jours). A omettre : "
    "elle est deduite de time_limit, et la plus courte qui convient demarre plus vite."))]

TimeLimit = Annotated[str, Field(description=(
    "Duree maximale du job, en chaine : '30m', '2h', '1d', '1:30:00', '2-00:00:00', ou des minutes ('90'). "
    "La partition en est deduite (instant <= 1 h, short <= 1 jour, long <= 30 jours)."))]

MemGb = Annotated[int | None, Field(description=(
    "Memoire par noeud en Go (au moins 1). Omettre pour une part proportionnelle aux coeurs "
    "demandes ; ajuster ensuite avec job_efficiency apres un premier run."))]

Distributed = Annotated[_parmi(DISTRIBUTED) | None, Field(description=(
    "Lancement parallele. 'mpi' : prefixe srun, nodes x ntasks_per_node rangs (cpus_per_task pour "
    "l'hybride) ; 'openmp' : 1 noeud, 1 tache, cpus_per_task fils ; 'ddp', 'accelerate', "
    "'deepspeed', 'srun' : lanceurs PyTorch multi-GPU (exigent gpus_per_node >= 1). "
    "Omettre pour une commande sequentielle."))]

Modules = Annotated[list[str] | None, Field(description=(
    "Environment Modules a charger (module load), par exemple 'cuda/12.6'. Pour la plupart des "
    "logiciels, preferer spack_packages."))]

SpackPackages = Annotated[list[str] | None, Field(description=(
    "Specifications Spack chargees apres l'environnement de l'architecture (voie officielle ROMEO). "
    "Les trouver avec romeo_software sur la meme architecture ; preferer la forme /hash."))]

CpuBind = Annotated[str | None, Field(description=(
    "Affinite CPU passee a srun --cpu-bind : cores, threads, sockets, ldoms, rank, none, "
    "map_cpu:0,1,... ou mask_cpu:0x...; prefixe 'verbose,' ou 'quiet,' facultatif."))]

GpuBind = Annotated[str | None, Field(description=(
    "Affinite GPU passee a srun --gpu-bind : closest, none, single:N, map_gpu:0,1,... ou "
    "mask_gpu:0x... Exige des GPU alloues."))]

OmpPlaces = Annotated[_parmi(OMP_PLACES), Field(description=(
    "Valeur de OMP_PLACES pour les fils OpenMP."))]

OmpProcBind = Annotated[_parmi(OMP_PROC_BIND), Field(description=(
    "Valeur de OMP_PROC_BIND pour les fils OpenMP."))]

MpiEnvironment = Annotated[dict | None, Field(description=(
    "Verification demandee du fournisseur MPI et de l'executable sur le noeud alloue "
    "(ELF, libmpi, hash Spack). Voir docs/checkpoints.md ; incompatible avec container."))]
