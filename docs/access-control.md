# Utilisateurs, authentification et droits

[← Retour au README](../README.md)

Comptes, sessions, droits par dossier (Interdit / Lecture seule / Modification), annuaire AD/LDAP, groupes,
audit et tokens d'API.

## Authentification

> Toutes les routes exigent une session ou un token, sauf `/health`, `/ready`, `/auth/login` et la configuration initiale (`/setup`, fermée dès qu'un administrateur existe) ; les accès aux assets sont contrôlés par dossier (voir « Dossiers et permissions »).

### Comptes

- **Premier administrateur** : au premier démarrage, ouvrir l'interface (`/ui/`). Tant qu'aucun administrateur n'existe, elle affiche la page **Configuration initiale** : la personne saisit le **code d'installation** puis choisit son **identifiant** (« @ » non obligatoire), une adresse e-mail facultative et son mot de passe. Le code prouve l'accès au serveur (sans lui, le premier venu sur le réseau devenait administrateur d'une installation neuve) : affiché à la fin de `scripts/install.sh`, ou par `docker compose exec api python -m mam.cli setup-code` (Swarm : `scripts/swarm.sh setup-code`, sur un nœud qui exécute `mam_api`). Il est dérivé de `MAM_SECRET_KEY` (HMAC) : rien de plus à stocker ; code absent ou faux → 403 audité (`setup_code_invalid`), clé absente → 503. Dès qu'un administrateur existe, **même désactivé**, la page est fermée et `POST /setup` répond 409. Deux configurations simultanées : une seule réussit (verrou PostgreSQL).
- **Aucun compte par défaut**, dans aucun environnement : Theia ne crée jamais de compte au mot de passe connu. Les mots de passe connus (dont `adminadminadmin`) sont refusés partout (création, réinitialisation, changement, configuration initiale). Un identifiant `admin` n'est pas une adresse e-mail valide.
- **Autres comptes** : créés par un administrateur depuis l'écran « Utilisateurs » (`POST /users`). Le mot de passe initial, et tout mot de passe réinitialisé par un administrateur, **doit être changé à la première connexion** : jusque-là, l'API refuse toute route sauf `/auth/me`, `/auth/password` et `/auth/logout` (403, y compris avec un token d'API), et l'interface n'affiche que l'écran de changement. Le nouveau mot de passe doit être différent de l'ancien.
- Mots de passe stockés uniquement en hash scrypt salé ; jamais dans les logs ni l'audit. Audit : `initial_admin_created`, `user_created`, `user_updated`, `password_changed`, `access_denied` (`reason=setup_already_done`, `password_change_required`…).
- **Identifiant et e-mail** : chaque compte a un **identifiant de connexion** (2 à 64 caractères : lettres sans accent, chiffres, `.` `_` `-` `@`, commençant par une lettre ou un chiffre ; enregistré en minuscules, unique) et une **adresse e-mail facultative** (contact, unique si renseignée, vérifiée seulement si elle est saisie). « @ » est accepté mais jamais exigé. On se connecte avec l'identifiant ou avec l'e-mail du compte ; un identifiant ne peut pas être l'e-mail d'un autre compte (aucune ambiguïté). Les comptes créés avant cette séparation ont gardé leur e-mail comme identifiant (migration 0026) : rien ne change pour eux.
- **Recours en ligne de commande** (perte de tous les accès administrateur uniquement) : `python -m mam.cli create-user <identifiant> --admin [--email <e-mail>]`, mot de passe demandé de façon interactive. Ne pas l'utiliser pour la gestion courante.

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"…"}' | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -H "Authorization: Bearer $TOKEN" localhost:8000/auth/me
```

| Route | Rôle |
|---|---|
| `GET /setup/status` / `POST /setup` | public : `needs_setup` ; création du premier administrateur, 409 dès qu'un administrateur existe |
| `POST /auth/login` | identifiant (`username`, ou l'adresse e-mail du compte ; l'ancien champ `email` reste accepté) + mot de passe ; renvoie `access_token` (`mam_sess_…`) et `expires_at` |
| `POST /auth/logout` | révoque la session courante |
| `GET /auth/me` | utilisateur connecté, dont `must_change_password` |
| `GET /auth/sessions` / `DELETE /auth/sessions/{id}` | sessions actives de l'utilisateur ; révocation |
| `GET /settings/sessions`, `PUT` `{"single": true}` | administrateurs : **une seule session par compte** (une connexion réussie ferme les autres sessions du compte ; l'autre poste revient à la page de connexion) ou plusieurs (`false`, par défaut). Appliqué à la prochaine connexion ; les tokens d'API ne sont pas concernés. Interface : Paramètres → Connexions |
| `POST /auth/password` | changement de mot de passe ; révoque les autres sessions et lève l'obligation de changement |
| `POST /tokens` / `GET /tokens` / `DELETE /tokens/{id}` | tokens d'API : création (valeur affichée une seule fois), liste, révocation (propriétaire, ou administrateur pour tout token) |
| `GET /users`, `POST /users` | administrateurs (session) **ou token d'API muni de la permission `users`** (créé par un administrateur, effectif tant qu'il le reste) : liste et création ; `group_ids` facultatif ; un token ne peut pas créer d'administrateur (403) ; création imposant un changement de mot de passe à la connexion suivante |
| `PATCH /users/{id}`, `DELETE /users/{id}` | administrateurs (session) : activation, droits admin, réinitialisation du mot de passe (délégué `users.manage` : pas pour un compte qui accède à des dossiers qu'il n'a pas, 403) ; suppression définitive (sessions, tokens, accès directs, groupes supprimés ; médias conservés sans auteur ; audit conservé) — 400 sur soi-même, 409 sur le dernier administrateur actif |
| `POST /users/delete` | administrateurs (session) : suppression groupée `{"ids": [...]}`, chaque compte comme par `DELETE /users/{id}` (son propre compte refusé, dernier administrateur actif protégé) ; même réponse détaillée que `POST /assets/delete` |

| Code | Cause |
|---|---|
| 401 | jeton absent, inconnu, révoqué, expiré ou inactif trop longtemps ; compte désactivé ; identifiants invalides (même réponse que le compte existe ou non) |
| 403 | droits administrateur requis ; mot de passe actuel incorrect ; permission absente du token ; token utilisé sur une route qui exige une session |
| 409 | identifiant ou e-mail déjà utilisé ; limite de tokens actifs atteinte |
| 422 | identifiant ou e-mail invalide, mot de passe trop court |
| 429 | trop d'échecs de connexion (en-tête `Retry-After`) |
| 503 | Redis indisponible : connexion refusée faute de pouvoir compter les tentatives |

### Dossiers et permissions

Chaque asset appartient à un dossier, choisi à l'import (`folder_id`, par défaut `Médias`, créé par la migration 0006). Les droits du dossier s'appliquent à toutes les routes : dossiers, recherche, fiche, fichiers des médias, jobs, dépôt, relances, suppression. Un nouvel utilisateur n'a aucun accès tant qu'un administrateur ou un responsable de dossier ne lui en a pas attribué.

**Trois niveaux d'accès par dossier**, appliqués par l'API (testés : `tests/test_folder_levels.py`) :

| Niveau (`level`) | Rôle | Droits | Effet |
|---|---|---|---|
| **Interdit** (`forbidden`) | `none` | aucun | dossier et médias invisibles, y compris en recherche, dans les jobs et pour les fichiers (404, existence non révélée). Sur un sous-dossier : exception aux droits hérités |
| **Lecture seule** (`read_only`) | `reader` | read | consulter, rechercher, lire les médias, télécharger les originaux ; dépôt, modification et relance refusés (403, audité) |
| **Modification** (`modify`) | `editor` | read, upload, edit | en plus : déposer, modifier, relancer les traitements ; **pas** de suppression |

Rôles avancés, en plus des trois niveaux : `contributor` (read, upload : dépôt sans modification) et `manager` (tous les droits : supprimer, gérer le dossier et ses accès).

**Organisation des dossiers** (explorateur, contrôlée par l'API, testée : `tests/test_folders.py`) :

| Action | Droit exigé |
|---|---|
| Créer un sous-dossier | **Modification** (ou Gestion) sur le dossier parent ; dossier racine : administrateurs |
| Renommer, supprimer | Gestion du dossier, ou **Modification sur le dossier et sur son parent** (un sous-dossier en exception « Lecture seule » reste protégé) ; suppression d'un dossier **vide** seulement (contenu compté en entier, y compris ce que la personne ne voit pas ; message « 2 sous-dossier(s) et 3 média(s) »), et pas d'un dossier de destination d'une source d'ingest ou d'un stockage |
| Gérer les accès | Gestion du dossier (inchangé) |
| Déplacer un média | Modification sur le dossier d'origine et sur la destination (`POST /assets/{id}/move`) |

Noms : 1 à 255 caractères, espaces réduits, sans `/`, `\`, `.`, `..` ni caractère de contrôle ; un nom déjà pris à cet endroit est refusé **sans distinction de casse** (409). `GET /folders` renvoie pour chaque dossier `can_create_child` et `can_rename`. Un déplacement ne change que le classement dans Theia : le fichier physique (stockage objet ou SMB/NFS) n'est ni déplacé ni modifié ; métadonnées, dérivés, historique (audit `asset_moved`) et emplacement physique sont conservés. `GET /folders/{id}/move-impact?source_id=…` (Modification sur les deux dossiers) indique combien de personnes verraient, ne verraient plus le média ou changeraient de niveau — des nombres, jamais de noms ; l'interface demande confirmation si l'accès change ou si plusieurs médias sont déplacés.

- `PUT /folders/{id}/grants/{user_id}` accepte `{"level": "forbidden" | "read_only" | "modify"}` ou `{"role": ...}` (exactement l'un des deux, sinon 422). Les grants renvoient `role` et `level` (null pour un rôle avancé) ; chaque dossier renvoie votre accès effectif `access` (`read_only` ou `modify` ; un dossier interdit n'est pas listé).
- Sans aucun accès attribué sur le dossier ou ses parents : Interdit.
- Héritage : le grant le plus proche du dossier (lui-même, puis ses ancêtres) s'applique.
- `is_admin` : tous les droits partout, avec une session.
- Token : ses droits sont limités à ses permissions et à son dossier racine, et ne comprennent jamais `admin`.
- Dossier sans aucun droit : 404, sans révéler son existence. Droit insuffisant sur un dossier visible : 403, et la tentative est auditée.

| Route | Droit requis |
|---|---|
| `GET /folders`, `GET /folders/{id}` | au moins un droit (session ou token) ; réponse avec les droits effectifs. `GET /folders` porte un **ETag** (version des droits et compte) : redemandé avec `If-None-Match`, il répond `304` sans corps tant que rien n'a changé (le navigateur le fait seul) |
| `POST /folders` | racine : `is_admin` ; sous-dossier : `admin` sur le parent (session) |
| `PATCH /folders/{id}` (renommer), `DELETE /folders/{id}` (vide seulement, sinon 409) | `admin` (session) |
| `GET /folders/{id}/grants`, `PUT`/`DELETE /folders/{id}/grants/{user_id}` | `admin` (session) |
| `GET /folders/{id}/group-grants`, `PUT`/`DELETE /folders/{id}/group-grants/{group_id}` | `admin` sur le dossier (session) ; même corps que les grants (`level` ou `role`) |
| `GET /audit?action=&outcome=&actor_user_id=&target_id=&before_id=&limit=` | administrateur (session) |
| `GET /audit/retention` → `{"days": 90}` | droit `audit.view` ; durée de conservation du journal (`AUDIT_RETENTION_DAYS`, 0 : sans limite) |

**Conservation du journal d'audit** : chaque événement est écrit **en base** (page Activité, `GET /audit`) et **en log**
JSON (`event=audit`), collecté par Alloy dans **Loki** avec le label `category="audit"` (Grafana : tableau de bord
« Theia — Logs », panneau « Journal d'audit », ou `{category="audit"} | json`). Les deux copies sont conservées
`AUDIT_RETENTION_DAYS` jours (**90** par défaut ; les autres logs : `LOGS_RETENTION_DAYS`, 7) puis supprimées
automatiquement : en base par l'indexer (une fois par heure), dans Loki par son compacteur.

Déplacer un dossier entier se fait avec la brique de workflow **Déplacer un dossier** ; pas encore depuis la page Dossiers ni par l'API.

### Annuaire AD/LDAP (synchronisation des comptes)

Écran **Administration → Annuaire AD/LDAP** (droit `directory.manage` ; serveur, compte de service, recherche et attributs : administrateurs ; API `/admin/ldap`). Tout se configure
dans l'interface, sans fichier à modifier, en **cinq sections numérotées** — 1. Connexion au serveur, 2. Authentification,
3. Recherche des utilisateurs, 4. Groupes (facultatif), 5. Synchronisation — avec les **étapes du paramétrage** en tête
(faite / à faire, jusqu'au test réussi et à l'activation), les champs **obligatoires marqués**, une aide et un exemple
par champ, les réglages rarement utiles **repliés** (« Options avancées » : certificat de l'autorité, filtre et attributs,
seuil de protection). Rien n'est prérempli qui pourrait être appliqué par erreur : le **type d'annuaire** (Active
Directory, OpenLDAP, autre) est à choisir et applique le filtre et les attributs conseillés ; le port vide prend la
valeur par défaut du chiffrement (636 / 389) ; « Proposer à partir du nom du serveur » suggère la base DN
(dc1.exemple.local → DC=exemple,DC=local). Un échec de « Tester la connexion » est suivi d'un **« Que faire ? »**
(pare-feu, nom du certificat, autorité, couple chiffrement / port, compte, base DN, type d'annuaire). Après
l'enregistrement, la **suite** est indiquée : activer, attendre la première synchronisation, ou « Synchroniser
maintenant » si les changements portent sur la connexion, la recherche, les groupes ou la règle des absents
(« Modifications non enregistrées » tant que le formulaire diffère de la configuration enregistrée) ; seule la clé de chiffrement `MAM_SECRET_KEY` vient de l'environnement
(générée par `scripts/install.sh`, secret Swarm `mam_secret_key`).

| Réglage | Comportement |
|---|---|
| Serveur | adresse (nom DNS présent dans le certificat), port, **LDAPS** (636) ou **StartTLS** (389) — jamais de connexion en clair ; certificat du serveur et nom toujours vérifiés (autorité du système, ou certificat d'autorité PEM fourni) |
| Compte de service | DN ou nom principal (`svc-theia@exemple.local`), en lecture seule ; mot de passe **chiffré en base** (Fernet, clé `MAM_SECRET_KEY` hors base), **jamais réaffiché** ni journalisé, à ressaisir si le serveur, le port ou le chiffrement change ; « Effacer le mot de passe enregistré » désactive la synchronisation |
| Comptes | base DN, filtre (modèle AD : personnes actives, comptes désactivés dans AD exclus), attributs : identifiant stable (`objectGUID` / `entryUUID`), identifiant de connexion (`sAMAccountName` / `uid`), e-mail (`mail`), groupes (`memberOf`). Modèles « Active Directory » et « OpenLDAP » |
| Groupes | correspondance *groupe de l'annuaire (DN)* → *groupe Theia* (et donc ses droits par dossier) ; appartenance directe ; les ajouts manuels dans Theia ne sont jamais retirés |
| Fréquence | **une fois par jour par défaut** ; de 15 min à 7 jours ; « Synchroniser maintenant » à tout moment |
| Comptes absents | **Signaler** (par défaut : marqués « Absent de l'annuaire ») ou **Désactiver** (sessions fermées ; réactivés s'ils réapparaissent). Jamais supprimés. Seuil de protection (20 % par défaut) : si plus de comptes disparaissent d'un coup (base DN ou filtre modifiés par erreur), aucun n'est désactivé |

Validation à la saisie (champs signalés) puis **« Tester la connexion »** : connexion, chiffrement et certificat,
compte de service, recherche et attributs, avec un aperçu de 5 comptes ; chaque erreur est expliquée (port fermé,
nom introuvable, autorité inconnue ou certificat incomplet, nom absent du certificat, mauvais port pour LDAPS,
identifiants refusés, base DN introuvable, filtre refusé).

**Synchronisation** (worker indexer, fil `ldap-sync` ; verrou Redis : une seule à la fois, même à plusieurs) :

- correspondance par **identifiant stable** : relancer ne crée aucun doublon ; un renommage ou un déplacement
  dans l'annuaire met à jour le compte existant ;
- chaque compte est validé dans sa propre transaction : une **interruption** (service arrêté) laisse un état
  cohérent, l'exécution est marquée « Interrompue » et la suivante complète le reste (nouvel essai au plus tard
  une heure après un échec) ;
- les absences ne sont traitées qu'après une lecture **complète et sans erreur** de l'annuaire (jamais si elle
  échoue ou ne renvoie aucun compte) ;
- les **comptes locaux** (dont les administrateurs locaux) ne sont **jamais modifiés ni désactivés** ; un compte de
  l'annuaire dont l'identifiant ou l'e-mail est déjà pris par un compte local est signalé et ignoré ; un compte de
  l'annuaire nommé administrateur dans Theia est seulement signalé, jamais désactivé automatiquement ;
- « Synchroniser maintenant » est refusé (409) si une synchronisation est déjà en cours ou demandée.

Suivi : dernière exécution (date, déclenchement, résultat, comptes lus / créés / mis à jour / absents / désactivés,
groupes modifiés, erreurs par compte), historique et liste des comptes absents. Page Utilisateurs : badges
« Annuaire » et « Absent de l'annuaire », filtres correspondants. Audit : `ldap_config_updated` (noms des champs
changés, jamais de valeur secrète), `ldap_test`, `ldap_sync_requested`, `ldap_sync`, `ldap_user_created`,
`ldap_user_updated`, `ldap_user_disabled`, `login_directory_unavailable`.

**Connexion des comptes de l'annuaire** : avec leur mot de passe de l'annuaire, vérifié à chaque connexion par un
bind LDAP chiffré avec leur DN, puis relecture de leur propre entrée avec le filtre (compte sorti du périmètre ou
désactivé dans AD : refusé) ; aucun mot de passe de l'annuaire n'est stocké. Leur mot de passe ne se change ni ne se
réinitialise dans Theia. Annuaire injoignable : 503 « annuaire injoignable », les **comptes locaux restent
utilisables** (garder au moins un administrateur local). Synchronisation désactivée : connexion des comptes de
l'annuaire refusée.

Limites : appartenance aux groupes **directe** (groupes imbriqués d'AD non suivis) ; un seul annuaire ; un mot de passe
expiré ou « à changer à la prochaine ouverture de session » est à renouveler dans l'annuaire avant de pouvoir entrer dans Theia.

Essayé sur de vrais annuaires, en LDAPS et StartTLS : OpenLDAP (`tests/test_ldap_real.py`) et Active Directory, avec un contrôleur de
domaine Samba (`tests/test_ad_real.py` : 1 200 comptes, renommage, déplacement d'unité d'organisation, désactivation, groupes, mot de
passe changé ou expiré). Pas encore sur un domaine Windows Server : commencer par « Tester la connexion ».

### Groupes et droits hérités

Un **groupe** réunit des comptes qui ont besoin des mêmes accès : on lui attribue des accès sur des dossiers (mêmes niveaux et rôles que pour une personne : Interdit, Lecture seule, Modification, Dépôt, Gestion du dossier) et ses membres en héritent, **en plus de leurs accès directs**. Un compte peut appartenir à plusieurs groupes.

**Règles d'héritage** (appliquées par l'API, `mam/permissions.py`, dans cet ordre) :

| # | Règle |
|---|---|
| 1 | **Sources** : les accès attribués directement à la personne, et ceux de chacun de ses groupes. |
| 2 | **Par source**, l'accès attribué le plus proche du dossier s'applique (sur le dossier, sinon sur le parent le plus proche). Un « Interdit » attribué à un **groupe** sur un sous-dossier annule seulement ce que **ce groupe** donnait par héritage ; il n'affecte ni les autres groupes ni les accès directs. |
| 3 | **Cumul** : les droits des sources s'additionnent. Les rôles étant emboîtés (Lecture seule ⊂ Dépôt ⊂ Modification ⊂ Gestion), le résultat est **le rôle le plus permissif** parmi les sources — jamais un droit qu'aucune source ne donne seule. |
| 4 | **Conflit avec un Interdit direct** : si l'accès direct le plus proche de la personne est « Interdit », elle n'a **aucun accès** à ce sous-arbre, quels que soient ses groupes (exclusion individuelle explicite). Un accès direct autre qu'Interdit ne réduit pas ce qu'un groupe donne : pour restreindre un membre, lui attribuer « Interdit » ou le retirer du groupe. |
| 5 | Un groupe ne donne **jamais** le rôle d'administrateur global (attribut du compte). Les tokens d'API restent limités à leurs permissions et à leur sous-arbre, quels que soient les groupes. |
| 6 | Tout changement prend effet à la requête suivante : ajouter ou retirer un membre, supprimer un groupe, modifier un accès, déplacer un dossier. Les droits sont gardés en cache (ci-dessous), mais jamais au-delà d'un changement. |

**Cache des droits** (`mam/rights_cache.py`) : les droits d'un compte sur tous les dossiers servent à la recherche, aux listes, à l'arborescence, aux jobs et à l'ingest ; leur calcul grandit avec le nombre de dossiers (12 ms à 500 dossiers, 36 ms à 2 000). Ils sont calculés une fois par compte puis gardés dans Valkey (partagé par tous les processus de l'API) et en mémoire. Mémoire bornée : **une seule entrée par compte** (`mam:rights:{compte}`, la version est dans la valeur), réécrite à chaque recalcul, 15 min et 1 Mo au plus ; la première conception (une clé par version) a rempli Valkey au test de charge du 2026-12-19, corrigé le lendemain. Validité : numéro de version dans PostgreSQL (table `rights_version`, migration 0037), incrémenté **dans la transaction** de tout changement de dossier, d'accès direct ou de groupe, de groupe, de membre, ou des attributs `is_admin` / `is_active` d'un compte : le changement et la nouvelle version deviennent visibles ensemble. La détection porte sur toute écriture dans ces tables, quel que soit le code qui l'envoie (interface, API, synchronisation LDAP, CLI). Une connexion ne vide pas le cache. Les tokens d'API ne l'utilisent pas (limites propres) ; Valkey injoignable : calcul direct. Tests : `tests/test_rights_cache.py`.

Exemple : *Rédaction* a Modification sur Actualités et Interdit sur Actualités/Confidentiel ; *Direction* a Lecture seule sur Actualités. Un membre des deux lit Confidentiel (Direction) ; un membre de Rédaction seule ne le voit pas. Si une personne a un Interdit direct sur Confidentiel, elle ne le voit pas, même membre de Direction.

| Route | Accès |
|---|---|
| `GET /groups` | `groups.manage`, `users.manage`, ou responsable (« Gestion ») d'au moins un dossier (session) |
| `POST /groups`, `GET`/`PATCH`/`DELETE /groups/{id}` | `groups.manage` (session) ; nom unique (409) ; supprimer retire appartenances et accès du groupe |
| `PUT`/`DELETE /groups/{id}/members/{user_id}` | `groups.manage` (session) ; ajout idempotent ; garde-fous ci-dessous |
| `GET /users/{id}/access` | `users.manage` : droits effectifs du compte par dossier, avec leur **origine** (direct, groupe, hérité de quel dossier) et la **règle** appliquée (`single`, `union`, `direct_forbidden`, `admin`) |
| `GET /auth/me/access` | soi-même (session) : mes groupes et mes droits effectifs |

`GET /users` et `GET /auth/me` renvoient les groupes du compte. Toutes les opérations sont auditées (`group_created`, `group_updated`, `group_deleted`, `group_member_added/removed`, `group_grant_set/removed`, refus `access_denied`). Données : tables `groups`, `group_members`, `group_folder_grants` (migration 0020, ajouts seulement : les droits existants sont inchangés).

**Interface** : menu **Groupes** (`groups.manage`), présenté comme **Utilisateurs** : « Nouveau groupe » (boîte de dialogue), recherche (nom, description, sans casse ni accents), filtres avec compteurs (avec / sans membre, avec / sans accès), liste (membres, accès par dossier, date de modification) avec « Gérer » et un menu **Actions** (bouton, clic droit, touche Menu ou Maj+F10 : gérer, renommer, supprimer) ; **sélection multiple** (cases, Maj + clic, Ctrl/Cmd + clic, Ctrl/Cmd + A, Échap) et **suppression groupée** (confirmation nommant les groupes, membres concernés, mot « SUPPRIMER » à saisir, compte-rendu des échecs) ; fiche du groupe : nom, puis onglets Membres, Dossiers, Pages et actions ; états de chargement, liste vide, aucun résultat et erreur avec « Réessayer » ; tableau adapté aux écrans étroits ; **Dossiers et droits** affiche et modifie aussi les accès des groupes sur un dossier ; **Utilisateurs** montre les groupes de chaque compte et l'action **Droits…** (onglets Dossiers : accès et origine ; Pages et actions) ; **Mon compte** affiche « Mes groupes et mes droits ». Tests : `tests/test_groups.py`, parcours e2e « Groupes ».

### Droits sur les outils et les actions

En plus des accès aux dossiers, chaque compte a des **droits sur les outils** (« voir » / « gérer » une page et ses
actions) et des **droits d'action sur les médias**. Ils s'attribuent **directement à un compte** ou **à un groupe**
(ses membres les ont aussi) ; les droits effectifs sont l'**union** des deux. Un administrateur global les a tous.
Catalogue : `mam/capabilities.py` (servi par `GET /capabilities`).

| Outil | Droit | Ouvre |
|---|---|---|
| Ingest | `ingest.view` | page Ingest : sources visibles (dossiers lisibles), adresse de connexion, enregistrements |
| | `ingest.manage` | créer, modifier, tester, démarrer/arrêter, supprimer une source (dossier cible : droit de dépôt requis), relancer un enregistrement, flux MXL de l'ingest |
| | `ingest.record` | **● REC / ■ STOP** d'une source SRT et **planification** des enregistrements (droit de dépôt sur le dossier de destination, ou sur le dossier du média planifié, aussi requis). Non attribué par défaut : à donner aux opérateurs d'enregistrement (administrateurs : toujours) |
| MXL | `mxl.view` / `mxl.manage` | page MXL, aperçu en direct / domaine, enregistrements MXL |
| Stockage | `storages.view` | page Stockage (tous les stockages, parcours, historique des scans) |
| | `storages.scan` | « Indexer maintenant » |
| | `storages.manage` | ajouter, modifier, tester, connecter, supprimer ; paramètres de connexion |
| Workflows | `workflows.view` | page Workflows : workflows, exécutions et leurs étapes |
| | `workflows.manage` | créer, modifier, activer, supprimer des workflows ; les lancer, relancer ou annuler une exécution. Les actions s'exécutent avec les droits du compte qui enregistre, revérifiés à chaque étape ([Workflows](workflows.md#droits)) |
| | `workflows.run` | lancer un workflow actif sur un média lisible, sans pouvoir le modifier (compris dans `workflows.manage`) ; les briques agissent avec les droits du propriétaire du workflow |
| | `workflows.approve` | valider ou refuser les jobs en attente de décision (brique « Validation par une personne ») ; lecture du média requise |
| Paramètres | `settings.manage` | format pivot, champs de métadonnées, conventions de nommage, hôtes d'API des workflows, variables globales `{const.*}` (lecture aussi avec `workflows.manage`), destinations SFTP / FTP / S3 des briques « Livrer » et « Archiver » et des sauvegardes de la base, serveurs TAMS (secrets en écriture seule), API TAMS, suppression des jobs ; carte « Sauvegardes de la base » : administrateurs seulement |
| Utilisateurs | `users.manage` | comptes (création, activation, mot de passe, suppression) et leurs droits |
| | `groups.manage` | groupes, membres et droits des groupes ; liste des comptes |
| Annuaire | `directory.manage` | synchronisation AD/LDAP : fréquence, règle des absents, correspondances de groupes ; serveur et recherche : administrateurs seulement |
| Activité | `activity.view` | page Activité (services, workers, files, FFmpeg) |
| Audit | `audit.view` | journal d'audit |

| Action sur les médias | Droit | Droit du dossier aussi requis |
|---|---|---|
| Télécharger l'original, ses versions et le format pivot | `assets.download` | lecture |
| Send to | `assets.send` | lecture du média ; destination : stockage de playout **choisi** pour le compte ou un de ses groupes, ou dont le dossier permet le dépôt |
| Classer en lecture seule | `assets.classify` | modification sur le dossier d'origine ; **lecture** suffit sur le dossier cible (sinon modification) |
| Relancer indexation, vignette, proxy, pivot | `jobs.retry` | modification |
| Retirer un job de la page Jobs | `jobs.remove` | suppression |
| Supprimer des médias | `assets.delete` | suppression |

Un droit d'action **n'ouvre jamais** un dossier : il s'ajoute au droit du dossier, ne le remplace pas. L'aperçu
(vignette, proxy) ne demande que la lecture.

**Stockages de playout pour « Send to »** : dans l'éditeur des droits (compte ou groupe), sous « Send to », on coche
les stockages de playout (étiquette `ply`) autorisés. Ils s'ajoutent à ceux dont le dossier permet le dépôt (règle
d'avant, conservée) et ne donnent **aucun accès** au dossier du stockage ni à ses fichiers. Il faut toujours le droit
`assets.send`. Tables `user_send_targets`, `group_send_targets` (migration 0031, ajout seulement).

**Classer en lecture seule** (`assets.classify`, non attribué par défaut) : déposer un média dans un dossier où l'on
n'a que la lecture, depuis un dossier où l'on a la modification. On ne peut pas l'en ressortir sans la modification
sur ce dossier ; un dossier Interdit reste invisible (404).

**Comptes existants et nouveaux comptes** : la migration 0030 donne à chaque compte non administrateur
`ingest.view`, `activity.view` et toutes les actions sur les médias, c'est-à-dire exactement son accès d'avant
(les outils de gestion étaient réservés aux administrateurs). Tout compte créé ensuite (interface, API,
synchronisation AD) reçoit le même jeu, modifiable ; un administrateur rétrogradé aussi.

**Tokens d'API** : les droits d'action et les consultations `ingest.view` / `activity.view` passent par un token,
toujours dans la limite de ses permissions (`read`, `edit`…) ; les autres outils exigent une session. La permission
de token `users` demande `users.manage`.

**Pas d'élévation de privilège** (`mam/api/capability_routes.py`) : une personne qui n'est pas administrateur
- n'attribue ni ne retire que des droits qu'elle a elle-même, et ne modifie pas ses propres droits ;
- ne modifie ni ne supprime un administrateur, ni un compte qui a des droits qu'elle n'a pas ;
- ne choisit ou ne retire que des stockages « Send to » vers lesquels elle peut elle-même envoyer ;
- n'ajoute un membre qu'à un groupe dont les droits, les stockages « Send to » et les **accès aux dossiers** sont inclus dans les
  siens (compte créé et correspondance de l'annuaire compris), et ne s'ajoute à aucun groupe ;
- ne fixe pas le mot de passe d'un compte qui accède à des dossiers qui lui sont fermés ;
- ne change ni le serveur, ni le compte de service, ni la recherche, ni les attributs de l'annuaire (`directory.manage` : fréquence,
  règle des absents, correspondances, synchronisation) : qui choisit l'annuaire choisit qui se connecte ;
- ne nomme personne administrateur (seul un administrateur le fait).
Refus : 403, audité `access_denied` (raisons `capability_missing`, `capability_not_held`, `target_is_admin`,
`target_more_privileged`, `target_more_folders`, `storage_not_held`, `self_capabilities`, `self_group_join`, `group_more_privileged`,
`group_more_folders`, `admin_required`).

**Secrets enregistrés** : changer de serveur (annuaire, stockage SMB, API, destination, notification) demande de ressaisir le
mot de passe ; il n'est jamais envoyé à une autre adresse que celle pour laquelle il a été saisi.

| Route | Accès |
|---|---|
| `GET /capabilities` | connecté : catalogue |
| `GET /auth/me` | `capabilities` : mes droits effectifs |
| `GET`/`PUT /users/{id}/capabilities` | `users.manage` : droits directs (liste complète), `send_storages` (stockages choisis ; absent : inchangés) ; réponse : droits et stockages effectifs avec leur origine |
| `GET /capabilities/send-storages` | `users.manage` ou `groups.manage` : stockages de playout proposables |
| `PUT /groups/{id}/capabilities` | `groups.manage` (session), avec `send_storages` ; `GET /groups/{id}` renvoie `capabilities` et `send_storages` |
| `GET /users/{id}/access`, `GET /auth/me/access` | ajout de `capabilities` : `[{key, sources: [{type: admin\|direct\|group, id, name}]}]` |

Changements audités `capabilities_changed` (`added`, `removed`). Données : tables `user_capabilities`,
`group_capabilities` (migration 0030 ; retour arrière : tables supprimées). **Interface** : onglet « Pages et actions » de
« Droits… » dans le menu d'un compte (Utilisateurs) et de la fiche d'un groupe ; une ligne par outil avec un niveau
(Aucun accès, Voir, Gérer) et ses droits particuliers à cocher ; un droit venant d'un groupe est marqué « par le groupe X » et
ne se retire pas ici ; ce que l'on n'a pas soi-même n'est pas modifiable ; confirmation avant d'en retirer. La navigation, les pages et les boutons (télécharger, relancer,
supprimer, Send to, menus contextuels, actions groupées) suivent ces droits ; l'API refait toujours le contrôle.
Tests : `tests/test_capabilities.py`, `tests/test_migrations.py::test_0030…`, `tests/ui/services.test.mjs`.

### Audit

Table `audit_events` (sans clé étrangère, pour survivre aux suppressions) et ligne de log `event=audit` pour chaque événement. Chaque événement est validé dans sa propre transaction. Si l'écriture en base échoue, la requête continue et la ligne de log reste.

Actions enregistrées :
- connexion : `login`, `login_failed`, `login_blocked`, `logout`, `session_revoked`, `password_changed`, `password_change_failed` ;
- utilisateurs : `user_created`, `user_updated`, `user_deleted` (identifiant seulement, jamais l'e-mail) ;
- tokens : `token_created`, `token_revoked` ;
- dossiers et droits : `folder_created`, `folder_renamed`, `folder_deleted`, `grant_set`, `grant_removed` ;
- médias : `asset_uploaded` ;
- droits sur les outils : `capabilities_changed` ;
- refus : `access_denied`.

`outcome` vaut `denied` pour les refus. Aucune rétention automatique pour l'instant.

### Tokens d'API

Pour les scripts et intégrations. Création depuis une session de connexion :

```bash
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' localhost:8000/tokens \
  -d '{"name":"import nocturne","scopes":["upload"],"expires_in_days":30}'
# → {"token":"mam_pat_…", "prefix":"mam_pat_AbCd", ...}   la valeur n'est plus jamais affichée
curl -H "Authorization: Bearer mam_pat_…" -F title=… -F file=@… localhost:8000/assets
```

- Permissions : `read` (consulter, rechercher), `upload` (déposer), `edit`, `delete`. `edit` et `delete` serviront aux routes de modification et de suppression.
- Les droits effectifs sont ceux du token, limités à ceux de son propriétaire. Aucune permission ne donne les droits d'administration.
- Un token ne peut pas gérer le compte : `/tokens`, `/auth/sessions`, `/auth/password`, `/auth/logout` et `/users` exigent une session (403 avec un token). Seul `/auth/me` est accepté.
- Expiration obligatoire : **1 an au plus** (`API_TOKEN_MAX_DAYS`, 365 par défaut, réglable à la baisse ; limites lues par `GET /tokens/policy`). Révocation immédiate. Un token est aussi refusé dès que son propriétaire est désactivé.
- Changer son mot de passe ne révoque **pas** ses tokens : en cas de compromission, les révoquer avec `DELETE /tokens/{id}`.
- Stockage : seul le SHA-256 est conservé. `prefix` (12 premiers caractères) sert seulement à reconnaître un token.
- Audit : `token_created`, `token_revoked`, `access_denied` (`scope_missing`, `session_required`), avec `token_id`, jamais la valeur.
- `root_folder_id` (optionnel) limite le token à un sous-arbre. Le dossier doit être visible par le créateur. Supprimer ce dossier supprime le token.

Sécurité :
- Mots de passe hachés avec scrypt, sel aléatoire. Jetons de session aléatoires, dont seul le SHA-256 est stocké.
- Désactiver un compte ou réinitialiser son mot de passe révoque toutes ses sessions.
- Un administrateur ne peut pas se désactiver ni se retirer les droits.
- Limitation des tentatives (identifiant du compte haché dans Redis : un seul compteur, que l'on saisisse l'identifiant ou l'e-mail) : `LOGIN_MAX_FAILURES_ACCOUNT` échecs par compte **depuis une même IP** (quelqu'un qui connaît un identifiant ne bloque pas son titulaire depuis une autre machine), `LOGIN_MAX_FAILURES_IP` par IP, et 10 × `LOGIN_MAX_FAILURES_ACCOUNT` par compte toutes IP confondues (attaque répartie). L'IP est celle de la connexion : derrière un proxy, lancer uvicorn avec `--proxy-headers --forwarded-allow-ips=<adresse du proxy>`, jamais `*` (tout client choisirait son IP). Redis indisponible : la connexion est refusée (503).
- Audit : lignes de log `event=audit` (`login`, `login_failed`, `login_blocked`, `logout`, `session_revoked`, `password_changed`, `user_created`, `user_updated`, `access_denied`), avec identifiants d'utilisateur et de session, jamais de mot de passe, de jeton ni d'e-mail. Une table d'audit est prévue à l'étape 15.
