# Test de charge de 5 h avec workflows, longs médias et ingests (2026-12-24, version `4e43489`)

Même cluster et même méthode que [le test de 3 h](RESULTS-workflows-3h.md). Données de test isolées puis supprimées ;
les 29 médias existants vérifiés intacts, stockage objet identique à l'octet près.

## Scénario

| Paramètre | Valeur |
|---|---|
| Utilisateurs | 200 : 160 qui consultent, 40 qui travaillent (métadonnées, champs, subclips, sous-dossiers) |
| Workflows | 12 jobs simultanés (31 briques, Whisper, sous-workflows, un tiers sur des subclips) |
| Médias | 158 déposés sur 2 h 30, dont 8 de 30 min ; 30 dossiers |
| Ingest | 2 sources SRT continues, enregistrements de 30 min |
| Durée | montée 10 min, palier 4 h 10, descente 5 min, puis fin des jobs |

```bash
scripts/loadtest/swarm.sh --confirm-swarm mam --base https://theia.av --cacert secrets/tls/ca.pem \
  --users 160 --workers 40 --folders 30 --media 158 --media-seconds 30 --long-media 8 --upload-span 9000 \
  --ingests 2 --ingest-ports 9001,9002 --workflows 12 --wf-whisper on --wf-subclips 0.33 --wf-drain 1200 \
  --ramp 600 --steady 15000 --down 300
```

## Résultats

| | Mesure |
|---|---|
| Workflows | **123 lancés, 123 réussis** ; 2 091 travaux de briques, aucun échec, aucune reprise |
| Médias | 158 sur 158 indexés, avec vignette et proxy (GPU) |
| Enregistrements SRT | 18 sur 18 terminés, proxy en direct réutilisé, aucune reconnexion |
| API au palier | 388 205 requêtes, 26 par seconde ; p50 23 ms, p95 86 ms, p99 232 ms |
| Erreurs 5xx ou réseau | **aucune** |
| Réponses 404 et 409 | 0,48 %, dues au simulateur (voir plus bas) |
| Journaux | environ 1 million de lignes, aucune erreur ni alerte d'un service de Theia |
| Mémoire disponible au minimum | manager 4,5 Go, worker 4,4 Go |

Durée d'un job de workflow complet :

| Média | Jobs | Médiane | Maximum |
|---|---|---|---|
| 30 s | 78 | 7 min 29 | 1 h 49 |
| Subclip | 37 | 8 min 59 | 1 h 42 |
| 30 min | 8 | 1 h 34 | 2 h 46 |

Pics de mémoire : MinIO 920 Mio (60 % de 1,5 Go), Elasticsearch 828 Mio (32 %), transcoder 872 Mio (57 %), API 668 Mio
(33 %), conteneur FFmpeg 363 Mio (35 %). MinIO ne grossit pas avec le temps : 873 Mio après une heure, 920 au plus.

## Lecture

- **Les médias courts attendent derrière les longs.** Le worker traite 4 travaux à la fois, le job le plus ancien d'abord.
  Tant que des médias de 30 min occupent les places, un travail de quelques secondes a attendu jusqu'à 1 h 12. Une fois les
  longs médias finis, l'attente médiane retombe à 3 s.
- **Trois pages ralentissent avec le nombre de dossiers.** Le test a créé 3 427 sous-dossiers, un toutes les 4 à 5 s, et chaque
  création fait recalculer les droits. Médianes de la première à la dernière heure : dossiers 26 → 239 ms, jobs 32 → 104 ms,
  ingest 32 → 133 ms. La fiche d'un média reste à 15 ms.
  **Corrigé après le test** : droits repris du dossier parent au lieu d'être recalculés pour chacun, liste des dossiers
  envoyée à PostgreSQL en un seul paramètre, réponse de `/folders` écrite directement. Mesuré à part (3 501 dossiers,
  PostgreSQL jetable, sans autre charge), juste après un changement de dossier, puis sans changement :

  | Page | Avant | Après |
  |---|---|---|
  | Dossiers | 306 / 211 ms | 86 / 58 ms |
  | Jobs | 157 / 65 ms | 58 / 30 ms |
  | Ingest | 185 / 90 ms | 62 / 34 ms |
  | Médias (recherche dans PostgreSQL) | 161 / 65 ms | 58 / 29 ms |

- **Les 404 venaient du simulateur** : chaque workflow supprime son média à la fin, et les utilisateurs virtuels le
  redemandaient ensuite. Corrigé : un média introuvable est oublié.
- Pendant le test (00:36 à 00:40), 95 anciennes images Docker ont été supprimées du worker, ce qui a pu ralentir quelques jobs.
