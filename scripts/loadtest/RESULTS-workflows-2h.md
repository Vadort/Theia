# Test de charge de 2 h avec workflows — avant / après correctifs (2026-12-22)

Cluster de production (pile Swarm « mam ») : manager = portable (API, PostgreSQL, Valkey, MinIO, Elasticsearch,
Traefik), worker = poste 4 CPU + GTX 1050 Ti (transcoder, lanceur FFmpeg, moteur de workflows, ingest). Données de
test isolées (comptes `loadtest-*`, dossier LOADTEST) puis supprimées ; médias existants vérifiés intacts.

## Scénario

| Paramètre | Valeur |
|---|---|
| Utilisateurs | 80 qui consultent (listes, recherches, filtres, fiches, lecture du proxy, dossiers, jobs, ingest) + 20 qui travaillent (subclips, métadonnées, champs, sous-dossiers) |
| Temps de réflexion | 3 à 15 s entre deux actions (`--think 3,15`) |
| Workflows | 25 jobs simultanés d'un workflow de 31 briques (transcodages, contrôle, sonie, incrustation, timecode, Whisper sur GPU…), un tiers sur des subclips, et 2 sous-workflows |
| Médias / dossiers / ingests | 80 médias, 20 dossiers, 2 ingests SRT continus |
| Durée | montée 5 min, palier 1 h 50, descente 5 min, puis 15 min pour finir les jobs |

```bash
scripts/loadtest/swarm.sh --confirm-swarm mam --base https://theia.av --cacert secrets/tls/ca.pem \
  --users 80 --workers 20 --folders 20 --media 80 --ingests 2 --workflows 25 --think 3,15 \
  --ramp 300 --steady 6600 --down 300 --budget-gb 30
```

## Résultats

| | 1er passage (`d733f4c`) | 2e passage, après correctifs (`e8d1ec8`) |
|---|---|---|
| Durée | arrêté à 1 h 47 (garde-fou disque : budget de 15 Go dépassé par les données du test) | 2 h complètes |
| Jobs de workflow | 83 lancés : 50 réussis, **8 en échec**, 25 arrêtés en fin de test | **145 lancés, 145 réussis** |
| Durée d'un job | p50 31 min, p95 53 min | p50 22 min, p95 32 min |
| Transcoder | **tué 2 fois faute de mémoire** (limite 512 Mo) | aucun redémarrage ; pic 799 Mo sur 1 Go |
| Lanceur FFmpeg | **figé 36 min**, puis remplacé par Swarm | aucun blocage ; 71 Mo au plus |
| API (GET, palier) | p50 20,5 ms, p95 33 ms, p99 44 ms ; 13 req/s | p50 20,6 ms, p95 34 ms, p99 45 ms ; 13 req/s (86 000 requêtes) |
| Erreurs HTTP | 0,1 % | 0,15 % |
| Nettoyage | segments de proxy en direct laissés dans MinIO | aucun reste |
| Worker | — | charge jusqu'à 39 (4 CPU), ≥ 6 Go de mémoire libre |

Les erreurs HTTP sont toutes des 404 « asset introuvable » : un utilisateur virtuel agit sur un média que le workflow
de test vient de supprimer (comportement attendu). Les fichiers de travail des workflows de test (1 885) ont été
supprimés par le moteur dans les 10 min suivant la suppression des exécutions.

## Défaut trouvé au 1er passage (effet domino)

1. Transcoder tué par le noyau (cgroup mémoire, 512 Mo) à deux reprises.
2. Ses flux vers le lanceur coupés net ; 18 s plus tard, le lanceur garde son verrou interne (appel Docker sans
   réponse) : plus aucun job lancé ni terminé pendant 36 min (seuls les 2 proxys d'ingest en direct tournaient).
3. Chaque nouvelle requête attendait le verrou sans fin et occupait un fil ; au bout de 33 min, `/health` n'avait plus
   de fil, Swarm a remplacé le lanceur.
4. Pendant ces quelques secondes, 8 jobs ont consommé leurs 3 tentatives d'un coup (« lanceur injoignable »).
5. Un proxy en direct relancé repartait de 0 segment en base : segments déjà publiés orphelins.

## Correctifs (commit `e8d1ec8`)

- Swarm : transcoder 1 Go par défaut (comme en Compose).
- Lanceur : appels Docker courts limités à 30 s, connexion Docker propre à chaque flux de job, verrou attendu 30 s
  au plus (503), `/health` en échec si le verrou est tenu plus de 2 min.
- Transcoder : lanceur injoignable ou 503 = attente sans consommer les tentatives (jobs de workflow, dérivés).
- Proxy en direct : objets supprimés d'après le dossier `live/<id>/` du stockage.

Ensuite (commit `cc1a87b`) : journaux Docker bornés à 3 × 50 Mo par conteneur (aucune rotation auparavant).

## Lecture

L'API et le manager restent loin de leurs limites. Le débit des workflows est borné par le CPU du worker (environ
72 jobs lourds par heure avec ce workflow) : l'essentiel de la durée d'un job est l'attente d'une place FFmpeg. Pour
aller plus vite : un deuxième nœud media, ou plus de cœurs sur le worker. Au-delà de 25 jobs lourds simultanés,
porter `TRANSCODER_MEMORY` à 1,5G.
