# Tests de pannes : résultats du 23 décembre 2026

Un ou deux services sont tués au milieu de vrais traitements, puis relancés. Rien n'est relancé à la main dans Theia.

- **Machine** : un ancien serveur de développement (Xeon W3550, 4 cœurs, 12 Go), pile jetable complète sur ce seul serveur.
- **Charge** : 4 vidéos de 45 s en 1080p déposées ensemble ; index, vignette, proxy, puis un workflow transcodage → empreinte →
  changement de conteneur. La panne arrive quand les 4 workflows sont lancés. Un cinquième média est déposé **pendant** la panne.
- **Réussi** : tous les proxys et workflows terminés, et tous les médias retrouvés par la recherche.

| Panne | Médias finis | Durée totale | Dépôt pendant la panne |
|---|---|---|---|
| aucune (témoin) | 4 / 4 | 99 s | — |
| Redis, 30 s | 5 / 5 | 265 s | accepté |
| MinIO, 40 s | 4 / 4 | 158 s | refusé |
| PostgreSQL, 30 s | 4 / 4 | 113 s | refusé |
| Transcoder, 5 s | 5 / 5 | 258 s | accepté |
| Lanceur FFmpeg, 5 s | 5 / 5 | 153 s | accepté |
| Moteur de workflows, 10 s | 5 / 5 | 133 s | accepté |
| Worker entier, 40 s | 5 / 5 | 244 s | accepté |
| Réseau du worker, 45 s | 5 / 5 | 236 s | accepté |
| Elasticsearch, 40 s | 5 / 5 | 155 s | accepté |
| API, 20 s | 4 / 4 | 107 s | refusé |
| Indexer, 15 s | 5 / 5 | 139 s | accepté |
| Search-sync, 20 s | 5 / 5 | 139 s | accepté |
| Ingest, 10 s | 5 / 5 | 145 s | accepté |
| **API et ingest**, 20 s | 4 / 4 | 115 s | refusé |
| **Elasticsearch et search-sync**, 30 s | 5 / 5 | 158 s | accepté |
| **Redis et PostgreSQL**, 30 s | 4 / 4 | 243 s | refusé |
| **MinIO et transcoder**, 30 s | 4 / 4 | 254 s | refusé |
| **Moteur de workflows et lanceur FFmpeg**, 15 s | 5 / 5 | 162 s | accepté |

Un dépôt refusé l'est tout de suite, avec une erreur : le fichier est à redéposer. Les durées avec cinq médias comptent le
cinquième, déposé plus tard. Celles d'environ 250 s viennent de tâches interrompues, reprises au bout de 3 minutes.

**Enregistrement SRT** (émetteur de 50 s qui se reconnecte seul) : la partie reçue avant la panne est gardée et l'enregistrement
reprend dans un second fichier. Ingest tué 10 s : 22 s puis 11 s ; API et ingest tués 20 s : 12 s puis 13 s. Ce qui est émis pendant
la panne et la reconnexion est perdu.

## Avant les corrections (version `efa1221`)

| Panne | Médias finis | Cause |
|---|---|---|
| Redis, 30 s | 0 / 4 | tous les essais d'un travail étaient faits en quelques secondes, pendant la panne |
| MinIO, 40 s | 0 / 4 | idem |
| MinIO figé, 60 s | 4 / 4 | — |
| PostgreSQL, 30 s | essai interrompu | 3 proxys sur 4 abandonnés, repris seulement 30 min plus tard |

Les autres pannes n'ont pas été mesurées sur cette version.

## Limites de ces essais

- Un essai par panne (deux pour Redis et MinIO), coupures de moins d'une minute, services relancés par le banc.
- Services uniques sur une seule machine : la perte du manager Swarm, qui arrête Theia, et la bascule vers la réplique de
  PostgreSQL ne sont pas couvertes ici.
- MinIO figé n'a pas été rejoué dans cette série après les corrections.

## Rejouer

Les images à tester doivent déjà être construites (`mam-runtime:TAG`, `mam-media:TAG`). À lancer sur une machine de traitement :

```bash
PANNES_TAG=TAG python3 scripts/pannes/pannes.py --out /tmp/pannes                    # tout, environ une heure
PANNES_TAG=TAG python3 scripts/pannes/pannes.py --out /tmp/pannes --only redis,minio
```
