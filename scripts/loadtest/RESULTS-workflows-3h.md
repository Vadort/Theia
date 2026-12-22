# Test de charge de 3 h avec workflows (2026-12-22, version `4ecc29d`)

Même cluster et même méthode que [le test de 2 h](RESULTS-workflows-2h.md), avec deux fois plus d'utilisateurs.
Données de test isolées puis supprimées ; médias existants vérifiés intacts.

## Scénario

| Paramètre | Valeur |
|---|---|
| Utilisateurs | 200 : 160 qui consultent, 40 qui travaillent (métadonnées, champs, subclips, sous-dossiers) |
| Workflows | 25 jobs simultanés (31 briques, Whisper sur GPU, sous-workflows, un tiers sur des subclips) |
| Médias / dossiers / ingests | 120 médias, 30 dossiers, 2 ingests SRT continus |
| Durée | montée 10 min, palier 2 h 40, descente 10 min, puis fin des jobs |

```bash
scripts/loadtest/swarm.sh --confirm-swarm mam --base https://theia.av --cacert secrets/tls/ca.pem \
  --users 160 --workers 40 --folders 30 --media 120 --ingests 2 --workflows 25 --think 3,15 \
  --ramp 600 --steady 9600 --down 600 --budget-gb 80 --min-free-gb 10
```

## Résultats

| | 2 h (`a6806ef`), 100 utilisateurs | 3 h (`4ecc29d`), 200 utilisateurs |
|---|---|---|
| Jobs de workflow lancés par le test | 145, tous réussis | **202, tous réussis** |
| Durée d'un job | p50 22 min, p95 32 min | p50 22 min, p95 39 min |
| API au palier | p50 20,6 ms, p95 34 ms, p99 45 ms ; 13 req/s | p50 23 ms, p95 63 ms, p99 186 ms ; 26 req/s |
| Erreurs HTTP | 0,15 % | 0,11 % (300 sur 263 958) |
| Médias déposés | 80 | 120, tous indexés, avec vignette et proxy (GPU) |
| Enregistrements SRT | — | 12 de 30 min au plus, tous terminés, proxy en direct réutilisé |
| Redémarrages de conteneurs | aucun | aucun |
| Worker (4 CPU) | charge jusqu'à 39 | charge jusqu'à 38 ; 5,6 Go de mémoire libre au minimum |
| Manager | — | charge jusqu'à 5,7 ; 2,4 Go de mémoire libre au minimum |
| Nettoyage | aucun reste | aucun reste (stockage objet identique à l'octet près) |

Erreurs HTTP : 295 « 404 introuvable » (action sur un média ou un subclip qui vient d'être supprimé) et 4 « 409 » (même
subclip créé deux fois), attendues ; **1 « 502 »**, qui ne l'est pas.

## Défauts trouvés et corrigés

| Constat | Cause | Correctif |
|---|---|---|
| Une création de subclip perdue (502) | l'API fermait ses connexions inactives après 5 s, Traefik les réutilise jusqu'à 90 s | connexions gardées 120 s par l'API |
| Interblocage PostgreSQL à la suppression d'un média dont la vignette est en cours (1 fois) | la suppression verrouillait les dérivés puis la fiche, le traitement l'inverse | la fiche est verrouillée d'abord. Reproduit sur une base jetable : 34 interblocages sur 37 essais avant, dont 33 où la suppression échouait ; 0 sur 1 282 après |
| Fausses alertes du transcoder (7 messages, dont « PostgreSQL injoignable ») | média supprimé pendant son traitement compté comme un échec | tâche ignorée sans erreur ni nouvel essai |
| Transcoder à sa limite de mémoire (1 Go, cache compris), 740 Mo gardés au repos | mémoire libérée mais non rendue au système par glibc ; ingest dans le même cas (550 Mo) | réglages `MALLOC_*` dans l'image, limite portée à 1,5 Go |
| `workflow` et `script-proxy` tués à chaque mise à jour (code 137) | signal d'arrêt ignoré | arrêt propre : l'étape en cours a 25 s pour finir |

## Lecture

- L'API supporte 200 utilisateurs avec de la marge ; les pages les plus lentes sont les dossiers (p95 238 ms, 2 300
  sous-dossiers créés pendant le test).
- Le débit des workflows reste borné par les 4 CPU du worker.
- Les effets des réglages de mémoire se mesurent sur un nouveau test long.
