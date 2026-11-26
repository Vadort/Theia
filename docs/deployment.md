# Déploiement du MAM

Ce guide couvre le déploiement **local / développement** (Docker Compose, Minikube) et **Kubernetes / production**. Il décrit uniquement ce que le dépôt contient réellement.

## 0. État de vérification

| Élément | Statut | Comment |
|---|---|---|
| Code applicatif (API, workers, interface) | **testé** | `pytest` : plus de 270 tests sur SQLite et faux Redis, y compris les tests JavaScript ; parcours Firefox de bout en bout (`tests/e2e/run_ui_e2e.sh`) avec la vraie API et les vrais workers FFmpeg |
| Pile Compose | **testée en réel** | déployée le 2026-11-25 sur un serveur Ubuntu 24.04 (Docker 29, Compose v2.40) : santé, import, indexation, vignette et proxy, recherche Elasticsearch, droits, configuration initiale, changement de mot de passe imposé |
| Manifests Kubernetes | **testés statiquement** | `tests/test_deploy_manifests.py` : références Kustomize, ressources, sécurité, sondes, secrets, patches. **Ni rendu par `kubectl kustomize` ni appliqués** (kubectl absent) |
| Paquet Python (wheel) | **testé** | interface embarquée vérifiée |
| Image Docker | **testée** | construite et exécutée sur le serveur ; dépendances épinglées (`requirements.lock`) |
| Sauvegarde et restauration (Compose) | **testées** | `scripts/backup.sh` et restauration dans une base jetable (chapitre 7) |
| Minikube, cluster réel, Ingress | **non testés** | commandes standard des outils, à valider sur votre environnement |
| Migrations sur PostgreSQL réel | **testées** | `tests/test_migrations.py` (aller-retour, modèle == migrations) sur PostgreSQL 16 ; 0001→0007 appliquées au déploiement |
| Elasticsearch réel | **testé en fonctionnement** | indexation et recherche vérifiées sur la pile déployée ; tests d'intégration `TEST_ES_URL` non exécutés |

Pour valider un environnement, commencez par `scripts/verify_stack.sh` (Compose), puis le chapitre 6 sur Kubernetes.

## 1. Ce qui est déployé

| Composant | Présent | Image | Kubernetes | Port |
|---|---|---|---|---|
| API et interface web (`/ui`) | oui | `mam-runtime:dev` (Dockerfile, cible `runtime`, sans FFmpeg) | Deployment `api`, initContainer `migrate` | 8000 |
| Indexer (ffprobe) et rattrapage depuis PostgreSQL | oui | `mam:dev` (cible `media`, avec FFmpeg) | Deployment `indexer` | — |
| Transcoder (vignette, proxy) | oui | `mam:dev` | Deployment `transcoder` (FFmpeg dans le pod) | — |
| Lanceur des conteneurs FFmpeg (un conteneur par job, 8 au plus) | Compose seulement | cible `runtime` | **non** (README, « Jobs FFmpeg en conteneurs dédiés ») | — (interne) |
| Synchronisation vers Elasticsearch | oui | `mam-runtime:dev` | Deployment `search-sync` | — |
| Réparation de l'index (nuit) | oui | `mam-runtime:dev` | CronJob `search-reindex` | — |
| PostgreSQL | oui | `postgres:16-alpine` | Deployment `postgres` et PVC 1 Gi | 5432 |
| Redis (files de tâches, AOF) | oui | `redis:7-alpine` | Deployment `redis` et PVC 1 Gi | 6379 |
| Stockage S3 | oui | `cgr.dev/chainguard/minio@sha256:f6243be1…` (MinIO RELEASE.2026-11-23) | Deployment `minio` et PVC 2 Gi | 9000 (console 9001 sous Compose seulement) |
| Elasticsearch | oui | `elasticsearch:8.15.3` | StatefulSet `elasticsearch` et PVC 5 Gi | 9200 |
| Kibana et Filebeat (logs) | Compose seulement (`docker-compose.logs.yml`, facultatif) | `kibana:8.15.3`, `filebeat:8.15.3` | **non** | 5601 |
| Jaeger, OpenTelemetry | **non** | — | — | — |
| Ingest SRT (menu Ingest, service `ingest`) | Compose seulement | cible `media` | **non** (README, « Ingest de flux SRT ») | 9000–9003/UDP (`INGEST_BIND`, défaut 127.0.0.1) |
| Stockages SMB/NFS (menu Stockage, service `storage-mounter`, seul privilégié : CAP_SYS_ADMIN) | Compose seulement | cible `mounter` | **non** (README, « Stockages SMB/NFS ») | — (aucun port) |
| Watchfolders, MXL | **non** | — | — | — |
| Chart Helm | **non** | Kustomize uniquement | — | — |
| Ingress, NetworkPolicy | exemple d'Ingress seulement (`deploy/k8s/examples/ingress`) | — | — | — |

Arborescence :

```
Dockerfile                    image unique (API + workers), utilisateur non root 10001, FFmpeg inclus
docker-compose.yml            pile locale complète
.env.example                  modèle de configuration (valeurs de DÉVELOPPEMENT, à changer)
deploy/k8s/base/              tous les composants, avec requests/limits, sondes et securityContext
deploy/k8s/overlays/minikube/ une instance de chaque, ressources réduites
deploy/k8s/examples/hpa/      autoscaling facultatif (metrics-server requis)
deploy/k8s/examples/ingress/  exposition HTTPS (exemple, non testé)
deploy/k8s/examples/production/  point de départ pour la production (exemple, non testé)
scripts/verify_stack.sh       vérification de bout en bout sous Compose
```

## 2. Prérequis

| Outil | Version | Usage |
|---|---|---|
| Docker (ou équivalent) avec Compose v2 | récent | image, pile locale |
| Minikube | récent, pilote docker ou kvm2 | cluster local |
| kubectl | ≥ 1.27 (Kustomize intégré, `-k`) | déploiement |
| Python 3.12 et un venv | — | tests, `scripts/verify_stack.sh` |
| FFmpeg, curl | — | `scripts/verify_stack.sh` (vidéo de test) |

Ressources de l'overlay Minikube, calculées depuis les manifests (hors CronJob) :
- requests : 0,9 CPU et 2,4 Gi ;
- limits : 3,9 CPU et 4,3 Gi ;
- volumes : 9 Gi ;
- images : environ 3 Go.

**Recommandation : `minikube start --cpus=4 --memory=8g --disk-size=30g`.**

Ports : seul le port 8000 (API et interface) est utile depuis le poste. Sous Compose, la console MinIO est aussi publiée sur 9001. Sous Kubernetes, aucun Service n'est exposé hors du cluster : l'accès passe par `kubectl port-forward` ou par un Ingress.

## 3. Configuration

Toute la configuration passe par des variables d'environnement (liste complète et rôle : README, « Variables d'environnement »). Un seul fichier est à créer : `.env`, jamais versionné.

```bash
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_urlsafe(24))'   # à répéter pour chaque secret
```

Valeurs à remplacer obligatoirement :

| Variable | Contrainte |
|---|---|
| `POSTGRES_PASSWORD` | doit être identique au mot de passe inclus dans `DATABASE_URL` |
| `DATABASE_URL` | `postgresql+psycopg://<user>:<mot de passe>@postgres:5432/<base>` |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` | identifiants du compte root de MinIO (au moins 3 et 8 caractères) |
| `ES_PASSWORD` | mot de passe du compte `elastic` (au moins 6 caractères) |

Exemple (valeurs fictives) :

```dotenv
POSTGRES_USER=mam
POSTGRES_PASSWORD=REMPLACER-par-un-secret
POSTGRES_DB=mam
DATABASE_URL=postgresql+psycopg://mam:REMPLACER-par-un-secret@postgres:5432/mam
S3_ACCESS_KEY=mam-access
S3_SECRET_KEY=REMPLACER-par-un-autre-secret
ES_PASSWORD=REMPLACER-par-un-troisieme-secret
```

Les noms d'hôtes (`postgres`, `redis`, `minio`, `elasticsearch`) sont les mêmes sous Compose et dans Kubernetes : le même `.env` sert aux deux.

> ⚠ PostgreSQL ne lit `POSTGRES_PASSWORD` qu'à la **création** de son volume. Changer ce mot de passe ensuite ne modifie pas la base ; `DATABASE_URL` ne correspond alors plus et la migration échoue (voir le dépannage, chapitre 7).

Sous Kubernetes, `.env` devient le Secret `mam-env`, créé à la main ; aucun manifest ne contient de secret. Les réglages non secrets des workers (`FFMPEG_*`, `TASK_VISIBILITY_TIMEOUT`), de Redis (`REDIS_MAXMEMORY`) et d'Elasticsearch (`ES_JAVA_OPTS`) sont dans des ConfigMaps générées par Kustomize. Pour les workers, la ConfigMap prend le pas sur les mêmes clés du Secret.

---

## 4. Développement local

### 4.1 Docker Compose (le plus rapide)

```bash
cp .env.example .env              # puis remplacer les secrets (chapitre 3)
docker compose up -d --build
docker compose ps
```

Interface : http://localhost:8000/. Au premier démarrage, elle ouvre la page **Configuration initiale** pour créer le premier administrateur (fermée ensuite) ; les autres comptes se créent depuis « Utilisateurs ». Aucun compte par défaut n'existe. Vérification complète et automatique : `scripts/verify_stack.sh` (chapitre 6.3).

### 4.2 Minikube

```bash
minikube start --cpus=4 --memory=8g --disk-size=30g
minikube image build -t mam:dev .                       # indexer, transcoder : avec FFmpeg (pull policy IfNotPresent)
minikube image build -t mam-runtime:dev --target runtime .   # API, search-sync, réindexation : sans FFmpeg

cp .env.example .env                                    # puis remplacer les secrets
kubectl create namespace mam
kubectl -n mam create secret generic mam-env --from-env-file=.env
kubectl apply -k deploy/k8s/overlays/minikube

kubectl -n mam get pods -w                              # attendre que tout soit Running / Ready
kubectl -n mam rollout status deploy/api --timeout=10m

kubectl -n mam port-forward svc/api 8000:8000           # puis http://localhost:8000/ → configuration initiale
```

Remarques :
- Le Secret doit exister **avant** les pods. Sinon ceux-ci restent en `CreateContainerConfigError` et redémarrent seuls dès qu'il est créé.
- `kubectl apply -k` crée aussi le namespace (`namespace.yaml`). Si le namespace a été créé à la main, kubectl affiche un avertissement sans conséquence.
- Elasticsearch démarre sans réglage `vm.max_map_count` (`node.store.allow_mmap=false`). Il est le plus long à devenir prêt, et search-sync redémarre jusqu'à ce qu'il réponde.
- Exposition par Ingress, au lieu du port-forward (non testé) : activez l'addon (`minikube addons enable ingress`), créez le secret TLS `mam-tls`, puis appliquez `deploy/k8s/examples/ingress` après avoir adapté le nom d'hôte.

---

## 5. Kubernetes / production

Le dépôt fournit une **base** et un **exemple** d'overlay ; il ne fournit pas une configuration de production prête à l'emploi. Points d'attention :
- PostgreSQL, Redis, MinIO et Elasticsearch de la base tournent **en une seule instance**, sans réplication ni sauvegarde automatique. En production, utilisez des services managés ou des opérateurs (CloudNativePG, Redis managé, S3 ou MinIO distribué, ECK), et pointez `DATABASE_URL`, `REDIS_URL`, `S3_*` et `ES_*` vers eux. Retirez alors les ressources correspondantes de votre overlay.
- Elasticsearch fonctionne en HTTP, sans TLS, avec le compte `elastic`. MinIO utilise son compte root pour l'application. Voir le chapitre 8.

### 5.1 Procédure

```bash
# 1. Image : tag immuable dans votre registre
docker build -t registry.example.com/mam/mam:0.1.0 .
docker push registry.example.com/mam/mam:0.1.0

# 2. Overlay : copier l'exemple et l'adapter (registre, tag, réplicas, hôte de l'Ingress, ressources)
cp -r deploy/k8s/examples/production deploy/k8s/overlays/production   # ou dans un dépôt d'exploitation séparé

# 3. Secrets : depuis un fichier hors dépôt, ou via votre gestionnaire (External Secrets, Sealed Secrets…)
kubectl create namespace mam
kubectl -n mam create secret generic mam-env --from-env-file=/chemin/sécurisé/prod.env
kubectl -n mam create secret tls mam-tls --cert=… --key=…       # ou cert-manager

# 4. Contrôle puis application
kubectl kustomize deploy/k8s/overlays/production | less
kubectl apply -k deploy/k8s/overlays/production --dry-run=server
kubectl apply -k deploy/k8s/overlays/production
```

- **Stockage persistant** : les PVC utilisent la StorageClass par défaut du cluster. Pour une autre classe, ajoutez un patch `storageClassName` sur `postgres-data`, `redis-data`, `minio-data` et le `volumeClaimTemplate` d'Elasticsearch. Volumes `ReadWriteOnce` : PostgreSQL, Redis et MinIO utilisent la stratégie `Recreate`, jamais deux pods sur un volume.
- **Ingress** : seul le Service `api` est exposé. La taille maximale du corps de requête (600 Mo dans l'exemple) doit dépasser `MAX_UPLOAD_BYTES`.
- **Configuration par environnement** : un overlay par environnement (images, réplicas, ressources, ConfigMaps) et un Secret `mam-env` par namespace.
- **Migrations** : elles tournent dans l'initContainer de **chaque** pod API, sans verrou. Pour une mise à jour avec nouvelles migrations, passez d'abord l'API à 1 réplica, attendez que le déploiement soit terminé (`kubectl -n mam rollout status deploy/api`), puis remontez le nombre de réplicas.

### 5.2 Dépendances

| Composant | Déploiement | Vérification |
|---|---|---|
| PostgreSQL | `deploy/k8s/base/postgres.yaml` ou service managé | `kubectl -n mam exec deploy/postgres -- sh -c 'pg_isready -U "$POSTGRES_USER"'` |
| Redis | `redis.yaml` (AOF, `maxmemory`, pas d'éviction) | `kubectl -n mam exec deploy/redis -- redis-cli ping` |
| MinIO | `minio.yaml` ; le bucket `S3_BUCKET` est créé au premier import | sonde `/minio/health/ready` ; `kubectl -n mam get pods -l app=minio` |
| Elasticsearch | `elasticsearch.yaml` ; index et alias créés au démarrage de search-sync | `kubectl -n mam exec sts/elasticsearch -- sh -c 'curl -s -u elastic:$ELASTIC_PASSWORD localhost:9200/_cluster/health'` |
| Indexer, transcoder, search-sync | Deployments du même nom | `kubectl -n mam logs deploy/indexer` (JSON, une ligne par événement) |
| Réparation de l'index | CronJob `search-reindex` (3 h 30) | `kubectl -n mam get cronjob,jobs` |
| Watchfolders, Jaeger ; Kibana sous Kubernetes | **absents du dépôt** (Kibana : Compose seulement, README « Logs ») | — |

---

## 6. Vérification

### 6.1 État et logs

```bash
kubectl -n mam get pods,pvc,svc
kubectl -n mam describe pod <pod>                 # événements : image, secret, volume, sonde
kubectl -n mam logs deploy/api -c api --tail=100
kubectl -n mam logs deploy/api -c migrate         # migrations
kubectl -n mam logs deploy/transcoder -f
```

Les logs sont en JSON (`ts`, `level`, `service`, `message`, `request_id`, `asset_id`…), sans collecte centralisée : ils disparaissent avec le pod.

### 6.2 Santé

```bash
kubectl -n mam port-forward svc/api 8000:8000 &
curl -s localhost:8000/health        # {"status":"ok"}
curl -s localhost:8000/ready         # {"status":"ready","checks":{"postgres":"ok","redis":"ok","storage":"ok"}} ou 503
```

`/ready` ne vérifie pas Elasticsearch : une recherche dégradée se voit dans `GET /assets` (`"degraded": true`, en-tête `X-Search-Degraded`).

### 6.3 Parcours d'ingest jusqu'à la recherche

**Compose**, automatisé : `scripts/verify_stack.sh`. Le script vérifie, dans l'ordre :
1. les migrations ;
2. `/ready` ;
3. le refus de `/assets` sans session ;
4. l'import d'une vidéo générée, son indexation, puis la vignette et le proxy prêts ;
5. le document dans Elasticsearch ;
6. la persistance de Redis ;
7. le rendu Kustomize.

**Kubernetes**, manuellement, après le port-forward :

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"admin@example.org","password":"…"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
ffmpeg -v error -f lavfi -i testsrc=duration=3:size=640x360:rate=25 -pix_fmt yuv420p /tmp/clip.mp4
ID=$(curl -s -H "Authorization: Bearer $TOKEN" -F title="Vérification" -F file=@/tmp/clip.mp4 localhost:8000/assets \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s -H "Authorization: Bearer $TOKEN" localhost:8000/assets/$ID        # status puis derivatives[].status = ready
curl -s -i -H "Authorization: Bearer $TOKEN" 'localhost:8000/assets?q=verification' | grep -i x-search-backend
```

Ce qu'on doit observer :
- `status` passe de `pending` à `indexed` en quelques secondes ;
- `thumbnail` et `proxy` passent à `ready` ;
- la recherche renvoie l'asset avec `X-Search-Backend: elasticsearch`.

> **Lecture d'un média : impossible.** L'API n'expose ni l'original, ni la vignette, ni le proxy (aucune route de téléchargement ou de lecture). On peut seulement vérifier leur présence et leur état, par la fiche média ou par `GET /assets/{id}`.

---

## 7. Exploitation

### Mise à jour

```bash
# Minikube : même tag reconstruit → redémarrage explicite des pods
minikube image build -t mam:dev .                                       # indexer, transcoder (avec FFmpeg)
minikube image build -t mam-runtime:dev --target runtime .              # API, search-sync (sans FFmpeg)
kubectl -n mam rollout restart deploy/api deploy/indexer deploy/transcoder deploy/search-sync
# Production : nouveau tag dans l'overlay (images.newTag), puis
kubectl apply -k deploy/k8s/overlays/production
```

Après un changement de mapping Elasticsearch (`MAPPING_VERSION`) : `kubectl -n mam exec deploy/search-sync -- python -m mam.cli reindex`. La reconstruction se fait sans interruption de la recherche (README, « Reconstruction de l'index »).

### Arrêt et redémarrage

```bash
minikube stop / minikube start                     # volumes conservés
kubectl -n mam scale deploy/indexer deploy/transcoder deploy/search-sync --replicas=0   # suspendre les traitements
kubectl -n mam scale deploy/indexer deploy/transcoder deploy/search-sync --replicas=1
```

> ⚠ `kubectl delete -k deploy/k8s/overlays/minikube` supprime aussi les PVC de PostgreSQL, Redis et MinIO, donc **toutes les données**. Celui d'Elasticsearch, issu du StatefulSet, est conservé.

Les tâches interrompues ne sont pas perdues. Elles reprennent après `TASK_VISIBILITY_TIMEOUT`, et le rattrapage depuis PostgreSQL relance tout élément bloqué (`kubectl -n mam exec deploy/indexer -- python -m mam.cli reconcile`).

### Sauvegarde et restauration

**Docker Compose : `scripts/backup.sh`** (sans nouveau service). Dump PostgreSQL vérifié par `pg_restore --list`, archive du volume MinIO avec `--with-media`, rotation (`BACKUP_RETENTION_DAYS`, défaut 7 jours ; `BACKUP_MEDIA_KEEP`, défaut 2 archives), verrou contre deux exécutions simultanées, fichiers en 600 dans `BACKUP_DIR` (défaut `~/mam-backups`, 700). Planification par cron :

```cron
30 2 * * *  cd ~/mam && scripts/backup.sh              >> ~/mam-backups/backup.log 2>&1
45 3 * * 0  cd ~/mam && scripts/backup.sh --with-media >> ~/mam-backups/backup.log 2>&1
```

⚠ Ces sauvegardes sont sur le disque du serveur : elles protègent d'une erreur ou d'une migration ratée, pas d'une panne du serveur. Copiez `~/mam-backups` ailleurs (rsync, stockage objet externe). Test de restauration Compose dans une base jetable, sans toucher à la production :

```bash
docker run -d --rm --name mam-restore-test -e POSTGRES_PASSWORD=test postgres:16-alpine
docker exec -i mam-restore-test sh -c 'until pg_isready -U postgres; do sleep 1; done; pg_restore -U postgres -d postgres --no-owner' < ~/mam-backups/mam-pg-<date>.dump
docker exec mam-restore-test psql -U postgres -tAc 'select count(*) from users; select version_num from alembic_version'
docker rm -f mam-restore-test
```

**Kubernetes :** aucun job de sauvegarde fourni (en production, utiliser les sauvegardes d'un PostgreSQL managé ou d'un opérateur).

| Donnée | Méthode |
|---|---|
| PostgreSQL (**source de vérité**) | dump logique, voir ci-dessous |
| Fichiers médias (MinIO) | réplication ou sauvegarde du bucket avec l'outil de votre fournisseur S3 (`mc mirror`, par exemple) ; PVC `minio-data` |
| Elasticsearch | pas de sauvegarde nécessaire : `python -m mam.cli reindex` le reconstruit depuis PostgreSQL |
| Redis | AOF sur volume ; perte tolérée, puisque le rattrapage relance le travail depuis PostgreSQL |

```bash
kubectl -n mam exec deploy/postgres -- sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > mam-$(date +%F).dump
# Restauration (API et workers arrêtés) :
kubectl -n mam exec -i deploy/postgres -- sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < mam-AAAA-MM-JJ.dump
kubectl -n mam exec deploy/search-sync -- python -m mam.cli reindex
kubectl -n mam exec deploy/indexer -- python -m mam.cli reconcile
```

Ordre de restauration :
1. PostgreSQL ;
2. les fichiers médias ;
3. la reconstruction de l'index ;
4. le rattrapage des tâches.

Une restauration doit être **testée** régulièrement (procédure Compose ci-dessus, vérifiée le 2026-11-25 sur le serveur de déploiement).

### Montée en charge

```bash
kubectl -n mam scale deploy/transcoder --replicas=3
kubectl -n mam scale deploy/indexer --replicas=2
kubectl -n mam scale deploy/search-sync --replicas=2
# Concurrence FFmpeg : ConfigMap worker-tuning (FFMPEG_CONCURRENCY, FFMPEG_THREADS) dans l'overlay, puis apply -k
minikube addons enable metrics-server && kubectl apply -k deploy/k8s/examples/hpa   # facultatif
```

Repère de dimensionnement : environ `FFMPEG_CONCURRENCY × FFMPEG_THREADS` CPU par pod transcoder. PostgreSQL, Redis, MinIO et Elasticsearch de la base ne se mettent pas à l'échelle (une instance).

### Dépannage

| Symptôme | Cause probable | Action |
|---|---|---|
| `CreateContainerConfigError` | Secret `mam-env` absent ou clé manquante | `kubectl -n mam describe pod …` ; recréer le Secret |
| `ErrImageNeverPull` / `ImagePullBackOff` sur `mam:dev` | image non construite dans Minikube | `minikube image build -t mam:dev .` |
| initContainer `migrate` en erreur | `DATABASE_URL` ne correspond pas au mot de passe PostgreSQL | `kubectl -n mam logs deploy/api -c migrate` ; aligner les secrets (voir chapitre 3, le mot de passe n'est lu qu'à la création du volume) |
| PVC `Pending` | pas de StorageClass par défaut | `kubectl get storageclass` ; patch `storageClassName` |
| Elasticsearch `OOMKilled` ou non prêt | mémoire insuffisante | augmenter la limite (tas Java ≤ 50 %, ConfigMap `elasticsearch-config`) ; `minikube start --memory=8g` |
| search-sync redémarre en boucle | Elasticsearch pas encore prêt ou mot de passe faux | attendre `sts/elasticsearch` Ready ; vérifier `ES_PASSWORD` |
| `/ready` en 503 | dépendance indiquée en `error` dans la réponse | logs de l'API (`dépendance indisponible`) |
| Import en 413 | fichier plus grand que `MAX_UPLOAD_BYTES`, ou limite de l'Ingress | aligner les deux limites |
| Recherche « dégradée » | Elasticsearch indisponible | santé d'Elasticsearch ; ensuite `python -m mam.cli reindex --repair` |
| Assets bloqués en `pending` | tâches Redis perdues | `kubectl -n mam exec deploy/indexer -- python -m mam.cli reconcile` |
| Pods évincés (`ephemeral-storage`) | dossiers temporaires pleins (imports, transcodage) | réduire `FFMPEG_CONCURRENCY` ou augmenter `sizeLimit` / le disque du nœud |

---

## 8. Sécurité

Ce qui est en place :
- **RBAC** : le MAM n'appelle pas l'API Kubernetes. Aucun Role ni ServiceAccount dédié, et `automountServiceAccountToken: false` sur tous les pods.
- **Exécution** : image sous l'utilisateur 10001. Les pods applicatifs ont `runAsNonRoot`, `allowPrivilegeEscalation: false`, toutes les capacités Linux retirées et le profil seccomp `RuntimeDefault`.
- **Exposition** : tous les Services sont en ClusterIP. Seule l'API est destinée à l'Ingress ; Elasticsearch, MinIO, PostgreSQL et Redis ne doivent jamais être exposés.
- **Interface** : CSP stricte, aucune ressource externe, jeton de session dans `sessionStorage`. L'API revérifie tous les droits.
- **Conteneurs FFmpeg (Compose)** : seul `ffmpeg-launcher` monte le socket Docker (équivalent root sur l'hôte) ; pas de port publié, jeton `LAUNCHER_TOKEN`, API limitée à des conteneurs FFmpeg sans réseau, non root, en lecture seule, sans capacités, avec le seul sous-dossier du job monté.
- **Comptes** : aucun compte ni mot de passe par défaut ; mots de passe connus (dont `adminadminadmin`) refusés. Mot de passe fixé par un administrateur à changer à la première connexion (contrôlé par l'API). **Tant que la configuration initiale n'est pas faite, n'importe qui joignant l'API peut créer le premier administrateur** : la faire juste après le premier déploiement, par `kubectl port-forward` ou un tunnel SSH, avant toute exposition par Ingress. Vérifier ensuite : `curl …/setup/status` → `{"needs_setup": false}`.
- **Secrets** : jamais dans Git ; un seul Secret `mam-env`.

À faire avant la production (non fourni par le dépôt) :
- **Secrets** : un Secret par composant (aujourd'hui, `mam-env` est injecté en entier dans chaque pod, y compris PostgreSQL et MinIO). Les gérer avec External Secrets ou Sealed Secrets, et activer le chiffrement des Secrets dans etcd.
- **Comptes de service applicatifs** : un utilisateur MinIO limité au bucket (au lieu du compte root), un rôle Elasticsearch limité à l'alias `mam-assets*` (au lieu de `elastic`), et un mot de passe Redis (`requirepass` et `REDIS_URL`).
- **Réseau** : NetworkPolicies avec refus par défaut, puis autorisations :
  - Ingress → api ;
  - api et workers → postgres, redis, minio ;
  - api et search-sync → elasticsearch.

  Il faut un CNI qui les applique (Calico, Cilium).
- **TLS** : sur l'Ingress (exemple fourni), et vers Elasticsearch et S3 si le réseau n'est pas de confiance.
- **Stockage** : chiffrement des volumes, sauvegardes hors du cluster, restauration testée.
- **Ne jamais réutiliser en production** :
  - l'overlay `minikube` ;
  - les valeurs de `.env.example` ;
  - les services de données à instance unique sans sauvegarde ;
  - Elasticsearch sans TLS ;
  - le serveur de démonstration `tests/e2e/ui_demo_server.py` et ses comptes `*@demo.local`.
- **Système de fichiers** : `readOnlyRootFilesystem` n'est pas activé. Pour l'activer, prévoir un `emptyDir` sur `/tmp` pour l'API (imports temporaires), puis tester.

## 9. Prérequis manquants et limites connues

- Non vérifiés ici : construction de l'image, déploiement Minikube, cluster réel, Ingress, sauvegarde et restauration, migrations et Elasticsearch réels.
- Pas de chart Helm, de NetworkPolicy, d'overlay de production prêt à l'emploi ni de job de sauvegarde.
- Collecte de logs (Filebeat, Kibana) disponible sous Docker Compose uniquement (README, « Logs ») : pas encore de manifests Kubernetes, ni de TLS. Pas de traces (Jaeger) ni de watchfolders.
- Les migrations tournent dans l'initContainer de chaque pod API, sans verrou (voir 5.1).
