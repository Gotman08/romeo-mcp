"""Types annotes des parametres d'outils : schema documente et valeurs enumerees.

Le schema d'entree MCP est derive de ces annotations. La recherche d'outils des
clients indexe les descriptions d'arguments, et les enums aident les modes
`strict`. Les alias historiques restent acceptes : ils figurent dans les enums,
et la casse ou les espaces sont normalises avant validation, comme le faisait
deja `resolve_arch`. Le controle metier reste dans `slurm.plan_job`.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BeforeValidator, Field


def _normalise(value):
    return value.strip().lower() if isinstance(value, str) else value


#: Doit rester egal aux cles de `cluster._ARCH_ALIASES` (verifie par les tests).
ArchName = Literal["x64cpu", "armgpu", "x86_64", "x86", "x64", "cpu",
                   "aarch64", "arm", "gpu", "grace"]
#: Doit rester egal a `templates.FAMILLES_DISTRIBUEES` (verifie par les tests).
DistributedName = Literal["mpi", "openmp", "ddp", "accelerate", "deepspeed", "srun"]

Arch = Annotated[ArchName | None, BeforeValidator(_normalise), Field(description=(
    "Architecture cible : 'x64cpu' (noeuds CPU x86_64) ou 'armgpu' (aarch64 + 4 GPU H100). "
    "Alias acceptes : x86_64, x86, x64, cpu ; aarch64, arm, gpu, grace. Omettre pour la deduire "
    "(armgpu si des GPU sont demandes, sinon x64cpu avec un avertissement). Le login est en x86_64 : "
    "un binaire ou un environnement construit sur armgpu ne tourne que sur armgpu."))]

SoftwareArch = Annotated[Literal["x64cpu", "armgpu"], BeforeValidator(_normalise), Field(description=(
    "Catalogue Spack a interroger : 'armgpu' (aarch64, noeuds GPU) ou 'x64cpu' (x86_64). "
    "Les catalogues different : chercher dans celui de l'architecture du job."))]

Partition = Annotated[Literal["instant", "short", "long"] | None, Field(description=(
    "Partition explicite : instant (1 h), short (1 jour), long (30 jours). A omettre : "
    "elle est deduite de time_limit, et la plus courte qui convient demarre plus vite."))]

TimeLimit = Annotated[str, Field(description=(
    "Duree maximale du job : '30m', '2h', '1d', '1:30:00', '2-00:00:00' ou un entier de minutes. "
    "La partition en est deduite (instant <= 1 h, short <= 1 jour, long <= 30 jours)."))]

MemGb = Annotated[int | None, Field(ge=1, description=(
    "Memoire par noeud en Go. Omettre pour une part proportionnelle aux coeurs demandes ; "
    "ajuster ensuite avec job_efficiency apres un premier run."))]

Distributed = Annotated[DistributedName | None, BeforeValidator(_normalise), Field(description=(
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

OmpPlaces = Annotated[Literal["cores", "threads", "sockets"], Field(description=(
    "Valeur de OMP_PLACES pour les fils OpenMP."))]

OmpProcBind = Annotated[Literal["false", "true", "master", "close", "spread"], Field(description=(
    "Valeur de OMP_PROC_BIND pour les fils OpenMP."))]

MpiEnvironment = Annotated[dict | None, Field(description=(
    "Verification demandee du fournisseur MPI et de l'executable sur le noeud alloue "
    "(ELF, libmpi, hash Spack). Voir docs/checkpoints.md ; incompatible avec container."))]
