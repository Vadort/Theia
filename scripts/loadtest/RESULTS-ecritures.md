# Test de charge avec écritures — 50 lecteurs + 20 utilisateurs qui travaillent, 40 min (2026-12-19 et 2026-12-20)

Trois passages : 1 dossier (deux fois, avant et après le correctif Valkey), puis 15 dossiers avec recherches par métadonnées.

Cluster Swarm de production (`scripts/loadtest/swarm.sh`), par Traefik en HTTPS : manager « fedora » (portable,
API, PostgreSQL 18, Valkey 9, MinIO, Elasticsearch) et worker (FFmpeg avec NVENC, ingest SRT). Générateur de
charge sur le manager. Données de test isolées (dossier `LOADTEST`, comptes `loadtest-*`), supprimées et vérifiées
à la fin : médias, fichiers et comptes préexistants intacts à chaque passage.

## Scénario

- **50 lecteurs** : liste, recherche, filtres, fiche, lecture (vignette, proxy par plages), dossiers, jobs, ingest.
- **20 utilisateurs qui travaillent** (`--workers 20`, nouveau) : création de sous-dossiers (jusqu'à 3 niveaux),
  création et suppression de subclips, écriture de métadonnées personnalisées, recherches, fiches, arborescence.
  Chaque création de dossier change la version des droits : le cache des droits de tous les comptes est recalculé.
- **60 médias** de test (30 s, 1280×720) déposés pendant la montée : indexation, vignette, proxy NVENC.
- **2 ingests SRT** (3 Mbit/s) pendant 30 min.
- Montée 2 min, palier 36 min, arrêt 2 min ; réflexion 1 à 3 s entre deux actions.

## Résultats (palier)

| | 1er passage (`d0ce85d`) | 2e passage (`d39f432`, correctif Valkey) |
|---|---|---|
| Actions / débit | 86 301 / 40,0 req/s | 86 197 / 39,9 req/s |
| Latence p50 / p95 / p99 | 27 / 101 / 201 ms | 28 / 112 / 207 ms |
| Erreurs | 6 (0,01 %) : subclips en double (409) | 3 (0,00 %) : subclips en double (409) |
| Écritures | 1 193 sous-dossiers, 3 900 subclips créés, 1 230 supprimés, 3 970 métadonnées | 1 296 sous-dossiers, ordres de grandeur identiques |
| Médias : dépôt → proxy (médiane / max) | 55 s / 80 s | 54 s / 81 s |
| Ingest SRT | 2 × 30 min terminés, proxy prêt | 2 × 30 min terminés, proxy prêt |
| Mémoire de Valkey | **pleine (256 Mo)** en fin de test | **2,2 à 3,2 Mo** pendant tout le test |
| Avertissements des services | 22 | 0 |

Ressources (1er passage) : API 2 répliques à ~41 % CPU chacune (p95 ~78 %), PostgreSQL 19 %, Traefik 13 %,
Elasticsearch 10 % ; mémoire disponible du manager au plus bas 3,4 Go.

Les 409 viennent du tirage au hasard d'un segment déjà enregistré : refus normal, pas une panne.

## Incident du 1er passage et correctif

Le cache des droits rangeait une entrée par **version** des droits et par compte (`mam:rights:{version}:{compte}`,
1 h). Chaque création de dossier changeant la version, 1 259 créations ont laissé 9 706 entrées mortes : les
256 Mo de Valkey (politique `noeviction`) étaient pleins à la fin du test, et Valkey refusait aussi les écritures
des files de tâches, des battements de cœur et de la synchronisation de la recherche, jusqu'à la suppression des
entrées du cache (environ 1 h 15).

Correctif `d39f432` : **une entrée par compte** (`mam:rights:{compte}`, version dans la valeur, réécrite à chaque
recalcul, 15 min, 1 Mo au plus). Mémoire bornée par le nombre de comptes ; 2e passage : 10 entrées au plus,
Valkey sous 3,2 Mo. Test : `tests/test_rights_cache.py::test_valkey_memory_is_bounded_one_entry_per_account`.

## 3e passage : 15 dossiers et recherches par métadonnées (2026-12-20, `8b22aa5`)

Même scénario, avec `--folders 15` : « LOADTEST » et 14 rubriques (Actualités, Sport, Météo…), les 60 médias
répartis entre elles, chacun décrit à son dépôt (émission, journaliste, lieu, 3 mots-clés, date de tournage,
description). Lecteurs et utilisateurs qui travaillent font des **recherches par métadonnées** : texte libre
dans la description et les champs, filtres mot-clé / émission / journaliste / lieu, `field=programme=…`,
période de tournage, filtres combinés ; les utilisateurs qui travaillent réécrivent aussi ces métadonnées.

| | 2e passage (1 dossier) | 3e passage (15 dossiers, métadonnées) |
|---|---|---|
| Actions / débit | 86 197 / 39,9 req/s | 85 527 / 39,6 req/s |
| Latence p50 / p95 / p99 | 28 / 112 / 207 ms | **24 / 95 / 170 ms** |
| Erreurs | 3 (subclips en double) | 2 (subclips en double) |
| Recherche par métadonnées | — | 7 367 ; p50 24 ms, p95 91 ms ; 98 % avec résultats |
| Écriture des métadonnées descriptives | — | 1 713 ; p50 32 ms, p95 89 ms |
| Médias : dépôt → proxy (médiane / max) | 54 s / 81 s | 54 s / 79 s |
| Valkey (max) / entrées de droits | 3,2 Mo / 10 | 4,3 Mo / 11 |
| Avertissements des services | 0 | 0 |

Les recherches par métadonnées coûtent autant que la recherche par nom (p50 24 contre 26 ms) ; les listes sur 15
dossiers ne ralentissent pas. Écart de latence avec le 2e passage : dans le bruit de mesure (charge identique,
autre mélange d'actions).

## Comparaison avec le test de 40 min précédent

Le test précédent (50 lecteurs, sans écritures, API appelée en direct sur le port 8000) donnait 30,5 req/s, p50 20
ms, p95 39 ms, 0,11 % d'erreur. Le débit suit le nombre d'utilisateurs (serveur non saturé dans les deux cas) ; la
latence un peu plus haute s'explique par 40 % d'utilisateurs en plus, les écritures et le HTTPS par Traefik.

## Relancer

```bash
# Sur le manager du Swarm en service (décision explicite) ; veille bloquée pendant le test
systemd-inhibit --what=sleep:idle:handle-lid-switch --why="test de charge" --mode=block \
  scripts/loadtest/swarm.sh --confirm-swarm mam --profile load --users 50 --workers 20 --folders 15 --media 60 --ingests 2 \
  --ramp 120 --steady 2160 --down 120 --base https://theia.av --cacert secrets/tls/ca.pem --out loadtest-results-swarm-work40
# Pile jetable locale : même option --workers
scripts/loadtest/run.sh --users 3 --workers 5 --media 4 --ingests 0 --ramp 15 --steady 120 --down 10
```
