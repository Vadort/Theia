# Interface web

[← Retour au README](../README.md)

Écrans, parcours, raccourcis clavier et accessibilité de l'interface Theia.

## Interface web

### Identité visuelle : Theia

L'application s'appelle **Theia** (titanide grecque de la vue et de la lumière) ; « Media Asset Management » désigne la catégorie de logiciel. Les identifiants techniques ne changent pas : paquet Python `mam`, services et images `mam-*`, variables `MAM_*`, clés Redis `mam:*`, métriques `mam_*`, uid des tableaux de bord — le renommage ne touche que ce qui est visible (interface, titres, messages, API et Swagger, Grafana, alertes, documentation). `tests/test_branding.py` vérifie qu'aucune ancienne appellation ne reste visible.

| Élément | Choix |
|---|---|
| Logo | Un œil, son iris et un point de lumière doré (`logo()` dans `js/icons.js`, mêmes tracés que `favicon.svg`), toujours accompagné du nom écrit. |
| Couleurs | Thème « régie » sombre par défaut, thème clair au choix. **Indigo** pour les actions et la navigation active ; **or** réservé au logo ; couleurs d'état distinctes de l'indigo (succès vert, alerte ambre, erreur rouge, information cyan). Jetons CSS dans `css/app.css` (`--primary`, `--brand-gold`, `--space-*`, `--font-sans`…). |
| Accessibilité | Contraste WCAG AA (4,5:1) de tous les couples texte/fond des deux thèmes, et 3:1 pour le logo, **vérifié par un test** qui lit les jetons dans la feuille de style (`tests/ui/services.test.mjs`). Contour de focus ambre, inchangé. |
| Typographie | Police système (aucune police téléchargée : politique de sécurité `'self'`), chiffres tabulaires pour les durées, tailles et timecodes. |
| Écrans hors session | Connexion, configuration initiale et changement de mot de passe imposé : volet de présentation Theia (logo, accroche, trois fonctions réelles) et volet du formulaire ; empilés sur mobile (présentation compacte puis formulaire, sans défilement horizontal). Formulaire et authentification inchangés. |
| Sobriété | Pas d'animation décorative ni d'image ; un seul halo statique derrière le logo de l'écran de connexion. |

L'API sert l'interface sur **`/ui/`** (la racine `/` y redirige). Il n'y a ni service, ni dépendance, ni étape de build supplémentaires : HTML, CSS et modules JavaScript natifs.

| Environnement | Adresse |
|---|---|
| Compose | http://localhost:8000/ |
| Docker Swarm | local : `http://IP_DU_NŒUD:8000/` ; production : `https://MAM_HOST/` (Traefik), et `https://IP_DU_MANAGER/` si l'accès par adresse IP est gardé |

Au premier démarrage, l'interface ouvre la page **Configuration initiale** pour créer le premier administrateur (voir « Authentification »). Les autres comptes se créent ensuite depuis l'écran « Utilisateurs », puis on attribue des rôles par dossier depuis « Dossiers et droits ».

| Écran | Accessible à | Contenu |
|---|---|---|
| Connexion | tous | messages distincts : identifiants refusés, trop de tentatives, session expirée, déconnexion |
| Cadre (toutes les pages) | connectés | **barre latérale** : « Production » — **Accueil · Médias · Jobs** (pastille : nombre de jobs en échec, sinon en cours) **· Ingest** (`ingest.manage`, ou `ingest.view` et droit de dépôt) **· MXL** (`mxl.view`) **· Stockage** (`storages.view`) **· Dossiers · Activité** (`activity.view`) ; « Administration » — Utilisateurs, Groupes, Annuaire, Paramètres (selon les droits sur les outils, voir [access-control.md](access-control.md#droits-sur-les-outils-et-les-actions)) ; choix du **thème** (sombre par défaut, clair, auto) ; **barre supérieure** : recherche de médias (touche `/`), **Déposer** (droit de dépôt), « Mon compte », déconnexion ; aide des raccourcis clavier (touche `?`) |
| Accueil | connectés | indicateurs des jobs (en échec, en cours, en attente, terminés) et des médias par statut, **« À traiter »** : derniers jobs en échec avec relance directe (`edit`), derniers médias en vignettes, dossiers accessibles avec votre niveau d'accès, état des services |
| Médias | connectés | arborescence, recherche (titre, nom de fichier, **ID**) et filtres sur une ligne (type, statut, tri), **filtres actifs retirables**, pagination serveur, liste avec vignettes ou mosaïque (durée sur la vignette), **bille rouge** à côté du statut quand la haute résolution manque (fichier source absent de son stockage au dernier scan ; date dans l'infobulle), mode dégradé signalé ; **panneau d'aperçu** sans quitter la liste (lecture du proxy avec timecode, informations clés, « Ouvrir la fiche », original) ; clavier : ↑ ↓ sélection et aperçu, Entrée ouvre la fiche, Échap ferme l'aperçu ; double-clic ouvre la fiche ; classement par glisser-déposer d'un média sur un dossier (cibles acceptées et refusées signalées pendant le glissement ; droit « Modification » sur les deux dossiers) ; **menu contextuel d'un média** (clic droit, touche Menu ou Maj+F10 ; aussi dans l'explorateur Dossiers) : ouvrir la fiche, **« Relancer la création du proxy »**, **« Relancer la création de la vignette »** (désactivées avec explication sans droit `edit`, si le média n'est pas indexé ou si le type ne s'y prête pas), voir les jobs du média. L'état actuel est relu avant l'action : job déjà en attente/en cours → rien n'est lancé ; dérivé déjà prêt → confirmation de remplacement. Après lancement, le statut (en attente d'un emplacement FFmpeg, en cours avec %, prêt, échec avec l'erreur) est suivi dans la page, avec liens vers Jobs et la fiche ; **sélection multiple** (case par ligne ou vignette, « tout sélectionner » la page, raccourcis : voir « Sélection multiple : raccourcis ») et barre d'actions : déplacer vers un dossier, **supprimer** (confirmation indiquant le nombre et les médias sans droit de suppression), compte-rendu détaillé des échecs |
| Fiche média | droit `read` | **ID** de l'asset dans les informations techniques ; badge **« Haute résolution manquante »** à côté du statut et encadré d'erreur (chemin, stockage, date du scan) quand le fichier source n'a pas été trouvé sur son stockage — l'aperçu existant reste consultable, le média n'est pas supprimé ; barre d'actions (télécharger l'original, déplacer vers…, relancer le traitement si l'indexation a échoué, supprimer ; un job de vignette, de proxy ou de pivot en échec se relance sur sa ligne de « Traitements »), lecteur vidéo (proxy) avec **timecode SMPTE** (cadence lue par ffprobe ; 25 i/s supposé et signalé pour les médias indexés avant) et raccourcis de montage (Espace/K, J/L ±5 s, ← → image par image, Maj+← → ±1 s, Début/Fin, M, ↑ ↓ volume ±5 % quand le pointeur ou le focus est sur le lecteur) ; barre de lecture fine qui s'épaissit au survol, pastille de position, partie déjà chargée et bulle du timecode visé ; **forme d'onde** audio au-dessus de la barre (crêtes du son du proxy en dB, gauche/droite, partie lue en couleur, clic ou glisser pour se déplacer ; « en préparation », « indisponible » ou « Pas de piste son » sinon) ; son : bouton couper/rétablir et curseur de volume déplié au survol ou au focus, niveau en %, volume retenu d'une fiche à l'autre, vignette, statut d'indexation et des jobs avec avancement, informations techniques (image, cadence, entrelacement, codecs, conteneur, emplacement) et **métadonnées personnalisées** (paires clé/valeur lisibles par tous, ajoutées, modifiées ou retirées avec le droit `edit` ; erreurs signalées par champ ; actualisation automatique suspendue pendant la saisie), **renommage** en place sous le titre (`edit` ; Échap annule), section **Versions** (historique avec téléchargement de chaque version ; dépôt d'une nouvelle version avec commentaire, confirmation détaillant les conséquences et progression de l'envoi, `edit`), actualisation automatique pendant le traitement, relance globale ou par job — vignette, proxy (`edit`), suppression confirmée (`delete`) |
| Jobs | connectés (jobs des médias lisibles) | vignettes, proxys H.264 et formats pivot (média associé avec son **ID**) : état (échecs et jobs en cours marqués en marge), avancement, tentatives, dernière erreur (dépliable si longue), média associé, mise à jour en temps relatif (date exacte en infobulle) ; compteurs par état, filtres, pagination serveur, actualisation automatique. Relance d'un job en échec (`edit`) par le bouton « Relancer », le menu contextuel (clic droit, touche Menu ou Maj+F10) ou **« Relancer les échecs affichés »** (confirmation ; l'API refuse les relances en double). **« Supprimer le job »** dans le menu contextuel (droit `delete`) : confirmation nommant le job et le média, avec les conséquences selon l'état ; retire le job de la liste sans détruire le fichier produit ; un job en attente est annulé ; grisée avec la raison pour un job en cours d'exécution ou sans droit ; message de succès ou d'échec, liste et compteurs actualisés. Envois Send to : même menu contextuel (clic droit, touche Menu, Maj+F10) — relancer, envoyer quand même (format pivot), rapport, ouvrir le média, **« Supprimer l'envoi »** (mêmes droits ; fichier déjà livré conservé sur le playout ; envoi en attente annulé ; grisé pour un envoi en cours) |
| Ingest | `ingest.manage` (configuration) ; `ingest.view` ; droit `upload` sur le dossier cible (adresse de connexion) ; droit `read` (suivi) | sections **Timeline des sources** (une ligne par source, enregistrements sur un axe du temps qui défile, ligne « maintenant », zoom, Suivre le direct ; ● REC / ■ STOP par source ; **planification** : glisser sur une ligne ou « ＋ Planifier un enregistrement », clic sur un créneau pour le modifier, l'annuler ou le supprimer ; clic sur un bloc : détail et actions — voir docs/ingest.md), puis, dans le panneau repliable « Configuration des sources et destinations », **Sources SRT** (état du flux et explication, adresse pour l'émetteur avec bouton Copier, port, latence, chiffrement, limites ; réception en cours : durée, volume, débit moyen, part des limites de durée et de taille, proxy en direct), **Destinations** (dossier de la médiathèque, stockage d'écriture, fichier enregistré MPEG-TS tel que reçu, format pivot des Paramètres) et **Enregistrements** (état, débit, raison de fin, erreur, relance de l'envoi ; **lecture** : « Regarder en direct » pendant la réception, puis, dès que le média est créé, **« Lire »** ouvre sur la page le **même lecteur que la fiche** (proxy définitif avec timecode et raccourcis ; en attendant, proxy provisoire ou état expliqué, actualisé jusqu'au proxy définitif) ; envoi en cours ou en échec : lecture indisponible, raison affichée). Le proxy définitif d'un ingest est le proxy en direct réassemblé et validé, sans second encodage (job « proxy en direct réutilisé ») ; le panneau d'aperçu de la médiathèque lit aussi le proxy provisoire. **Un seul lecteur vidéo** pour tous les médias lisibles (fiche, panneau du menu Médias, page Ingest) : le lecteur commun de Theia (timecode, durée, raccourcis K/J/L, image par image) ; pour un média d'ingest en direct (SRT, MXL) dont le proxy définitif n'est pas encore prêt, seule la source change (proxy provisoire HLS fMP4 chargé par MSE), avec l'état sous la vidéo (en direct, retard, terminé) ; dès que le proxy définitif est prêt, le même lecteur le lit. Création guidée en 3 étapes (source : nom, port libre proposé, phrase secrète avec « Générer » / « Afficher » ; destination ; vérification), **options SRT avancées repliées** (latence, chiffrement, limites), **« Tester la configuration »** avant d'enregistrer (liste de vérifications : paramètres, port libre, service, dossier, stockage). Actions explicites **Démarrer / Arrêter / Redémarrer l'écoute**, Tester, Modifier, Supprimer ; **confirmation** avant toute action ou modification qui interromprait une réception en cours. Phrase secrète jamais réaffichée après l'enregistrement |
| Stockage | `storages.view` (« Indexer maintenant » : `storages.scan` ; gestion : `storages.manage`) | **Stockages configurés** (protocole SMB/NFS, état de connexion expliqué, emplacement `//serveur/partage` ou `serveur:/export`, accès, espace avec jauge, dossier de la médiathèque, médias indexés et absents) ; bloc **Indexation** (état : jamais indexé, en attente, en cours avec progression, terminée, en pause, interrompue, en échec ; résumé, erreurs) avec une action principale selon l'état : **Indexer maintenant**, **Mettre en pause l'indexation** (le scan en cours s'arrête, médias déjà trouvés conservés), **Reprendre** ou **Relancer**. Parcours guidé **« Ajouter un stockage »** en 3 étapes (type SMB/NFS en cartes ; connexion avec champs propres au protocole, accès invité ou compte, exemples, aperçu de l'adresse et **« Tester la connexion »** avant d'enregistrer ; utilisation : nom, dossier, lecture seule ou écriture, indexation automatique), erreurs sous chaque champ, mot de passe jamais réaffiché (« Enregistré — masqué », « Remplacer le mot de passe »). Tester la connexion, Parcourir, Modifier, Déconnecter (confirmé), Supprimer |
| Paramètres | `settings.manage` | **format pivot** : profil (aucun par défaut, MXF XDCAM HD422 recommandé, MXF DNxHR HQ, MOV ProRes 422) avec description et taille estimée par minute, génération automatique des nouvelles vidéos ; la fiche média affiche l'état du pivot (avancement, format, « l'original est déjà au format pivot »), le téléchargement, « Générer le pivot », « Relancer le pivot » et « Régénérer au format actuel » (droit `edit`) ; **Contrôle PAD (Send to)** : analyse EBU R 103 **Automatique (GPU si disponible, sinon CPU)** ou **CPU uniquement**, moteur que prendront les prochains envois, images analysées par seconde (0 : toutes ; sinon images clés), option « toutes les images » pour les programmes de 2 min ou moins, et **accélérations et ressources** réellement vérifiées (GPU OpenCL, NVENC, CPU par conteneur FFmpeg ; « pas encore vérifiée » tant que le service de transcodage ne l'a pas fait) ; en bas, **Outils** : liens vers les outils tiers réellement installés, ouverts dans un nouvel onglet — **Grafana** (accueil, et tableaux « Vue d'ensemble », « Logs », « Traces », « Alertes » ; adresse `GRAFANA_PUBLIC_URL` si elle n'est pas `localhost`, sinon même hôte que l'interface sur `GRAFANA_PORT`, posés par les fichiers de supervision), en production le **tableau de bord de Traefik** (routes, services, certificats ; `TRAEFIK_PUBLIC_URL`, identifiants propres au tableau de bord), et la **documentation de l'API** (`/docs`, si `API_DOCS_ENABLED`) ; interface consultée par adresse IP en production : Grafana et Traefik restent sur cette adresse (ports 3000 et 8443) ; aucun outil n'est listé s'il n'est pas déclaré |
| Déposer | droit `upload` sur au moins un dossier | plusieurs fichiers, progression, annulation, nouvelle tentative, suivi jusqu'à l'indexation |

**Une seule commande par action** : la recherche se fait par le champ de l'en-tête (toutes les pages, touche « / ») ; le dépôt par « Déposer » dans l'en-tête, ou « Déposer ici » dans un dossier de la bibliothèque (dossier présélectionné) ; « Nouvelle source SRT » et « Ajouter un stockage » sont en haut de leur page (les états vides y renvoient) ; une source se modifie par « Modifier » sur sa carte (destination comprise) ; la version actuelle d'un média se télécharge par « Télécharger l'original » (l'historique propose les versions précédentes) ; « Effacer les filtres » est dans la barre des filtres actifs. Vérifié par le parcours e2e.
| Activité | `activity.view` ; journal d'audit avec `audit.view` | **services** essentiels ; **workers** (indexation, transcodage, synchronisation de la recherche) : état Actif / Sans nouvelles / Arrêté, instances, fils occupés, dernier signal, files de tâches (en attente, en cours, en échec **dans les dernières 24 h** — l’historique plus ancien reste dans Redis et Grafana —, bloquées) avec alertes explicites ; **conteneurs FFmpeg** occupés sur la limite (12 au plus), avec le détail repliable des accélérations GPU (OpenCL, NVENC) et des CPU par conteneur ; ingest, montage des stockages et **moteur de workflows** (en ligne / hors ligne) ; **workflows** (`workflows.view`) : jobs en cours, en pause, à valider, en échec, travaux média, workflows actifs, bilan des dernières 24 h et durée moyenne, briques les plus chargées et les plus souvent en échec, alertes (moteur arrêté ou en retard, validations en attente) ; **traitements** : médias et jobs par état avec liens filtrés ; derniers médias en échec ; actualisation automatique toutes les 15 s (onglet visible) ; audit filtrable ; journal d'audit **conservé `AUDIT_RETENTION_DAYS` jours (90)**, durée affichée sous son titre, aussi dans Grafana / Loki |
| Dossiers (explorateur, `#/folders`) | connectés (dossiers lisibles ; actions selon les droits) | arborescence avec icônes (dossier, cadenas en lecture seule), navigable au clavier (flèches, début/fin) ; fil d'Ariane ; contenu du dossier : sous-dossiers en vignettes puis médias (sélection multiple avec raccourcis, pagination) ; « Nouveau dossier », « Renommer », « Supprimer » (actions grisées sans le droit, avec la raison), conflits de noms signalés sur le champ ; glisser-déposer d'un ou plusieurs médias sur un dossier de l'arborescence, une vignette ou le fil d'Ariane (cibles autorisées en vert, refusées grisées, destination complète annoncée), confirmation pour les déplacements sensibles, « Annuler le déplacement » ; « Déplacer vers… » sans souris ; dossier vide, refus et erreurs expliqués ; « Gérer les accès » (droit de gestion) ; sélection multiple (« tout sélectionner », déplacer, supprimer avec confirmation) |
| Dossiers et droits (`#/admin/folders`) | administrateurs et responsables de dossier | rôles par utilisateur, exceptions `none` (ouvert depuis l'explorateur par « Gérer les accès ») |
| Utilisateurs | `users.manage` (non-administrateur : ni administrateur, ni compte plus puissant, ni ses propres droits) | **droits sur les outils et actions** (boîte de dialogue à cases, droits des groupes grisés) ; recherche (identifiant, e-mail ou groupe) et filtres (actifs, désactivés, administrateurs, mot de passe à changer, jamais connectés) ; création dans une boîte de dialogue (mot de passe généré, groupes, administrateur confirmé) ; menu « Actions » par ligne (bouton, clic droit, touche Menu) : droits effectifs, réinitialisation du mot de passe, activation, droits administrateur, **suppression définitive** avec confirmation saisie (« SUPPRIMER ») ; impossible sur son propre compte ou le dernier administrateur actif ; **sélection multiple** (son propre compte exclu, raccourcis ci-dessous) : désactiver, réactiver, supprimer (confirmation saisie avec le nombre de comptes) |
| Mon compte | connectés | mot de passe, sessions actives, **tokens d'API** : formulaire « Nouveau token » (nom, **validité** au choix 7 jours, 30 jours, 90 jours (défaut), 6 mois ou **1 an au plus**, avec la date d'expiration affichée ; dossier limite ; permissions décrites), liste « Mes tokens » (identifiant abrégé, permissions, dossier, expiration avec délai restant — alerte à 7 jours —, dernier usage, Révoquer avec confirmation), tokens révoqués ou expirés repliés ; valeur affichée une seule fois |

### Langue de l'interface

L'interface existe en **français** (par défaut) et en **anglais**. Le choix se fait dans **Mon compte** (toute personne
connectée) et dans **Paramètres** (carte « Langue de l'interface ») ; c'est une **préférence personnelle mémorisée dans le
navigateur** (`localStorage`, clé `mam.lang`), comme le thème : elle ne change rien pour les autres comptes ni pour le
serveur. La page se recharge pour l'appliquer. Dates, heures et nombres suivent la langue (`fr-FR` ou `en-GB`), unités de
taille comprises (Go / GB).

| Point | Comportement |
|---|---|
| Ce qui est traduit | textes de l'interface, infobulles et libellés accessibles (`title`, `placeholder`, `aria-label`, `alt`), messages d'erreur de l'API, libellés fournis par le serveur (droits sur les outils, profils pivot, critères et rapports de conformité, raisons NVENC/OpenCL…) |
| Ce qui ne l'est pas | **contenus saisis** : titres, noms de fichiers, métadonnées, noms de dossiers, groupes et stockages ; journaux techniques (logs, détails bruts de l'audit) ; documentation de l'API (Swagger) |
| Fonctionnement | `js/i18n.js` traduit le DOM après rendu (observateur de mutations) à partir du catalogue `js/locales/en.js` : correspondances exactes, puis gabarits à valeurs insérées (`{0}`), valeurs elles-mêmes traduites si connues. Les vues restent écrites en français ; un texte absent du catalogue reste en français (jamais d'erreur). Les éléments `translate="no"` sont ignorés. |
| Ajouter un texte | `python scripts/i18n_extract.py --missing` liste les textes de l'interface sans traduction, puis les messages du serveur (code Python de `mam/` : erreurs de l'API, états des stockages et des sources, raisons d'échec des jobs, résultats des tests LDAP et de montage), chacun avec son fichier et sa ligne ; `--add fichier.tsv` les ajoute (lignes `str`/`tpl`/`ignore` TAB français TAB anglais ; une f-string `{x}` devient `{0}`). Un message du serveur n'est inscrit qu'une fois, sous sa forme d'origine : `i18n.js` le reconnaît aussi capitalisé et suivi d'un point, tel que l'affiche `api.js`. Docstrings, logs, métriques, ligne de commande et descriptions OpenAPI ne sont pas relevés. Le test `tests/test_i18n_catalog.py` échoue tant qu'un texte manque. |
| Tests | `tests/ui/i18n.test.mjs` (traduction, gabarits, messages d'API, données utilisateur inchangées) ; parcours navigateur `tests/e2e/ui.e2e.mjs` : passage en anglais depuis Mon compte, 15 pages parcourues sans texte resté en français, retour au français |

### Sélection multiple : raccourcis

Médiathèque (liste et mosaïque), contenu d'un dossier (explorateur) et Utilisateurs se comportent de la même façon.

| Geste | Effet |
|---|---|
| Case de la ligne, ou **Espace** sur la ligne active | coche / décoche cet élément ; les autres restent sélectionnés |
| **Ctrl + clic** (⌘ + clic sur Mac) sur une ligne | idem, sans ouvrir l'aperçu ni quitter la page |
| **Maj + clic** (sur la ligne ou sa case), **Maj + Espace** | ajoute la plage entre le dernier élément coché ou décoché (l'ancre) et celui-ci, **dans l'ordre affiché** (donc selon le tri en cours) ; plusieurs Maj + clic successifs partent de la même ancre |
| **Ctrl + A** (⌘ + A) avec le focus dans la liste | sélectionne tous les éléments **affichés** (la page courante ; Utilisateurs : les comptes filtrés, sauf le sien). Dans un champ de saisie (recherche…), Ctrl + A garde son rôle habituel : sélectionner le texte |
| **Échap** dans la liste | vide la sélection (dans la médiathèque, ferme d'abord l'aperçu s'il est ouvert) |
| « Tout sélectionner » / « Tout désélectionner » | case d'en-tête et bouton de la barre d'actions, utilisables à la souris et au clavier |

Cohérence : la sélection ne porte que sur des éléments affichés. Changer de page, de recherche, de filtre ou de tri
retire de la sélection les éléments qui ne sont plus affichés (aucune action groupée sur un élément invisible) et garde
les autres ; la plage suit l'ordre affiché. Dans l'explorateur, « Afficher plus » garde la sélection ; changer de
dossier la vide. Son propre compte n'est jamais ajouté par une plage ou Ctrl + A. Les droits sont signalés à la
confirmation (médias sans droit de suppression) et revérifiés par l'API pour chaque élément.

L'interface ne montre que les actions permises, mais **l'API revérifie chaque droit** : masquer un bouton n'est jamais un contrôle d'accès.

Sécurité :
- Le jeton de session est conservé dans `sessionStorage`, effacé à la fermeture de l'onglet. Il n'est jamais mis dans une URL ni journalisé.
- Une réponse 401 renvoie à la connexion, puis ramène à la page demandée. Une réponse 401 tardive, portant un ancien jeton, ne ferme pas la nouvelle session.
- En-têtes de `/ui` :
  - `Content-Security-Policy` stricte : scripts et styles du même domaine uniquement, aucun code en ligne, aucune ressource externe, pas d'affichage dans un cadre ;
  - `X-Content-Type-Options: nosniff` et `Referrer-Policy: no-referrer`.
- Les données du serveur sont insérées comme texte, jamais comme HTML. Les tests interdisent `innerHTML`, `eval` et `console`.

Accessibilité :
- lien d'évitement, focus placé sur le titre à chaque changement de page ;
- zones `aria-live` pour les messages, `aria-current` sur la page active de la navigation ;
- dialogues natifs (`<dialog>`) avec retour du focus à leur fermeture ;
- champs étiquetés, avec leurs erreurs liées par `aria-describedby` ;
- statuts affichés en texte et pas seulement en couleur ;
- thème « régie » sombre par défaut (travail sur l'image), thème clair ou automatique au choix, contrastes AA ; animations réduites si le système le demande ;
- pictogrammes SVG décoratifs (`aria-hidden`), le texte porte toujours le sens ;
- navigation au clavier dans la liste des médias (sélection, aperçu, ouverture) et dans le lecteur ; aide des raccourcis (`?`) ;
- mise en page adaptée dès 390 px, avec un menu repliable.

Fonctions non disponibles dans l'API, signalées comme telles à l'écran (jamais simulées) :
- taille et contenu des files de tâches, état des workers, filtre sur les dérivés en échec ;
- watchfolders locaux (les stockages SMB/NFS servent de watch folders : menu Stockage) ;
- annuaire des utilisateurs pour les responsables non administrateurs : il faut saisir l'identifiant de la personne ;
- sessions et tokens des autres utilisateurs ;
- déplacement de dossier, suppression de compte ;
- taille maximale d'import.

Tests :

```bash
pytest tests/test_ui.py      # service, en-têtes, règles de code, fichiers embarqués + tests JavaScript (node --test tests/ui/)
tests/e2e/run_ui_e2e.sh      # parcours de bout en bout dans Firefox sans affichage (ffmpeg, node ≥ 22, firefox)
```

Le scénario de bout en bout utilise un **serveur de démonstration** (`tests/e2e/ui_demo_server.py`) : vraie API et vrais workers FFmpeg, avec SQLite, un faux Redis et un stockage en mémoire. Ses comptes `*@demo.local` sont créés dans une base jetable. **Ne jamais l'utiliser en production.**

Le scénario vérifie, avec captures d'écran :
- la connexion et les erreurs d'identifiants ;
- un dépôt réel jusqu'aux dérivés, et un fichier invalide ;
- la bibliothèque et la fiche média ;
- un token affiché une seule fois ;
- la session révoquée et la déconnexion ;
- trois rôles : contributeur, lecteur, administrateur ;
- une suppression confirmée ;
- l'affichage mobile ;
- un serveur injoignable ;
- l'absence d'erreur JavaScript et de violation CSP dans la console.
