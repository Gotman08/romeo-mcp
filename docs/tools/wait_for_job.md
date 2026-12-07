# `wait_for_job`

[Accueil](../../README.md) › [Documentation](../README.md) › [Tools](../Tools.md) › `wait_for_job`

_Attendre brièvement la fin d’un job._

**Profils :** `full`, `expert`.

**Effet :** Lecture distante par SSH, sans soumission de nouveau job ni modification de fichiers.

**Dans cette fiche :** [Utilisation](#utilisation) · [Paramètres](#paramètres) · [Exemple](#exemple) · [Résultat](#résultat) · [Prérequis et limites](#prérequis-et-limites) · [Voir aussi](#voir-aussi)

## Utilisation

Sonde l’état d’un calcul court jusqu’à un état terminal ou jusqu’à l’expiration du délai de l’appel.

## Paramètres

| Paramètre | Type | Obligatoire | Défaut | Explication |
|---|---|---|---|---|
| `job_id` | `str` | Oui | — | Identifiant du job Slurm à consulter ou à modifier. |
| `timeout_seconds` | `int` | Non | `120` | Durée maximale de l’appel, en secondes ; voir les limites de cet outil. |
| `poll_seconds` | `int` | Non | `30` | Premier intervalle entre consultations d’état, en secondes ; il s’allonge ensuite. |

Les paramètres facultatifs peuvent être omis. `null` n’est accepté que pour les types indiquant `None`.

## Exemple

Arguments JSON à transmettre à `wait_for_job` depuis votre client MCP :

```json
{
  "job_id": "123456",
  "timeout_seconds": 120,
  "poll_seconds": 30
}
```

Les identifiants, chemins et valeurs en majuscules sont illustratifs : utiliser ceux de votre configuration et des réponses précédentes.

## Résultat

Le dernier état observé, la durée d’attente et l’indication de délai atteint si le job n’est pas encore terminé.

Vérifier `ok` dans la réponse ; en cas d’échec, lire `error` avant de poursuivre.

## Prérequis et limites

Le délai effectif est borné entre 10 et 600 secondes. Le premier intervalle est borné entre 30 et 120 secondes, puis multiplié par 1,5 à chaque lecture jusqu’à 120 secondes ; une dernière lecture a lieu à l’échéance. Attendre dix minutes coûte ainsi huit lectures Slurm, contre 120 avec l’ancien intervalle minimal de 5 secondes. La première lecture peut reprendre une observation de `job_status` de moins de 20 secondes ; les suivantes, dont celle de l’échéance, interrogent toujours Slurm. Pour un calcul long, consulter job_status quelques minutes plus tard.

Si le client fournit un jeton de progression, une notification `notifications/progress` est émise après chaque lecture qui trouve le job encore actif : temps écoulé en secondes sur le délai effectif, et état observé. Sans jeton, rien n’est émis et le résultat est le même.

## Voir aussi

[`job_status`](job_status.md) · [`job_log_tail`](job_log_tail.md)

[Code de l’outil](../../romeo_mcp/outils_calcul.py#L581) · [Configuration](../configuration.md) · [Retour au catalogue Tools](../Tools.md)

---

[↑ Haut de page](#wait_for_job) · [Préparation et gestion des jobs](../Tools.md#préparation-et-gestion-des-jobs) · [Accueil](../../README.md) · [Documentation](../README.md) · [Catalogue Tools](../Tools.md)
