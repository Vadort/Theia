# Interface web

[← Retour au README](../README.md)

Les écrans de Theia, qui peut les ouvrir et ce qu'on y fait, puis la langue, les raccourcis clavier, la sécurité et
l'accessibilité.

- [Ouvrir l'interface](#ouvrir-linterface)
- [Les écrans](#les-écrans)
- [Raccourcis clavier](#raccourcis-clavier)
- [Langue de l'interface](#langue-de-linterface)
- [Sécurité](#sécurité), [accessibilité](#accessibilité) et [limites](#limites)
- [Pour les développeurs](#pour-les-développeurs)

## Ouvrir l'interface

| Environnement | Adresse |
|---|---|
| Compose | `http://localhost:8000/` |
| Docker Swarm, local | `http://IP_DU_NŒUD:8000/` |
| Docker Swarm, production | `https://MAM_HOST/`, et `https://IP_DU_MANAGER/` si l'accès par adresse IP est gardé |

Au premier démarrage, la page **Configuration initiale** crée le premier administrateur. Il crée ensuite les autres
comptes (**Utilisateurs**), puis donne les accès dossier par dossier (**Dossiers → Gérer les accès**).

L'interface ne montre que les actions permises, et l'API revérifie chaque droit : un bouton masqué n'est jamais la seule
protection. Le détail des droits est dans [access-control.md](access-control.md).

## Les écrans

| Écran | Qui y a accès |
|---|---|
| [Accueil](#accueil), [Médias](#médias), [Dossiers](#dossiers), [Jobs](#jobs), [Mon compte](#mon-compte) | toute personne connectée, pour les médias et dossiers qu'elle peut lire |
| [Fiche média](#fiche-média) | droit `read` sur le dossier |
| [Déposer](#déposer) | droit `upload` sur au moins un dossier |
| [Workflows](#workflows) | `workflows.view` ; créer et modifier : `workflows.manage` ; brique Script : administrateur |
| [Conduites](#conduites) | `rundowns.view` ; associer un média : `rundowns.edit` ; seulement si une rédaction est déclarée |
| [Ingest](#ingest) | `ingest.manage`, ou `ingest.view` avec le droit de dépôt sur le dossier |
| MXL | `mxl.view` ; voir [ingest.md](ingest.md#ingest-mxl-media-exchange-layer--bêta) |
| [Stockage](#stockage) | `storages.view` ; indexer : `storages.scan` ; gérer : `storages.manage` |
| [Activité](#activité) | `activity.view` ; onglet Statistiques : `stats.view` ; onglet Journal : `audit.view` |
| [Utilisateurs](#utilisateurs), Groupes, Annuaire | selon les droits d'administration |
| Dossiers et droits | administrateurs et responsables de dossier |
| [Paramètres](#paramètres) | `settings.manage` |

### Éléments communs

- **Barre latérale** : les pages de production, puis celles d'administration. À côté de Jobs et de Workflows, une
  pastille bleue compte ce qui est en cours ou en attente ; rouge, il ne reste que des échecs.
- **Barre supérieure** : recherche de médias (touche `/`), **Déposer**, Mon compte, déconnexion.
- **Thème** : sombre par défaut, clair ou automatique.
- **Listes de choix** : taper du texte filtre les choix, sans tenir compte des accents ni des majuscules. Sur un écran
  tactile, le menu du téléphone est gardé.
- **Aide des raccourcis** : touche `?`.

### Accueil

- **En haut** : nombre de traitements en échec, en cours, en attente et terminés aujourd'hui, et état des services.
- **Reprendre** : vos cinq derniers médias ouverts. Un clic reprend la lecture là où vous vous étiez arrêté, sur n'importe quel
  poste. Cette liste est personnelle : personne d'autre ne la voit dans Theia, administrateurs compris. Les 30 derniers sont gardés.
- **Traitements** en cours avec leur avancement : proxys, envois, briques de workflow.
- **Dépôts des 7 derniers jours**, subclips exclus.
- **À traiter** : validations demandées par un workflow, à accepter ou refuser sur place, et jobs en échec à relancer.
- **Derniers arrivés** : les cinq derniers médias.

La page s'actualise toute seule.

### Médias

**Chercher et filtrer**

- Bouton à côté de chaque **ID** : le copier d'un clic (médiathèque, fiche, jobs, workflows, conduites).
- Recherche par titre, nom de fichier ou **ID** ; filtres par type (vidéo, audio, subclip, projet) et par statut, tri.
- **Entrée** lance la recherche depuis n'importe quel champ, listes de la recherche avancée comprises (**Espace** ouvre la liste).
- **Recherche avancée** : des critères « champ, condition, valeur », tous obligatoires. Par exemple « Type *n'est pas* Subclip » et
  « Résolution *au moins* Full HD ».
  - *est*, *n'est pas* : type, statut, mot-clé, émission, auteur, lieu, champs ajoutés par l'administrateur ;
  - *contient*, *ne contient pas* : titre, nom de fichier ;
  - *égale à*, *différente de*, *plus grande que*, *plus petite que*, *au moins*, *au plus* : résolution, durée, taille du fichier ;
  - *à partir du*, *avant le* : date d'ajout, date de tournage.
- **Recherches enregistrées** : elles gardent tous les filtres, et peuvent déclencher un workflow.

**Parcourir**

- Affichage en liste ou en mosaïque, arborescence des dossiers à gauche. La flèche en haut de cette colonne, ou la touche **E**, la replie pour laisser plus de place
  aux médias ; le choix est gardé sur ce poste.
- **Panneau d'aperçu** : lecture du proxy sans quitter la liste. Un double-clic ouvre la fiche.
- Glisser un média sur un dossier le déplace (droit de modification sur les deux dossiers). Partir d'un média coché emporte toute la sélection. Les dossiers possibles
  sont en vert, la colonne repliée s'ouvre le temps du geste, et **Annuler le déplacement** remet chaque média dans son dossier d'origine.

**Billes affichées sur un média** (leur nom apparaît au survol ; un traitement en attente, en cours ou en échec reste écrit)

| Mention | Sens |
|---|---|
| Bille verte | média indexé, prêt |
| Bille bleue | **subclip**, extrait d'un autre média |
| Bille orange | **archivé** : l'original est dans une archive ; elle disparaît à la restauration |
| Repère du logiciel | projet de montage Premiere Pro, After Effects ou Resolve |
| Bille rouge | fichier source absent de son stockage au dernier scan (date dans l'infobulle) |

**Agir**

- **Clic droit** (ou touche Menu, Maj+F10) : ouvrir la fiche, relancer le proxy ou la vignette, voir les jobs du média.
  Rien n'est lancé en double ; remplacer un fichier déjà prêt demande une confirmation.
- **Sélection multiple** : déplacer ou supprimer plusieurs médias. Les médias sans droit de suppression sont signalés avant
  la confirmation, et chaque échec est détaillé après.

### Fiche média

**Lecteur**

- Timecode SMPTE à la cadence du fichier (25 i/s supposé, et signalé, si elle n'est pas connue).
- Barre de lecture avec la bulle du timecode visé, forme d'onde du son, volume retenu d'une fiche à l'autre.
- Marqueurs des workflows (défauts, plans…) tracés sous la barre : un clic va à l'instant.

À côté du lecteur : l'état des **Traitements** (chacun se relance sur sa ligne en cas d'échec) et les **Informations
techniques**.

**Envoyer vers un workflow** (droit `workflows.run`) lance un workflow sur ce média, sans attendre son déclencheur.

**Subclip** : *Retour au média d'origine* ouvre le média complet au début de l'extrait.

**Onglets** (le dernier choisi est gardé d'une fiche à l'autre)

| Onglet | Contenu |
|---|---|
| Métadonnées | informations de production et champs personnalisés ; modification avec le droit `edit` |
| Subclips et marqueurs | créer un extrait IN / OUT, l'envoyer, le lancer dans un workflow ; effacer les marqueurs |
| Transcription | texte minuté : cliquer une phrase va à ce moment, recherche dans le texte |
| Projet (fiche d'un projet de montage) | ses fichiers et ses LUT : déposer, télécharger, nouvelle version ([ingest.md](ingest.md#projets-de-montage)) |
| Fichiers | l'original et tout ce que Theia en a tiré (proxy, vignette, pivot, sous-titres, rapports…), avec leur chemin |
| Envois (Send to) | livraisons du média et leur état |
| Workflows | jobs de workflow du média, en cours et passés : étapes, durée, erreur ; annuler ou relancer (droit `workflows.manage`). Visible avec `workflows.view` |
| Versions | versions de l'original, chacune téléchargeable |
| Historique | qui a fait quoi sur le média, le plus récent d'abord |

**Barre d'actions** : télécharger l'original, archiver ou restaurer (droit `assets.archive`), déplacer, ouvrir le dernier rapport, relancer le traitement si l'indexation a
échoué, supprimer. Le titre se renomme sur place (Échap annule).

**Encadrés d'alerte**

- **Haute résolution manquante** : le fichier source n'a pas été trouvé sur son stockage. L'aperçu reste consultable et le
  média n'est pas supprimé.
- Le bouton **Archiver** ou **Restaurer** est toujours affiché avec le droit `assets.archive` ; grisé, il donne la raison au survol.
- **Archivé** : archive, chemin et date ; l'original revient avec le bouton **Restaurer**. Sur un subclip, **Restaurer l'extrait** ne
  rapatrie que son passage, dans un nouveau média.

### Déposer

Plusieurs fichiers à la fois, avec progression, annulation, nouvel essai et suivi jusqu'à l'indexation. **Déposer ici**, dans
un dossier, présélectionne ce dossier.

Une nouvelle version d'un média se dépose par l'API (`POST /assets/{id}/versions`) ; celle d'un projet de montage, depuis
l'onglet Projet de sa fiche.

### Dossiers

Arborescence et contenu des dossiers.

- Créer, renommer et supprimer un dossier : une action impossible est grisée, avec la raison.
- Déplacer des médias par glisser-déposer ou avec **Déplacer vers…** ; **Annuler le déplacement** revient en arrière.
- **Gérer les accès** (droit de gestion) : rôle de chaque utilisateur, avec des exceptions `none`.

### Jobs

Vignettes, proxys, formats pivot, envois et jobs de workflow, avec leur état, leur avancement et leur dernière erreur.

La colonne **Worker** donne le nœud qui a fait le job, « local » avec Docker Compose (vignettes, proxys, formats pivot, envois). Pour un job de workflow, le worker
est écrit sur chaque étape de traitement ; après un échec, c'est celui du dernier essai. « — » : job en attente, ou fait avant cette version.

| Action | Droit | Effet |
|---|---|---|
| Changer la **priorité** | `edit` et `jobs.retry` | Urgent, Élevé, Moyen ou Aucun ([workflows.md](workflows.md#priorité)) |
| **Relancer** un job, ou **les échecs affichés** | `edit` | jamais de relance en double |
| **Supprimer le job** (sauf dans la liste « Tous ») | `delete` | retire la ligne, garde le fichier produit ; un job en attente est annulé, un job en cours ne peut pas être supprimé |
| **Envoyer quand même** (Send to en échec) | envoi | livre le média au format pivot ([ingest.md](ingest.md#send-to-envoi-vers-le-playout)) |

### Workflows

- **Éditeur graphique** : briques, liens, sorties personnalisées, sortie « échec », nouvelles tentatives, variables. Les
  liens de la brique choisie sont en surbrillance.
- **Workflows** : lancer, modifier, activer ou désactiver, supprimer, **exporter** et **importer** en JSON. L'export ne
  contient ni la clé ni le secret d'un webhook ; un import arrive désactivé.
  La page rouvre le dernier workflow affiché sur ce navigateur.
- **Jobs du moteur** : étapes dépliables, rapports, relance, suppression, validations en attente. Un job est « en action »
  dès que le traitement commence ; avant, il est « en attente ». Fini, il est « réussi », « en échec » ou « abandonné ».
- **Webhook** : adresse à appeler, bouton Copier et exemple `curl`, pour les gestionnaires de workflows.

Le détail de chaque brique est dans [workflows.md](workflows.md).

### Ingest

- **Timeline des sources** : une ligne par source, enregistrements et créneaux planifiés sur un axe du temps.
- **● REC / ■ STOP** par source, et planification à la souris ou avec **Planifier un enregistrement**.
- **En direct** : une ligne par flux en cours (image, durée, débit, destination, volume, port, latence,
  chiffrement, adresse à copier, **■ STOP**). **Regarder** ouvre le petit
  lecteur en bas à droite, comme pour un média ; **Lire** dès que le média est créé.
- **Nouvelle source** : création guidée en trois étapes, **Tester la configuration** avant d'enregistrer.
- **Engrenage** à côté de **Planifier un enregistrement** : choisir une source pour modifier sa configuration, ou en créer une.
- Menu **⋯** d'une source, sur sa ligne : copier l'adresse, tester, modifier, démarrer / arrêter / redémarrer l'écoute, supprimer. Toute action qui couperait une réception
  demande une confirmation. La phrase secrète n'est jamais réaffichée.

Le détail est dans [ingest.md](ingest.md#ingest-de-flux-srt-et-rtmp).

### Stockage

- **Ajouter un stockage** SMB ou NFS en trois étapes, avec **Tester la connexion** avant d'enregistrer. Le mot de passe
  n'est jamais réaffiché.
- **Médias déjà archivés** : les médias trouvés arrivent comme archivés ([migration](ingest.md#reprendre-une-archive-existante)).
- **À gauche**, la liste : état de la connexion, espace libre (barre jaune dès 80 % occupés, rouge dès 90 %), médias indexés.
- **À droite**, le stockage choisi : emplacement, compte, version, droits constatés, état par nœud, indexation, surveillance.
- **Tester la connexion**, **Modifier** et **Parcourir** sont en haut du détail ; **Déconnecter** est dans le menu **⋯**.
  **Supprimer** n'est possible qu'une fois le stockage déconnecté ; un avertissement compte les originaux archivés qu'il contient.
- **Indexation** : une seule action principale selon l'état (indexer, mettre en pause, reprendre, relancer). Une pause garde
  les médias déjà trouvés.

Le détail est dans [ingest.md](ingest.md#stockages-smbnfs).

### Conduites

Les conduites de la rédaction, reçues en direct par [MOS](services.md#mos-gateway).

- La liste donne l'heure, la durée et les vidéos **prêtes** ou **à venir** de chaque conduite.
- Une conduite ouverte montre ses sujets dans l'ordre ; un clic sur une vidéo ouvre sa fiche.
- **Vidéos attendues** : celles qu'un journaliste a demandées et qui n'existent pas encore. **Associer un média** répond à la demande, et la
  rédaction voit la vidéo prête.

Réglage : **Paramètres → Échanges → Rédaction (MOS)**.

### Activité

En haut, **ce qui demande une attention**, ou « Tout fonctionne ». Puis trois onglets, actualisés toutes les 15 s :

| Onglet | Contenu |
|---|---|
| Travaux | en attente, en cours et en échec par sorte de travail ; conteneurs FFmpeg occupés ; carte graphique détectée, essais et bouton **Revérifier** (`settings.manage`) ; bilan des workflows sur 24 h |
| État du système | chaque service et chaque rédaction reliée : état, occupation, file de tâches, échecs des dernières 24 h |
| Journal | qui a fait quoi, avec filtres ; conservé `AUDIT_RETENTION_DAYS` jours (90 par défaut) |

**Statistiques.** Heures de média ingérées, livrées et stockées, mois par mois, pour tous les services ou un seul. Un service est un dossier
de premier niveau. « Ingéré » ne compte ni les subclips, ni les médias tirés d'un autre par un workflow. « Livré » compte les Send to et la
brique « Livrer ». Les chiffres sont mis à jour toutes les 10 minutes et restent justes après la suppression d'un média. Le stock est relevé
une fois par jour, à partir de la mise en service.

**Passages à l'antenne.** Médias diffusés sur la période choisie, avec le nombre de passages et la durée, à télécharger en CSV pour les
déclarations de droits. Voir [Journal de diffusion](media-processing.md#journal-de-diffusion). Sur la fiche d'un média déjà passé à l'antenne,
l'onglet « Antenne » donne chaque passage.

### Utilisateurs

- Recherche et filtres (actifs, désactivés, administrateurs, mot de passe à changer, jamais connectés).
- Création avec un mot de passe généré et des groupes.
- **Droits…** : onglet **Dossiers** (accès réels et leur origine) et onglet **Pages et actions** (aucun accès, voir, gérer).
- **Débloquer la connexion** : lève tout de suite l'attente « Trop de tentatives » d'une personne ; administrateurs seulement.
- Réinitialiser le mot de passe, désactiver, réactiver, supprimer. La suppression est définitive et demande de saisir
  « SUPPRIMER ».

Son propre compte et le dernier administrateur actif sont protégés. Un gestionnaire non administrateur ne peut modifier ni un
administrateur, ni un compte plus puissant, ni ses propres droits.

### Mon compte

Mot de passe, langue, sessions actives et **tokens d'API**. Un token a un nom, une durée (90 jours par défaut, 1 an au plus),
des permissions et, au choix, un dossier limite. Sa valeur n'est affichée qu'une fois ; une alerte apparaît 7 jours avant
son expiration.

C'est aussi là que se téléchargent les [panneaux Premiere Pro et After Effects](ingest.md#panneaux-premiere-pro-et-after-effects) et
l'[agent d'ingest](ingest.md#cartes-caméra--lagent-dingest) pour les cartes caméra (Windows, Linux).

### Paramètres

Les réglages sont rangés par rubrique, avec une **recherche d'un réglage**.

| Réglage | À quoi il sert |
|---|---|
| **Sessions** (administrateurs) | garder toutes les sessions d'un compte, ou fermer la précédente à chaque connexion |
| **Double authentification** (administrateurs) | désactivée, au choix, ou obligatoire ([access-control.md](access-control.md#double-authentification)) |
| **Compte d'entreprise** (administrateurs) | connexion OpenID Connect, désactivée par défaut ([access-control.md](access-control.md#compte-dentreprise-openid-connect)) |
| **HTTPS** (administrateurs) | activé, ou désactivé : Theia répond alors aussi en `http://` ([deployment.md](deployment.md#activer-ou-désactiver-https)) |
| **Suppression des jobs** | durée de conservation des jobs de workflow et des autres jobs (0 : toujours) ; les fichiers des médias restent |
| **Champs de métadonnées** | champs de la fiche : nom, type, valeurs proposées |
| **Profils d'encodage** | réglages de la brique « Transcoder », réutilisables ([workflows.md](workflows.md)) |
| **Conventions de nommage** | modèles de titre de la brique « Renommer (convention) » |
| **Boucles de workflows** | arrêt des workflows qui se relancent entre eux |
| **Logos** | images de la brique « Incrustation » |
| **Hôtes d'API** | serveurs que la brique « Appel d'API » peut joindre |
| **TAMS** | activer l'API en lecture seule, garder les segments des directs ([api.md](api.md#tams)) |
| **Format pivot** | profil et génération automatique ([media-processing.md](media-processing.md#format-pivot)) |
| **Contrôle PAD** | analyse EBU R 103 sur GPU ou CPU, images analysées par seconde, modèle du GPU, accélérations réellement vérifiées et bouton **Revérifier** |
| **Variables** | valeurs fixes `{const.nom}` des workflows |
| **Destinations** | serveurs SFTP, FTPS, FTP et S3 des livraisons, des archives et des sauvegardes ; TAMS et Aspera ; bouton **Tester** |
| **Postes d'ingest** (administrateurs) | ordinateurs où tourne l'[agent d'ingest](ingest.md#cartes-caméra--lagent-dingest), leur activité, bouton **Kill** pour couper leur connexion |
| **Notifications** | canaux et alertes envoyés aux administrateurs ([observability.md](observability.md#alertes)) |
| **Sauvegardes de la base** | copies de la base et restauration ([installation.md](installation.md#sauvegarde-et-restauration)) |
| **Intégrité des médias** (administrateurs) | fichiers abîmés, disparus ou illisibles : **Relire**, ou **Accepter** le contenu actuel |
| **Outils** | liens vers Grafana, Traefik et la documentation de l'API, s'ils sont installés |

## Raccourcis clavier

### Lecteur

| Touche | Effet |
|---|---|
| **Espace** ou **K** | lecture / pause |
| **J** / **L** | reculer / avancer de 5 s |
| **←** / **→** | image précédente / suivante |
| **Maj + ←** / **Maj + →** | reculer / avancer de 1 s |
| **Début** / **Fin** | début / fin du média |
| **I** / **O** | poser le point IN / OUT ; avec **Maj**, y aller |
| **M** | couper ou rétablir le son |
| **↑** / **↓** | volume, quand le pointeur ou le focus est sur le lecteur |

### Listes et sélection multiple

Mêmes gestes dans Médias, dans un dossier et dans Utilisateurs.

| Geste | Effet |
|---|---|
| **↑** / **↓**, **Entrée**, **Échap** | dans Médias : parcourir avec l'aperçu, ouvrir la fiche, fermer l'aperçu |
| **E** | dans Médias : replier ou déplier les dossiers |
| **Clic** sur un média (Médias, Dossiers) | le choisit seul ; la sélection précédente est oubliée |
| **Ctrl + clic** (⌘ sur Mac) | ajoute ou retire ce média, le premier cliqué compris |
| **Maj + clic**, **Maj + ↑ / ↓** (Médias) | tout ce qui se trouve entre le premier cliqué et celui-ci ; avec **Ctrl** en plus : s'ajoute à la sélection |
| Case de la ligne, **Espace** ; **Ctrl + clic** dans Utilisateurs et Groupes | coche ou décoche cet élément |
| **Maj + clic** sur une case, **Maj + Espace** | ajoute la plage depuis le dernier élément coché ou décoché, dans l'ordre affiché |
| **Ctrl + A** (⌘ + A) dans la liste | sélectionne tous les éléments affichés |
| **Échap** | vide la sélection, après avoir fermé l'aperçu |

La sélection ne porte que sur des éléments affichés : changer de page, de filtre ou de tri en retire ceux qui ne le sont
plus. Son propre compte n'est jamais ajouté par une plage ou par Ctrl + A.

### Éditeur de workflows

**E** replie ou déplie le panneau de gauche, **D** celui de droite.

## Langue de l'interface

L'interface existe en **français** (par défaut) et en **anglais**. Le choix se fait dans **Mon compte** ou dans
**Paramètres**. C'est une préférence personnelle, gardée dans le navigateur : elle ne change rien pour les autres comptes.
Dates, nombres et unités suivent la langue.

| | |
|---|---|
| **Traduit** | textes, infobulles, messages d'erreur de l'API, libellés fournis par le serveur |
| **Non traduit** | contenus saisis (titres, fichiers, métadonnées, dossiers), journaux techniques, documentation de l'API |
| **Toujours en français** | rapports PDF, HTML et de conformité |

## Sécurité

- Le jeton de session est effacé à la fermeture de l'onglet. Il n'est jamais mis dans une adresse ni dans un journal.
- Une session refusée renvoie à la connexion, puis ramène à la page demandée.
- La politique de sécurité (`Content-Security-Policy`) n'autorise que les scripts et styles du même domaine : aucun code en
  ligne, aucune ressource externe, pas d'affichage dans un cadre.
- Les données du serveur sont insérées comme du texte, jamais comme du HTML.

## Accessibilité

- Contrastes WCAG AA dans les deux thèmes, contrôlés par un test ; un état n'est jamais indiqué par la couleur seule.
- Toute l'interface s'utilise au clavier ; le focus va sur le titre à chaque changement de page et revient à sa place à la
  fermeture d'un dialogue.
- Champs étiquetés et reliés à leurs erreurs, messages annoncés aux lecteurs d'écran.
- Animations coupées si le système le demande ; mise en page adaptée dès 390 px de large.

## Limites

- Un responsable de dossier qui n'est pas administrateur doit saisir l'identifiant de la personne : il n'a pas accès à la liste
  des comptes.
- Les sessions et les tokens des autres utilisateurs ne sont pas visibles.
- Un dossier ne se déplace pas dans un autre dossier.
- La taille maximale d'un dépôt (`MAX_UPLOAD_BYTES`) n'est pas affichée.

## Pour les développeurs

HTML, CSS et modules JavaScript natifs, servis par l'API sur `/ui/` : ni étape de build, ni bibliothèque, ni police externe.
Seuls le cadre et la page demandée sont téléchargés à l'ouverture (environ 70 Ko compressés) ; les autres pages le sont à
leur première visite.

**Nom et couleurs.** Le produit s'appelle Theia ; les identifiants techniques gardent `mam` (paquet Python, images, variables
`MAM_*`, métriques). `tests/test_branding.py` vérifie qu'aucune ancienne appellation ne reste visible. Les couleurs sont des
jetons CSS dans `css/app.css` : bleu pour les actions, orange réservé à l'identité (logo).

**Page de connexion.** Quatre gravures PNG à fond transparent dans `img/` (planète, Theia, orbite, étoiles ; 320 Ko en tout), animées en CSS
seulement : Theia fait un tour en 60 secondes. Le décor reste fixe si le poste demande de réduire les animations.

**Ajouter un texte.** Les vues s'écrivent en français. `js/i18n.js` traduit la page affichée avec le catalogue
`js/locales/en.js` ; un texte absent reste en français.

```bash
python scripts/i18n_extract.py --missing          # textes sans traduction : interface et messages du serveur
python scripts/i18n_extract.py --add fichier.tsv  # lignes « str|tpl|ignore <TAB> français <TAB> anglais »
```

`tpl` sert aux textes à valeurs insérées (`{0}`), `ignore` aux termes identiques dans les deux langues.
`tests/test_i18n_catalog.py` échoue tant qu'un texte manque, textes des briques de workflow compris.

**Tests.**

```bash
pytest tests/test_ui.py      # service, en-têtes, règles de code et tests JavaScript (node --test tests/ui/)
tests/e2e/run_ui_e2e.sh      # parcours complet dans Firefox sans affichage (ffmpeg, node ≥ 22, firefox)
```

Le parcours complet passe par la connexion, un dépôt réel, la fiche, les tokens, trois rôles, l'affichage mobile, le passage en
anglais et un serveur injoignable. Il utilise un serveur de démonstration (`tests/e2e/ui_demo_server.py`) avec une base jetable et des comptes
`*@demo.local` : **ne jamais l'utiliser en production**.
