# Utilisateurs et droits

[← Retour au README](../README.md)

Qui peut se connecter à Theia, et ce que chacun peut y faire.

- [Comment les droits fonctionnent](#comment-les-droits-fonctionnent)
- [Comptes](#comptes) et [connexion](#connexion-et-sessions)
- [Dossiers](#dossiers-et-permissions)
- [Groupes](#groupes-et-droits-hérités)
- [Outils et actions](#droits-sur-les-outils-et-les-actions)
- [Annuaire AD/LDAP](#annuaire-adldap-synchronisation-des-comptes)
- [Tokens d'API](#tokens-dapi)
- [Journal d'audit](#audit)

## Comment les droits fonctionnent

Deux sortes de droits se combinent :

| Question | Droit | Exemple |
|---|---|---|
| **Quels médias ?** | l'accès au **dossier** | Modification sur « Actualités » |
| **Quelles pages et actions ?** | les droits sur les **outils et actions** | voir Ingest, envoyer au playout |

Les deux sont nécessaires : télécharger un original demande la lecture du dossier **et** le droit de télécharger. Chacun se donne à une
personne ou à un groupe. Un **administrateur** a tous les droits, en session.

Un nouveau compte ne voit aucun dossier tant qu'on ne lui a pas donné d'accès. Tout changement s'applique dès la requête suivante, et l'API
refait chaque contrôle, quoi que montre l'interface.

## Comptes

### Premier administrateur

Au premier démarrage, l'interface demande un **code d'installation**, puis un identifiant et un mot de passe. Le code prouve l'accès au serveur ; il
s'affiche à la fin de `scripts/install.sh`, ou avec :

```bash
docker compose exec api python -m mam.cli setup-code   # Compose
scripts/swarm.sh setup-code                            # Swarm, sur un nœud qui exécute mam_api
```

La page se ferme définitivement dès qu'un administrateur existe. Theia ne crée jamais de compte par défaut et refuse les mots de passe connus.

### Autres comptes

- Un administrateur les crée dans **Utilisateurs**, ou l'[annuaire](#annuaire-adldap-synchronisation-des-comptes) les fournit.
- Un mot de passe donné ou réinitialisé par un administrateur **doit être changé à la première connexion**.
- L'**identifiant** a 2 à 64 caractères (lettres sans accent, chiffres, `.` `_` `-` `@`). L'adresse e-mail est facultative ; on peut se connecter
  avec l'un ou l'autre.
- Supprimer un compte efface ses sessions, ses tokens et ses accès. Ses médias restent. On ne peut supprimer ni son propre compte, ni le dernier
  administrateur actif.

**Plus aucun accès administrateur ?** `python -m mam.cli create-user <identifiant> --admin` en crée un depuis le serveur. À réserver à ce cas.

### Connexion et sessions

- Désactiver un compte ou réinitialiser son mot de passe ferme toutes ses sessions. Changer son propre mot de passe ferme les autres.
- **Paramètres → Connexions** permet une seule session par compte : une connexion ferme alors la précédente.
- **Essais limités** : par compte depuis une même adresse IP (`LOGIN_MAX_FAILURES_ACCOUNT`), par IP (`LOGIN_MAX_FAILURES_IP`), et par compte toutes IP
  confondues. Un administrateur rend l'accès sans attendre : Utilisateurs → Actions → **Débloquer la connexion**.
- Derrière un autre proxy que celui fourni, lancer uvicorn avec `--proxy-headers --forwarded-allow-ips=<adresse du proxy>`, **jamais `*`** : un client
  choisirait son adresse.
- Mots de passe hachés avec scrypt ; seule l'empreinte des jetons est gardée.

### Double authentification

**Désactivée par défaut.** Paramètres → Connexions → **Double authentification** : au choix de chacun, obligatoire pour les administrateurs, ou pour
tous. Le changement vaut à la prochaine connexion.

- Un code à 6 chiffres d'une application du téléphone (TOTP : Aegis, FreeOTP, Google ou Microsoft Authenticator…) s'ajoute au mot de passe Theia ou
  de l'annuaire. Un code ne sert qu'une fois ; un code faux compte comme un essai raté.
- Chacun l'active dans **Mon compte** et reçoit 10 codes de secours à usage unique. Si elle est obligatoire, rien d'autre n'est possible avant.
- **Téléphone perdu** : un code de secours, ou un administrateur dans Utilisateurs → Actions → **Retirer la double authentification**. Plus aucun
  administrateur : `python -m mam.cli reset-two-factor <identifiant>` sur le serveur.
- Tokens d'API et comptes d'entreprise non concernés. La clé est chiffrée avec `MAM_SECRET_KEY` : si cette clé change, seuls les codes de secours marchent.

### Compte d'entreprise (OpenID Connect)

**Désactivé par défaut.** Paramètres → Connexions → **Compte d'entreprise** ajoute un bouton à la page de connexion (Keycloak, Authentik, Microsoft
Entra ID, Google Workspace…). Le mot de passe Theia reste possible : **garder un administrateur local**.

1. Chez le fournisseur, créer une application web confidentielle et y déclarer l'**adresse de retour** affichée par Theia
   (`https://<adresse de Theia>/auth/oidc/callback`, d'après `MAM_PUBLIC_URL`).
2. Dans Theia, saisir l'adresse du fournisseur, l'identifiant et le secret du client, puis activer. Le fournisseur est interrogé avant d'enregistrer.

- **Nouveau compte** : créé à la première connexion, sans aucun droit, jamais administrateur. Décocher pour n'accepter que les comptes déjà rattachés.
- **Compte existant de même identifiant** : refusé, sauf si le rattachement est coché. À éviter si chacun choisit son identifiant chez le fournisseur.
  Un administrateur n'est jamais rattaché.
- **Groupes** : un groupe du fournisseur donne un groupe Theia, revu à chaque connexion ; les ajouts faits à la main restent.
- La double authentification est celle du fournisseur, y compris pour un compte Theia rattaché.
- Désactiver une personne chez le fournisseur bloque ses prochaines connexions, pas une session ouverte : la désactiver aussi dans Theia pour
  la couper tout de suite.
- Sécurité : code d'autorisation avec PKCE, `state` et `nonce` ; signature du jeton vérifiée ; HTTPS obligatoire, certificat interne accepté.

**Limites** : un seul fournisseur ; se déconnecter de Theia ne déconnecte pas du fournisseur ; essayé avec un fournisseur simulé, pas encore avec un
fournisseur du commerce.

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"…"}' | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -H "Authorization: Bearer $TOKEN" localhost:8000/auth/me
```

| Réponse | Cause |
|---|---|
| 401 | identifiants refusés, session expirée ou révoquée, compte désactivé |
| 403 | mot de passe à changer, droit manquant, ou route qui exige une session |
| 429 | trop d'échecs (attendre `Retry-After`) |
| 503 | Redis indisponible : la connexion est refusée, faute de pouvoir compter les essais |

## Dossiers et permissions

Chaque média est dans un dossier (`Médias` par défaut), et suit ses droits partout : recherche, fiche, fichiers, jobs, envois.

| Accès | Ce qu'il permet |
|---|---|
| **Interdit** | rien : le dossier et ses médias sont invisibles, même en recherche |
| **Lecture seule** | consulter, chercher, lire les médias |
| **Dépôt** (rôle avancé) | en plus : déposer, sans modifier |
| **Modification** | en plus : modifier, relancer les traitements, organiser les sous-dossiers ; **pas** supprimer un média |
| **Gestion** (rôle avancé) | tout : supprimer, gérer le dossier et ses accès |

**Héritage.** Un sous-dossier reprend l'accès de son parent, sauf si un accès lui est donné directement. « Interdit » sur un sous-dossier est donc une
exception. Sans aucun accès donné : Interdit.

### Organiser les dossiers

| Action | Droit nécessaire |
|---|---|
| Créer un sous-dossier | Modification sur le parent ; à la racine : administrateur |
| Renommer | Gestion, ou Modification sur le dossier et son parent |
| Supprimer | même droit ; le dossier doit être **vide**, et ne servir ni à un ingest ni à un stockage |
| Donner des accès | Gestion |
| Déplacer un média | Modification sur les deux dossiers |

- Deux dossiers du même endroit ne peuvent pas porter le même nom, majuscules ou non.
- Déplacer un média ne change que son classement : le fichier ne bouge pas. Theia prévient si le déplacement change qui peut le voir.
- Un dossier entier se déplace avec la brique de workflow **Déplacer un dossier**.

## Groupes et droits hérités

Un **groupe** réunit des personnes qui ont besoin des mêmes droits. Un compte peut être dans plusieurs groupes.

1. Les droits d'un groupe **s'ajoutent** à ceux de la personne et de ses autres groupes : le plus permissif l'emporte.
2. « Interdit » donné à un **groupe** n'annule que ce que ce groupe donnait.
3. « Interdit » donné **directement à une personne** l'emporte sur tous ses groupes.
4. Un groupe ne rend jamais administrateur.

> *Rédaction* a Modification sur Actualités et Interdit sur Actualités/Confidentiel. *Direction* a Lecture seule sur Actualités. Un membre des deux groupes lit
> Confidentiel, grâce à Direction ; un membre de Rédaction seule ne le voit pas. Une personne avec un Interdit direct ne le voit jamais.

**Utilisateurs → Droits…** montre les accès réels d'un compte et leur origine ; **Mon compte** montre les siens.

## Droits sur les outils et les actions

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
| Conduites | `rundowns.view` / `rundowns.edit` | page Conduites / associer un média à une vidéo attendue |
| Paramètres | `settings.manage` | format pivot, champs de métadonnées, conventions de nommage, hôtes d'API des workflows, variables globales `{const.*}`, logos et profils d'encodage (lecture aussi avec `workflows.manage`), destinations SFTP / FTP / S3 des briques « Livrer » et « Archiver » et des sauvegardes de la base, serveurs TAMS (secrets en écriture seule), API TAMS, suppression des jobs ; carte « Sauvegardes de la base » : administrateurs seulement |
| Utilisateurs | `users.manage` | comptes (création, activation, mot de passe, suppression) et leurs droits |
| | `groups.manage` | groupes, membres et droits des groupes ; liste des comptes |
| Annuaire | `directory.manage` | synchronisation AD/LDAP : fréquence, règle des absents, correspondances de groupes ; serveur et recherche : administrateurs seulement |
| Activité | `activity.view` | page Activité (services, workers, files, FFmpeg) |
| | `stats.view` | onglet Statistiques : heures ingérées, livrées et stockées, passages à l'antenne (tous dossiers confondus) |
| Audit | `audit.view` | journal d'audit |

| Action sur les médias | Droit | Droit du dossier aussi requis |
|---|---|---|
| Télécharger l'original, ses versions et le format pivot | `assets.download` | lecture |
| Send to | `assets.send` | lecture du média ; destination : stockage de playout **choisi** pour le compte ou un de ses groupes, ou dont le dossier permet le dépôt |
| Archiver, restaurer | `assets.archive` | modification ; dépôt pour restaurer un subclip. Destination SMB/NFS : dépôt sur son dossier |
| Classer en lecture seule | `assets.classify` | modification sur le dossier d'origine ; **lecture** suffit sur le dossier cible (sinon modification) |
| Relancer indexation, vignette, proxy, pivot | `jobs.retry` | modification |
| Retirer un job de la page Jobs | `jobs.remove` | suppression |
| Supprimer des médias | `assets.delete` | suppression |

Un droit d'action **n'ouvre jamais** un dossier : il s'ajoute au droit du dossier. Voir la vignette et le proxy ne demande que la lecture.

**À savoir**

- Un nouveau compte reçoit `ingest.view`, `activity.view` et les actions courantes sur les médias ; `ingest.record`, `assets.classify`, `assets.archive` et les droits des conduites sont à donner.
- **Send to** : on coche les stockages de playout autorisés pour un compte ou un groupe. Cela ne donne aucun accès aux fichiers du stockage.
- **Classer en lecture seule** : déposer un média dans un dossier où l'on n'a que la lecture. On ne peut pas l'en ressortir ensuite.

### Pas d'élévation de privilège

Une personne qui gère les comptes sans être administrateur ne peut pas :

- donner ou retirer un droit, un stockage ou un accès à un dossier qu'elle n'a pas elle-même ;
- modifier ses propres droits, ni rejoindre un groupe ;
- toucher à un administrateur, ou à un compte plus puissant qu'elle ;
- fixer le mot de passe d'un compte qui voit des dossiers qu'elle ne voit pas ;
- changer le serveur ou la recherche de l'annuaire ;
- nommer un administrateur.

**Secrets enregistrés** : changer l'adresse d'un serveur (annuaire, stockage, API, destination) demande de ressaisir son mot de passe. Il n'est jamais envoyé à
une autre adresse que celle pour laquelle il a été saisi.

## Annuaire AD/LDAP (synchronisation des comptes)

**Administration → Annuaire AD/LDAP** (`directory.manage` ; serveur et recherche : administrateurs). La page guide en cinq étapes, avec un exemple par
champ et **Tester la connexion**, qui montre 5 comptes trouvés ou explique quoi corriger.

| Étape | À savoir |
|---|---|
| 1. Serveur | **LDAPS** (636) ou **StartTLS** (389), jamais en clair. Le nom doit figurer dans le certificat ; une autorité interne se fournit en PEM |
| 2. Compte de service | lecture seule. Son mot de passe est chiffré en base avec `MAM_SECRET_KEY` et jamais réaffiché |
| 3. Utilisateurs | choisir le type d'annuaire (Active Directory, OpenLDAP) applique le filtre et les attributs conseillés |
| 4. Groupes (facultatif) | un groupe de l'annuaire correspond à un groupe Theia ; les ajouts manuels sont conservés |
| 5. Synchronisation | une fois par jour par défaut, de 15 min à 7 jours, ou **Synchroniser maintenant** |

**Comptes absents de l'annuaire** : signalés (par défaut) ou désactivés, jamais supprimés. Si plus de 20 % des comptes disparaissent d'un coup, aucun n'est
désactivé : c'est sans doute une erreur de réglage.

**Connexion** : le mot de passe est vérifié par l'annuaire à chaque connexion et n'est jamais stocké. Il ne se change pas dans Theia.

**Garanties**

- Les comptes locaux ne sont jamais modifiés. **Garder au moins un administrateur local** : si l'annuaire est injoignable, seuls les comptes locaux entrent.
- Un compte renommé ou déplacé dans l'annuaire est reconnu : pas de doublon.
- Un compte de l'annuaire dont l'identifiant est déjà pris par un compte local est signalé et ignoré.
- Une synchronisation interrompue laisse un état cohérent ; la suivante complète.

**Limites** : un seul annuaire ; groupes imbriqués non suivis ; un mot de passe expiré se renouvelle dans l'annuaire. Essayé avec OpenLDAP et un domaine Samba
de 1 200 comptes, pas encore avec Windows Server.

## Tokens d'API

Pour les scripts. Un token se crée dans **Mon compte**, ou depuis une session :

```bash
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' localhost:8000/tokens \
  -d '{"name":"import nocturne","scopes":["upload"],"expires_in_days":30}'
# → {"token":"mam_pat_…", …}   la valeur n'est plus jamais affichée
```

| Permission | Permet |
|---|---|
| `read` | consulter, chercher, lire les fichiers |
| `upload` | déposer |
| `edit` | modifier, relancer |
| `delete` | supprimer |
| `users` | lister et créer des comptes, jamais d'administrateur (token créé par un administrateur) |

- Un token n'a jamais plus de droits que son propriétaire, et jamais les droits d'administration. `root_folder_id` le limite à un dossier.
- Il expire au bout d'un an au plus (`API_TOKEN_MAX_DAYS`) ; il est refusé dès que son propriétaire est désactivé.
- ⚠ Changer son mot de passe ne révoque **pas** ses tokens : en cas de doute, les révoquer dans Mon compte.
- La gestion du compte, des groupes et de la plupart des outils exige une session.

## Audit

Chaque action sensible est enregistrée : connexions, comptes, tokens, dossiers et droits, médias, réglages et refus. Le journal ne contient ni mot de passe, ni
jeton, ni valeur de métadonnée, et il survit à la suppression de ce qu'il décrit.

- **Lire** : **Activité → Journal** (`audit.view`), ou Grafana, tableau « Theia — Logs ».
- **Conservation** : `AUDIT_RETENTION_DAYS` jours (90 par défaut, 0 : sans limite), en base comme dans Loki.

## Pour les développeurs

| Sujet | Où |
|---|---|
| Routes et droit exigé par chacune | `/docs` sur l'instance |
| Calcul des droits | `mam/permissions.py` ; catalogue des outils : `mam/capabilities.py` (`GET /capabilities`) |
| Droits effectifs et leur origine | `GET /users/{id}/access`, `GET /auth/me/access` |
| Cache des droits | `mam/rights_cache.py` : une entrée par compte dans Valkey, invalidée par une version changée dans la même transaction que les droits |
| Accès par l'API | `PUT /folders/{id}/grants/{user_id}` avec `level` (`forbidden`, `read_only`, `modify`) ou `role` (`none`, `reader`, `contributor`, `editor`, `manager`) |
| Tests | `test_folder_levels.py`, `test_groups.py`, `test_capabilities.py`, `test_isolation.py` (toute route sans protection le fait échouer), `test_ldap_real.py`, `test_ad_real.py` |
