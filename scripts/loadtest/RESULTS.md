# Test de charge — 50 utilisateurs, 20 médias, 2 ingest SRT (2026-12-02)

Test exécuté **contre le serveur de production 192.168.1.82** (décision explicite de l'exploitant, données de test
isolées puis supprimées), avec `scripts/loadtest/prod.sh`. La charge est générée depuis un poste du réseau local :
le serveur ne porte que la charge réelle. Rien n'a été déployé ni modifié dans la configuration du serveur.

Les sections **Mesures** ne contiennent que des valeurs relevées ; les **Hypothèses** et **Recommandations** sont
signalées comme telles et ne sont pas des résultats mesurés.

## Configuration

| | Serveur testé (192.168.1.82) | Générateur de charge (poste local) |
|---|---|---|
| Machine | VM Hyper-V, **6 vCPU** (hôte Intel i7-8700), **9,6 Go** de RAM, disque virtuel 65 Go (14 Go libres au départ) | Intel i7-9700F 8 cœurs, 31 Go, NVMe |
| Système | Ubuntu 24.04.4, Docker 29.1.3 | CachyOS, Python 3.14, FFmpeg 9.1 (SRT) |
| Theia | commit `d01b4f4`, pile complète (21 conteneurs : application, supervision, logs) ; API : **un processus uvicorn** ; `FFMPEG_MAX_CONTAINERS=2`, transcodage sur CPU (pas de GPU) | — |
| Réseau | même réseau local (latence ping ≈ 0,7 ms) | |

Charge réelle pendant le test : 1 session utilisateur active dans les 30 minutes précédentes ; 21 médias existants.

## Scénario et paramètres

- **50 utilisateurs virtuels** (10 comptes opérateurs `loadtest-op-NN`, niveau « Modification » sur un dossier
  `LOADTEST` ; 1 compte `loadtest-admin` pour les sources SRT et le suivi). Montée progressive **120 s** (un
  utilisateur toutes les 2,4 s), **palier 360 s**, arrêt progressif **60 s**.
- Chaque utilisateur se connecte puis enchaîne, avec un **temps de réflexion de 1 à 3 s** entre deux actions :
  liste du dossier (22 %), recherche par début de mot (18 %), filtre type/statut/tri (10 %), fiche (18 %),
  schéma des métadonnées (4 %), versions (2 %), **lecture** (12 % : jeton média, vignette, premier Mo du proxy puis
  un saut dans le fichier), dossiers (5 %), jobs (5 %), enregistrements d'ingest (4 %). Aucune action destructrice.
- **20 médias de test** générés par FFmpeg (mire + son, 30 s, 1280×720, ~7 Mo, 135 Mio au total), déposés au fil
  de la montée (un toutes les 6 s) : indexation, vignette et proxy pendant la charge.
- **2 ingest SRT** (ports 9001 et 9002, chiffrés, mire 1280×720 25 i/s à 3 Mbit/s) pendant la montée et le palier
  (480 s), puis arrêt : finalisation, indexation et proxy suivis jusqu'au bout.
- Sécurité : refus si `--confirm-production` ne répète pas l'hôte ; espace mesuré avant le test, **budget 3 Go,
  arrêt si moins de 8 Go libres** (non atteint : 943 Mio consommés au plus) ; nettoyage même après un échec.

## Mesures

### Actions des utilisateurs (palier de 360 s, côté client)

| Action | Nombre | Par s | Erreurs | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| liste | 1 980 | 5,50 | 0 | 24,0 | 122,1 | 194,3 | 343,9 |
| recherche | 1 603 | 4,45 | 0 | 25,3 | 118,7 | 228,0 | 321,4 |
| fiche | 1 534 | 4,26 | 0 | 18,1 | 96,9 | 182,9 | 278,5 |
| lecture : proxy (1er Mo) | 1 018 | 2,83 | **968 (95 %)** | 13,9 | 57,3 | 158,3 | 376,5 |
| lecture : vignette | 1 018 | 2,83 | **968 (95 %)** | 16,9 | 107,3 | 186,5 | 254,2 |
| filtre | 859 | 2,39 | 0 | 22,5 | 123,1 | 237,0 | 382,0 |
| jobs | 473 | 1,31 | 0 | 18,7 | 98,2 | 168,1 | 224,0 |
| dossiers | 429 | 1,19 | 0 | 15,0 | 85,0 | 156,4 | 221,5 |
| enregistrements d'ingest | 398 | 1,11 | 0 | 20,7 | 128,0 | 216,3 | 227,7 |
| métadonnées (schéma) | 375 | 1,04 | 0 | 12,3 | 64,6 | 171,8 | 232,2 |
| versions | 169 | 0,47 | 0 | 19,5 | 105,2 | 140,6 | 224,6 |
| lecture : proxy (saut) | 50 | 0,14 | 0 | 17,1 | 31,9 | 38,1 | 38,1 |
| **Total palier** | **9 919** | **27,6** | 1 936 (19,5 %) | **20,2** | **108,0** | **197,2** | 382,0 |

Toutes les erreurs sont des **404 « vignette / proxy vidéo non disponible (état : absent ou processing) »** sur des
médias de test pas encore traités (voir Anomalies). **Aucune autre erreur**, aucune erreur 5xx, aucun délai dépassé.
Débit stable de 27 à 29 actions/s pendant tout le palier ; p95 par fenêtre de 10 s entre 54 et 139 ms, sans dérive.

### Côté serveur (Prometheus, requêtes GET pendant le test)

| Route | Requêtes | 4xx/5xx | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---:|---:|---:|---:|---:|
| `/assets` (liste, recherche, filtres) | 5 581 | 0 | 23 | 127 | 231 |
| `/assets/{id}` | 5 020 | 0 | 11 | 60 | 158 |
| `/assets/{id}/proxy` | 1 336 | 1 190 | 14 | 50 | 175 |
| `/assets/{id}/thumbnail` | 1 276 | 1 180 | 18 | 95 | 215 |
| `/ingest/recordings` | 646 | 0 | 20 | 98 | 221 |
| `/jobs` | 628 | 0 | 21 | 92 | 201 |
| `/folders` | 542 | 0 | 15 | 79 | 199 |

(Quantiles interpolés dans les tranches de l'histogramme : ordre de grandeur cohérent avec la mesure côté client.)
Requêtes simultanées dans l'API : 5 au maximum.

### Ressources du serveur

| Service | CPU moyen | CPU max | Mémoire max (limite) | Disque écrit |
|---|---:|---:|---:|---:|
| api | 30,6 % | **99,8 %** | 401 Mio (**aucune** : 9,6 Go) | — |
| jobs FFmpeg (2 au plus) | 58,2 % | 108 % | 145 Mio (768 Mio) | 3 Mio |
| ingest | 8,1 % | 109,7 % | 347 Mio (2 Go) | 745 Mio |
| postgres | 9,7 % | 27,9 % | 70 Mio (**aucune**) | 43 Mio |
| elasticsearch | 3,9 % | 25,3 % | 763 Mio (1,5 Go) | 10 Mio |
| minio | 1,1 % | 30,4 % | 373 Mio (**aucune**) | 1 431 Mio |
| transcoder | 2,6 % | 53,6 % | 158 Mio (1 Go) | 1 576 Mio |

- Pourcentages docker : 100 % = un cœur. API : 25 relevés sur 161 au-dessus de 50 %, 2 au-dessus de 90 %, p95 61 %.
- Hôte : charge moyenne (load 1 min) 3,0, max 5,9 pour 6 vCPU ; mémoire disponible 5,7 Gio au minimum.
- Disque : 2,4 Gio écrits en 13,5 min (3,0 Mio/s en moyenne, pointe 54,9 Mio/s), occupation du disque 6 %.
  Espace : **943 Mio consommés au plus** pendant le test.
- Réseau API : 380 Mio reçus / 322 Mio émis ; ingest : 394 Mio reçus (les deux flux SRT).

### PostgreSQL

31,6 transactions validées/s ; 17 connexions au plus, **2 actives au même instant au plus** ; aucune attente de
verrou ; requête active la plus longue relevée : 482 ms ; 100 % des blocs lus en mémoire (3 lectures disque).
17 774 annulations (`xact_rollback`) sur la période.

### Médias de test (temps depuis le dépôt)

| Étape | p50 | p95 | Max |
|---|---:|---:|---:|
| Dépôt (requête) | 245 ms | — | 577 ms |
| Indexé | 2,0 s | 2,8 s | 3,0 s |
| Vignette prête | **498 s** | 507 s | 510 s |
| Proxy prêt | **513 s** | 522 s | 522 s |

Seul le premier média déposé a eu sa vignette et son proxy en 5 s et 17 s. Les 19 suivants n'ont commencé qu'à
t ≈ 505 s, juste après la fin des réceptions SRT, puis ont été traités en ~130 s. 20/20 proxys prêts au final.
Durée d'un job : vignette p50 0,8 s ; proxy p50 19,5 s, p95 28,9 s (CPU).

### Ingest SRT

| Source | Réception | Volume | Débit | Segments du proxy en direct | Fin → média indexé | Fin → proxy prêt | Proxy final |
|---|---:|---:|---:|---:|---:|---:|---|
| LOADTEST SRT 1 | 478,6 s | 186 Mio | 3,26 Mbit/s | 240 | 5,1 s | 162,4 s | réutilisé (`live`) |
| LOADTEST SRT 2 | 478,6 s | 186 Mio | 3,26 Mbit/s | 240 | 10,5 s | 167,5 s | réutilisé (`live`) |

Réception continue, sans erreur ; proxy en direct publié tout au long (488 segments) et lisible ; **proxy définitif
obtenu par réutilisation du proxy en direct** (job `proxy_reuse` de 1,8 s, aucun réencodage). Les ~160 s entre la
fin de réception et le proxy prêt sont de l'attente en file (voir ci-dessous), pas du calcul.

### Journaux

Aucune ligne de niveau avertissement ou erreur dans api, ingest, transcoder, indexer et ffmpeg-launcher pendant le
test (15 983 lignes, toutes de niveau « info »). Les 404 de dérivés non prêts ne sont pas journalisés en erreur.

## Anomalies et symptômes de saturation

1. **Famine de la file FFmpeg pendant les ingest (saturation principale).** Les 2 proxys en direct occupent les
   **2 places FFmpeg** du serveur pendant toute la réception (jobs `live` de 450 s en médiane). Pendant 8 min,
   aucune vignette ni aucun proxy n'a pu démarrer : 19 médias sur 20 ont attendu ~500 s, et les proxys définitifs des
   deux ingest ~160 s après la fin de réception. Côté utilisateurs : 95 % des tentatives de lecture des médias de
   test tombent sur « non disponible » (404).
2. **API à un seul processus** : pointes à 99,8 % d'un cœur sur 6 vCPU disponibles, alors que l'hôte reste à une
   charge moyenne de 3. C'est la ressource la plus proche de la saturation pour la navigation (p95 ≈ 100-130 ms,
   p99 ≈ 200-230 ms à 27,6 actions/s).
3. **Espace disque rendu en différé après suppression** : juste après le nettoyage, ~700 Mio restaient dans la
   corbeille interne de MinIO (`.minio.sys/tmp/.trash`, ~1 100 entrées) ; MinIO l'a purgée seul en moins de
   15 minutes. Le stockage objet comptable, lui, est revenu immédiatement à sa valeur initiale.
4. **Pas de limite mémoire** pour api, postgres, minio et redis (limite = RAM de la VM).
5. Défauts de l'outil de test, corrigés depuis : les relevés SSH survivaient à la fin du script (arrêtés à la main
   ~15 min après) ; le filtre des avertissements ne reconnaissait pas les niveaux en minuscules.

## Hypothèses (non vérifiées par ce test)

- Les 17 774 `xact_rollback` viennent probablement de la fermeture des sessions SQLAlchemy après les requêtes en
  lecture seule (annulation implicite) : sans gravité, mais à confirmer.
- Le journal d'accès d'uvicorn (une ligne par requête, transmise à Loki) consomme probablement une partie du CPU de
  l'API ; non mesuré séparément.
- Avec plusieurs processus API, le débit devrait augmenter à peu près en proportion tant que PostgreSQL reste peu
  sollicité (2 requêtes actives au plus, cache à 100 %) : estimation, non mesurée.
- Les mesures de latence incluent ~0,7 ms de réseau local ; les médias de test sont courts (30 s, 7 Mo) : des
  fichiers longs allongeraient les jobs de proxy en proportion et l'attente en file avec eux.

## Recommandations (classées par impact estimé, puis coût / risque)

| # | Piste | Métrique concernée | Impact estimé | Coût / risque |
|---|---|---|---|---|
| 1 | **Ne pas laisser les proxys en direct prendre toutes les places FFmpeg** : place(s) réservée(s) aux vignettes/proxys courts, ou plafond de jobs `live` (ex. `places − 1`) | vignettes p50 498 s, proxys 513 s, lecture 95 % en 404 pendant les ingest | **Élevé** : vignettes en secondes même pendant les ingest | Moyen : changement dans la file et le lanceur ; tests de concurrence à étendre |
| 2 | **Relever `FFMPEG_MAX_CONTAINERS` de 2 à 3-4** sur ce serveur à 6 vCPU (paramètre existant) | jobs FFmpeg 58 % CPU moyen, hôte à load 3,0/6 | Élevé à court terme (mêmes effets que 1 tant qu'il y a ≤ 2 ingest) | **Faible** : un réglage ; surveiller CPU et mémoire (768 Mio par job) |
| 3 | **Priorité aux finalisations d'ingest et aux vignettes** dans la file `derive` (la file sait déjà prendre une tâche prioritaire) | fin de réception → proxy prêt 162 s pour un job de 1,8 s | Moyen | Faible : marquer ces tâches prioritaires à la mise en file |
| 4 | **Plusieurs processus API** (`uvicorn --workers 2-3`) | CPU api max 99,8 % d'un cœur, p99 ≈ 200 ms | Moyen (marge pour plus d'utilisateurs) | Moyen : métriques Prometheus en mode multiprocessus, mémoire × N (~400 Mio par processus mesurés) |
| 5 | **Limites mémoire** pour api, postgres, minio, redis | aucune limite relevée | Faible en temps normal, protège la VM en cas de dérive | Faible : réglages Compose ; à dimensionner (api 401 Mio, minio 373 Mio, postgres 70 Mio au plus mesurés) |
| 6 | **Suivre l'espace disque** : un ingest à 3,3 Mbit/s écrit ~1,5 Go/h en local puis autant dans le stockage objet ; 14 Go libres ; espace des suppressions rendu en différé par MinIO (≈ 15 min) | 943 Mio consommés en 8 min de double ingest ; ~700 Mio en corbeille juste après suppression | Moyen (risque d'arrêt des ingest) | Faible : alerte d'espace déjà prévue à vérifier ; agrandir le disque si les ingest sont longs |
| 7 | Mesurer le coût du journal d'accès de l'API (hypothèse) | CPU api | Faible à moyen (inconnu) | Faible : test A/B |

Aucune optimisation n'a été appliquée : ce rapport sert à décider.

## Nettoyage et vérifications

- Supprimés par le nettoyage (identifiants notés pendant le test, éléments marqués et créés après le début) :
  2 sources SRT, **22 médias** (20 déposés + 2 issus des ingest, avec originaux, vignettes, proxys et segments du
  proxy en direct), 2 enregistrements d'ingest, 11 comptes et leurs sessions, le dossier `LOADTEST`. Rien d'ignoré.
- Vérifié après coup : aucun compte, source, enregistrement, média, objet, session ni dossier de test restant ;
  **les 21 médias préexistants sont identiques** (identifiant, fichier, taille, dossier) ; aucun objet préexistant
  manquant ; stockage objet **6 414 194 430 → 6 414 194 430 octets** ; aucun nouvel objet hors test.
- Espace libre du serveur : **14 069 944 320 octets avant** ; 13 356 875 776 juste après le nettoyage (corbeille
  MinIO en attente) ; **14 096 551 936 après la purge automatique de MinIO** (≈ 15 min plus tard), soit l'espace
  initial retrouvé (l'écart de +26 Mio vient de l'activité normale du serveur).
- Ce qui reste et ne peut pas être effacé : le **journal d'audit** (connexions des comptes de test, dépôts,
  suppressions, et les événements `loadtest_prepared` / `loadtest_purged`) ; les métriques Prometheus et les
  journaux Loki de la période (rétention normale).
- Effet de bord corrigé : une image `alpine:latest` téléchargée sur le serveur par une commande d'inspection a été
  supprimée ; les relevés SSH restés actifs après le test ont été arrêtés (serveur et poste).
- Avant ce test, une pile jetable locale avait été lancée puis interrompue sur le poste (cible changée) : nettoyage
  vérifié (aucun conteneur, volume, image ni fichier restant ; volumes Theia locaux intacts).

## Relancer

```bash
# Sur un serveur en service (décision explicite) : données isolées, supprimées et vérifiées à la fin
SSH_ASKPASS=<script qui fournit le mot de passe SSH> scripts/loadtest/prod.sh --host 192.168.1.82 --confirm-production 192.168.1.82
# Pile jetable sur un poste local isolé (refuse si une pile Theia y tourne)
scripts/loadtest/run.sh
python3 scripts/loadtest/report.py <dossier de résultats>      # synthèse chiffrée
```

## Suites données (commit suivant, non déployé)

| Recommandation | Appliqué | Détail |
|---|---|---|
| 1. Les proxys en direct ne prennent plus toutes les places | **oui** | file dédiée `derive-live` ; quota `limite − 1` dans le pool Redis (`FFMPEG_LIVE_MAX` pour le réduire) ; servie en premier dans ce quota |
| 2. `FFMPEG_MAX_CONTAINERS` 2 → 4 | **oui** (défaut) | Compose, Swarm, `.env.example`, `install.sh` ; un `.env` existant (serveur : 2) garde sa valeur : à changer au déploiement |
| 3. Priorité aux tâches courtes | **oui** | vignettes et proxy réutilisé d'un ingest en tête de la file `derive` |
| 4. Plusieurs processus API | **oui** | `API_WORKERS` (2), métriques Prometheus agrégées entre processus |
| 5. Limites mémoire | **oui** | api 1 Go, postgres 512 Mo, minio 768 Mo, redis 384 Mo (réglables) ; Swarm : api 1 Go / 2 CPU, minio 768 Mo |
| 6. Espace disque | **oui** | alerte `MamHostDiskFullSoon` : disque plein dans moins de 4 h au rythme des 30 dernières minutes |
| 7. Journal d'accès de l'API | non | hypothèse non mesurée : à mesurer (A/B) avant d'y toucher |
| Profil SQL de `/assets` | non | p95 127 ms côté serveur ; à profiler (`scripts/bench/sql_profile.py`) avant tout changement |

Vérifié : tests unitaires et d'intégration (quota, priorités, vignettes servies pendant deux proxys en direct longs,
agrégation des métriques entre deux processus, fichiers de déploiement), configuration Compose valide.
**Non mesuré** : l'effet réel sur le serveur. Il faut déployer puis relancer `prod.sh` dans les mêmes conditions
pour obtenir les chiffres avant/après ; aucune amélioration n'est annoncée comme mesurée d'ici là.

## Après optimisation — mesure du 2026-12-02, mêmes conditions (commit `4b195d4` déployé)

Même scénario (50 utilisateurs, 20 médias, 2 ingest SRT, montée 120 s, palier 360 s, arrêt 60 s), même serveur,
même générateur. Configuration déployée : `FFMPEG_MAX_CONTAINERS=4`, quota des proxys en direct, priorités, API à
2 processus, limites mémoire. **Valeurs mesurées.**

| Mesure | Avant | Après |
|---|---:|---:|
| Actions/s (palier) | 27,6 | **30,3** |
| Erreurs (palier) | 19,5 % (1 936, toutes « non disponible ») | **0,02 %** (2) |
| Latence p50 / p95 / p99 (palier, client) | 20,2 / 108,0 / 197,2 ms | **19,8 / 75,2 / 128,0 ms** |
| Latence max (palier) | 382 ms | **237 ms** |
| Vignette prête après le dépôt (p50 / max) | 498 s / 510 s | **3,5 s / 4,9 s** |
| Proxy prêt après le dépôt (p50 / max) | 513 s / 522 s | **13,2 s / 15,1 s** |
| Fin de réception SRT → proxy final prêt | 162 / 168 s | **31 / 31 s** |
| Proxy final des ingest | réutilisé (`live`) | réutilisé (`live`), sans réencodage |
| Jobs FFmpeg simultanés (max relevé) | 2 | 4 |
| CPU de l'API (moyen / max, 100 % = un cœur) | 30,6 % / 99,8 % (1 processus) | 40,7 % / 86,6 % (2 processus) |
| Charge de l'hôte (moyenne / max, 6 vCPU) | 3,0 / 5,9 | 3,9 / 8,8 |
| Mémoire max (limite) : api / minio / postgres / redis | 401 Mio / 373 Mio / 70 Mio / 4 Mio (aucune) | 489 Mio (1 Go) / **530 Mio (768 Mo)** / 83 Mio (512 Mo) / 8 Mio (384 Mo) |
| PostgreSQL : transactions/s, actives max | 31,6 / 2 | 38,5 / 2 |

Toutes les lectures du palier trouvent désormais leur proxy (1 018 « sauts » dans le proxy contre 50 avant), d'où
plus d'actions et plus de trafic MinIO. Erreurs restantes : 2 lectures d'un média déposé quelques secondes plus tôt
(proxy encore en calcul), comportement attendu. Aucun avertissement ni erreur dans les journaux.

Points à surveiller (mesurés) :
- **MinIO** atteint 530 Mio sur 768 Mo (69 %) sous cette charge de lecture : marge correcte, à relever (1 Go) si la
  lecture augmente.
- **Charge de l'hôte** : pointe à 8,8 pour 6 vCPU quand 4 jobs FFmpeg tournent ensemble (moyenne 3,9) ; ne pas
  dépasser 4 conteneurs FFmpeg sur ce serveur sans plus de vCPU.
- **Espace disque** : 11,35 Go libres au début de ce test contre 14,07 Go au précédent — le déploiement (nouvelles
  images, images de retour arrière `mam-*:avant-*` conservées) a consommé ~2,7 Go. À libérer une fois la version
  validée (suppression des anciennes images, avec accord).

Nettoyage vérifié comme au premier test : 22 médias, 2 sources, 2 enregistrements, 11 comptes et le dossier
supprimés ; médias et fichiers préexistants identiques ; stockage objet 6 414 194 430 → 6 414 194 430 octets
(l'espace des objets supprimés est rendu par la purge différée de MinIO).
