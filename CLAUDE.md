# Projet MAM — consignes Claude Code

## But
Créer un MVP de Media Asset Management, lançable en local et sur Minikube.

## Stack imposée
- Python 3.12, FastAPI, SQLAlchemy, Alembic
- PostgreSQL : données persistantes
- Redis : cache et file de tâches
- Stockage S3-compatible : fichiers médias
- Docker Compose en local, manifests Kubernetes dans deploy/k8s/
- Tests avec pytest

## Architecture minimale
- api : import, consultation et recherche des médias
- indexer : worker asynchrone pour extraire les métadonnées
- postgres, redis, stockage S3 : dépendances d’infrastructure
Ne pas ajouter d’autres services sans nécessité démontrée.

## Fonctionnalités MVP
1. Importer un média avec titre, nom de fichier, type MIME et taille.
2. Stocker le fichier dans le stockage objet.
3. Créer une tâche d’indexation.
4. Indexer au minimum les métadonnées de base et la durée si FFmpeg sait la lire.
5. Rechercher par titre, nom, type et statut.
6. Afficher le statut : pending, processing, indexed, failed.
7. Exposer /health et /ready.
8. Fournir migrations, tests, Compose et déploiement Minikube.

## Règles de travail
- Implémenter uniquement l’étape demandée.
- Lire seulement les fichiers nécessaires à cette étape.
- Ne pas réécrire un fichier entier si un petit patch suffit.
- Ne pas ajouter de dépendance sans raison.
- Ne pas inventer de fonctionnalités hors périmètre.
- Après chaque étape : lancer les tests concernés et résumer en 5 lignes maximum.
- Si une décision bloque, choisir l’option la plus simple et la documenter.
- Ne jamais mettre de secrets dans Git.
- Avant toute opération destructive (suppression de données, migration
  irréversible, écrasement) ou toute modification du cluster, du serveur de
  déploiement ou du pare-feu : présenter les changements, les risques et le
  retour arrière, puis attendre l’accord explicite de l’utilisateur.
- Ne jamais annoncer qu’une fonctionnalité ou un déploiement a réussi sans
  l’avoir vérifié (tests, état des services, logs, santé, parcours réel) ;
  signaler ce qui n’a pas pu être vérifié.

## Traitement vidéo et images
- Conserver le fichier original tel quel dans le stockage objet.
- Générer les dérivés de façon asynchrone avec FFmpeg :
  - une vignette JPEG (image ou frame représentative d’une vidéo) ;
  - un proxy vidéo compressé, avec résolution et profil configurables.
- Enregistrer pour chaque dérivé : type, format, dimensions, taille, statut
  et clé de stockage.
- Utiliser des tâches idempotentes : relancer un traitement ne doit pas
  créer de doublons.
- Limiter la durée d’exécution, la taille des fichiers et la concurrence FFmpeg.
- Enregistrer les erreurs de traitement et permettre une nouvelle tentative.
  Une relance (par job ou pour un asset) passe par l’API, vérifie les droits
  et ne crée ni doublon ni relances multiples accidentelles.
- Ne jamais construire une commande shell en concaténant des valeurs fournies
  par l’utilisateur ; appeler FFmpeg avec des arguments séparés.
- Le worker doit vérifier le type de média et gérer les formats non pris
  en charge sans bloquer la file.

### Exécution des jobs FFmpeg en conteneurs dédiés
- Chaque nouveau job de transcodage s’exécute dans un conteneur FFmpeg dédié.
- Le conteneur est supprimé automatiquement à la fin du job, qu’il réussisse
  ou échoue ; le statut et les logs du job sont conservés.
- **8 conteneurs de transcodage actifs simultanément au maximum.** Les jobs
  excédentaires restent en file d’attente et démarrent dès qu’une place se
  libère.
- Cette limite est appliquée de manière centralisée, même avec plusieurs
  workers ou réplicas. Elle est configurable à la baisse selon les ressources
  du serveur, mais ne peut jamais dépasser 8.
- Fixer des limites CPU et mémoire par conteneur et ne pas lancer de job
  susceptible de saturer le serveur.
- Documenter et tester la concurrence maximale, la file d’attente, le
  nettoyage des conteneurs et le comportement en cas d’échec, d’arrêt ou de
  redémarrage.

## Scalabilité et ressources
- Séparer les processus : API, worker d’indexation et worker FFmpeg.
- Les workers sont sans état local durable : fichiers et dérivés vont dans
  le stockage objet, les états dans PostgreSQL.
- Utiliser Redis pour la file de tâches et le cache. Les tâches doivent avoir
  des retries limités, une visibilité sur les échecs et une stratégie
  anti-doublon.
- Chaque worker doit limiter sa concurrence FFmpeg par variable de configuration,
  sans jamais dépasser la limite globale des conteneurs de transcodage
  (voir « Exécution des jobs FFmpeg en conteneurs dédiés »).
- Fournir des requests/limits CPU et mémoire configurables pour chaque service.
- Fournir des Deployments Kubernetes distincts et documenter le scaling manuel.
- Ajouter des exemples HPA facultatifs ; ne pas les rendre indispensables
  au déploiement Minikube.
- Pour Minikube, prévoir une configuration légère avec une seule instance
  de chaque service et des ressources modestes.
- Documenter comment augmenter le nombre de workers et leurs ressources.

## Definition of done
- Le service démarre avec la commande documentée.
- Les migrations fonctionnent.
- Les tests passent.
- Les erreurs et variables d’environnement sont documentées.
- Le déploiement local Minikube est décrit dans README.md.
- Chaque fonctionnalité est livrée avec ses tests, ses migrations et sa
  documentation.
- L’application déployée est accessible directement depuis le réseau par
  l’adresse IP du serveur et le port (`http://IP_DU_SERVEUR:PORT`), sans tunnel
  SSH, port-forwarding ni proxy tunnelisé. Toute exposition sur Internet et
  toute modification du pare-feu restent soumises à l’accord de l’utilisateur.

## Recherche rapide avec Elasticsearch
- Utiliser Elasticsearch comme moteur de recherche des médias.
- PostgreSQL reste la source de vérité ; Elasticsearch est un index de recherche
  reconstructible, jamais l’unique copie des données.
- Indexer les métadonnées utiles : nom, description, type, tags, dates,
  durée, dimensions et identifiant du média.
- Ne pas indexer le contenu binaire des fichiers.
- Synchroniser les changements PostgreSQL → Elasticsearch de façon asynchrone
  via des tâches Redis idempotentes.
- Prévoir une commande ou un job pour reconstruire entièrement l’index depuis
  PostgreSQL.
- La recherche passe par l’API du MAM, jamais directement du navigateur
  vers Elasticsearch.
- Configurer les mappings et analyzers explicitement, avec une recherche
  adaptée au français.
- Ajouter pagination, filtres, tri, timeout et limites de résultats.
- Retrouver un asset à partir du début de son nom (titre et nom de fichier),
  y compris lorsque seuls les premiers mots sont saisis.
- Définir explicitement et tester le comportement pour les espaces, la casse
  et les accents, ainsi que la recherche par préfixe et par plusieurs mots.
- Exécuter la recherche via l’API et l’index, sans jamais charger tous les
  assets dans le navigateur.
- Prévoir des tests pour l’indexation, la mise à jour, la suppression
  et la reconstruction de l’index.
- Si Elasticsearch est indisponible, l’API doit rester utilisable autant
  que possible et signaler clairement l’indisponibilité de la recherche.

## Logs consultables dans Kibana
- Tous les services applicatifs écrivent des logs structurés JSON sur stdout.
- Inclure au minimum : timestamp UTC, niveau, service, environnement,
  message, trace_id et request_id si disponibles.
- Ne jamais écrire dans les logs des mots de passe, tokens, clés API,
  cookies ou contenus de fichiers.
- Collecter les logs des pods Kubernetes avec Elastic Agent ou Filebeat,
  puis les envoyer vers Elasticsearch pour consultation dans Kibana.
- Déployer Elasticsearch, Kibana et la collecte de logs dans Kubernetes.
- Fournir une configuration Minikube légère et une configuration de production
  séparée.
- Sécuriser Kibana et Elasticsearch : accès authentifié, secrets Kubernetes,
  TLS en production, aucune exposition publique par défaut.
- Configurer une rétention des logs et une politique de cycle de vie
  configurable.
- Ajouter un dashboard Kibana de base pour filtrer les erreurs par service,
  niveau, environnement et période.
- Documenter l’accès local à Kibana via kubectl port-forward.

## Utilisateurs, authentification et autorisations
- Gérer les utilisateurs, rôles et droits depuis le MAM.
- Protéger l’API et l’interface avec une authentification sécurisée.
- Prévoir des sessions révocables, avec expiration et déconnexion.
- Si des tokens API sont utilisés : les afficher une seule fois à la création,
  les stocker de façon sécurisée, pouvoir les révoquer et leur donner une date
  d’expiration et des permissions limitées.
- Appliquer les autorisations côté API, pas seulement dans l’interface.
- Gérer les permissions par dossier et les transmettre aux sous-dossiers
  par héritage, avec possibilité de définir des exceptions.
- Prévoir au minimum les droits : lire, déposer/importer, modifier,
  supprimer et administrer.
- Proposer par dossier trois niveaux compréhensibles, appliqués côté API et pas
  uniquement dans l’interface :
  - **Interdit** : aucun accès (ni consultation, ni recherche) ;
  - **Lecture seule** : consultation uniquement ;
  - **Modification** : consultation et modification.
- Servir les vignettes, proxies et originaux uniquement par des accès API
  contrôlés par ces droits ; ne jamais rendre les médias publics par défaut.
- Vérifier qu’un utilisateur ne peut ni rechercher ni ouvrir un média
  auquel il n’a pas accès.
- Journaliser les actions importantes : connexion, changement de droits,
  dépôt, suppression et accès refusé. Ne jamais journaliser les secrets.

## Couche d’ingest extensible
- Créer une couche d’ingest séparée de l’API MAM, organisée autour
  de connecteurs interchangeables.
- Définir une interface commune pour ajouter ultérieurement de nouvelles
  sources sans modifier le cœur du MAM.
- Prévoir des connecteurs distincts pour :
  1. les fichiers déposés dans un watchfolder ;
  2. les flux live reçus en SRT ;
  3. une source MXL, à ajouter lorsque le matériel et les SDK requis
     seront disponibles.
- SRT et MXL doivent être traités comme des sources de flux,
  pas comme des formats de fichier.
- Le composant d’enregistrement transforme un flux reçu en fichier média
  et le dépose dans le stockage du MAM avant de lancer l’indexation
  et la génération des dérivés.
- Garder l’ingest live découplé des workers de transcodage : une saturation
  FFmpeg ne doit pas interrompre la réception ou l’enregistrement.

## Watchfolder
- Fournir un watchfolder configurable pour déposer automatiquement
  des médias à ingérer.
- Détecter les fichiers terminés avant de les traiter : ne pas ingérer
  un fichier encore en cours de copie.
- Déplacer ou marquer le fichier après traitement pour éviter les doublons.
- Prévoir des dossiers ou règles configurables par projet et par type
  d’ingest, avec contrôle des droits.
- Signaler les fichiers invalides et permettre une reprise sans doublon.
- Documenter clairement où déposer les fichiers en local, sur Minikube
  et en production ; ne pas supposer qu’un disque local partagé est
  disponible en production.

## Livraison et vérification
- Implémenter par étapes : sécurité et droits, watchfolder,
  enregistrement SRT, puis intégration MXL.
- Ajouter des tests d’autorisation, d’isolation des dossiers,
  de reprise d’ingest et de détection des doublons.
- Fournir des exemples de configuration et un guide de déploiement.
- Ne pas prétendre que l’ingest MXL fonctionne sans environnement,
  dépendances et tests d’intégration adaptés.

## Interface utilisateur et expérience (UI/UX)

### Objectif
Créer une interface web complète, cohérente et utilisable pour le MAM.
L’interface doit couvrir les parcours décrits dans le produit, et pas seulement
fournir une page de démonstration ou une console d’administration.

### Avant l’implémentation
- Examiner l’architecture, les API et les modèles de données existants.
- Identifier les rôles, permissions et parcours utilisateurs.
- Définir la navigation, les écrans et les états principaux avant de coder.
- Signaler les API ou fonctions backend manquantes au lieu de simuler leur
  fonctionnement sans le dire.
- Utiliser le framework et les conventions déjà présents dans le projet ;
  ne pas ajouter de dépendances sans justification.

### Parcours et écrans à prévoir
- Une navigation logique et intuitive, organisée autour des assets, des
  dossiers, de la recherche et des jobs.
- Connexion, déconnexion, gestion de session et retours d’erreur.
- Tableau de bord avec état des services et des tâches, selon les droits
  de l’utilisateur.
- Bibliothèque média avec recherche, filtres, tri, pagination et vues liste
  ou vignettes.
- Fiche média avec métadonnées, aperçu, versions, statut de traitement
  et actions autorisées. L’aperçu vidéo est lisible dès que le proxy existe ;
  sinon, l’écran explique clairement si le traitement est en cours ou a échoué.
  Depuis la fiche, on peut relancer les jobs de vignette ou de proxy en échec.
- Sur la fiche de chaque asset, une section **Métadonnées** permet de créer et
  modifier des métadonnées personnalisées : plusieurs paires clé/valeur, que
  l’on peut ajouter, enregistrer et afficher clairement. Les droits d’accès
  sont vérifiés côté API (lecture avec **Lecture seule**, création et
  modification avec **Modification**), et la fonctionnalité est livrée avec
  ses tests.
- Navigation dans les dossiers et gestion des droits d’accès. Classement des
  assets dans les dossiers par glisser-déposer : cible visible, opération
  refusée sans droit de modification (contrôle également fait par l’API).
- Dépôt de médias, suivi de progression et affichage des erreurs d’ingest.
- Suivi des tâches d’indexation, de proxy, de vignetage et de transcodage.
  Une page **Jobs** liste les transcodages et générations de vignettes avec
  leur état, leur progression, l’asset associé et les erreurs. Un job en échec
  se relance depuis un menu contextuel (clic droit) et par une commande
  accessible sans clic droit (bouton, clavier).
- Écrans d’administration des utilisateurs, rôles, tokens et sessions,
  visibles uniquement aux personnes autorisées.
- Configuration et état des watchfolders et des connecteurs d’ingest,
  selon les capacités réellement implémentées.
- Un menu **Ingest** pour recevoir des vidéos via SRT : configurer les ingests,
  suivre leur état, leur progression et leurs erreurs, et enregistrer les médias
  reçus dans la médiathèque. Cette fonction s’appuie sur la couche d’ingest à
  connecteurs (voir « Couche d’ingest extensible ») afin de pouvoir ajouter
  ultérieurement d’autres serveurs et protocoles d’ingest. Entrées validées
  (ports, adresses, paramètres SRT, dossier cible), droits vérifiés côté API,
  tests fournis.
- Pages de diagnostic et d’observabilité pour les utilisateurs autorisés ;
  ne jamais exposer de secrets ni d’informations sensibles.

### Qualité UX
- Prévoir les états de chargement, vide, succès, erreur, accès refusé
  et service indisponible.
- Donner des messages d’erreur compréhensibles et des actions de reprise
  lorsque c’est possible.
- Éviter les actions destructrices accidentelles : confirmation et indication
  claire des conséquences.
- Respecter les permissions côté interface **et** côté API ; masquer un bouton
  ne remplace jamais un contrôle d’accès serveur.
- Rendre les parcours utilisables au clavier et avec des technologies
  d’assistance ; viser les bonnes pratiques WCAG.
- Prévoir une interface responsive, au minimum pour les tailles d’écran
  courantes utilisées par les opérateurs.
- Uniformiser les libellés, dates, tailles de fichiers, unités et messages.
- Ne pas inventer de données dans les écrans de production ; distinguer
  explicitement les données de démonstration.

### Architecture UI
- Séparer les pages, composants réutilisables, services d’accès API
  et gestion d’état selon les conventions du projet.
- Gérer proprement l’authentification, l’expiration de session et les réponses
  401/403.
- Ne pas stocker de secrets ou de tokens sensibles dans le code source.
- Prévoir pagination et filtres côté serveur pour les grandes bibliothèques.
- Ajouter des tests des parcours critiques, des états d’erreur et des règles
  de visibilité selon les rôles.
- Fournir les instructions de lancement et de configuration de l’interface.

### Validation
Avant de déclarer l’UI terminée :
- vérifier chaque parcours avec les API réellement disponibles ;
- exécuter les tests et le build de production ;
- vérifier les droits avec plusieurs rôles ;
- tester les états vide, lent, erreur réseau et session expirée ;
- fournir un résumé des écrans réalisés et des fonctions backend encore
  manquantes.

## Création des comptes et compte administrateur initial

- Les comptes utilisateurs doivent être créés et gérés depuis l’interface web,
  selon les rôles et permissions définis par l’application.
- Au premier démarrage uniquement, l’application doit permettre de créer le
  compte administrateur initial depuis une page de configuration accessible
  uniquement tant qu’aucun administrateur n’existe.
- Ne crée pas automatiquement un compte avec un mot de passe connu ou codé en
  dur, notamment `adminadminadmin`.
- Si un identifiant initial `admin` et le mot de passe `adminadminadmin` sont
  conservés pour le développement local, ils doivent être désactivés en
  production et le changement du mot de passe doit être imposé à la première
  connexion.
- Stocke les mots de passe uniquement sous forme de hash sécurisé. Ne les écris
  jamais dans le dépôt, les logs ou la documentation de déploiement.

## Améliorations demandées (à livrer)
Les exigences détaillées sont intégrées aux sections ci-dessus. À livrer par
étapes, chacune testée et vérifiée sur le déploiement :
1. Interface réorganisée autour des assets, dossiers, recherche et jobs
   (UI/UX).
2. Page **Jobs** et relance des jobs en échec, depuis la page Jobs et depuis la
   fiche d’un asset (UI/UX, Traitement vidéo et images).
3. Aperçu vidéo : corriger l’aperçu actuellement indisponible (message « l’API
   ne fournit pas l’accès à la vignette, au proxy ou à l’original ») en ajoutant
   les accès API contrôlés aux médias (Utilisateurs, authentification et
   autorisations).
4. Classement des assets par glisser-déposer (UI/UX).
5. Droits par dossier **Interdit**, **Lecture seule** et **Modification**
   (Utilisateurs, authentification et autorisations).
6. Recherche par début de nom et premiers mots, avec un comportement défini et
   testé pour les espaces, la casse et les accents (Recherche rapide avec
   Elasticsearch).
7. Tests, migrations et documentation ; déploiement accessible par IP et port,
   sans tunnel (Definition of done).
8. Transcodage dans des conteneurs FFmpeg dédiés, supprimés à la fin de chaque
   job, avec 8 conteneurs actifs au maximum et une limite centralisée
   (Traitement vidéo et images).
9. Section **Métadonnées** sur la fiche de chaque asset : création et
   modification de métadonnées personnalisées (plusieurs paires clé/valeur),
   enregistrées, affichées clairement, avec contrôle des droits d’accès et
   tests (UI/UX, Utilisateurs, authentification et autorisations).
10. Menu **Ingest** pour recevoir des vidéos via SRT : configuration et suivi
    des ingests (état, progression, erreurs) et enregistrement des médias reçus
    dans la médiathèque, intégré à la couche d’ingest à connecteurs pour
    accueillir d’autres serveurs et protocoles ; validation des entrées,
    contrôle des droits et tests (UI/UX, Couche d’ingest extensible).
### Stockages, indexation et format pivot du MAM

- Ajouter un menu **Stockage** pour connecter et gérer des stockages accessibles en **SMB** ou **NFS** sous Linux.
- Permettre de parcourir les stockages connectés et d’indexer les vidéos déjà présentes. Afficher l’état de l’indexation et les éventuelles erreurs.
- Tout média écrit sur un stockage par un **ingest** doit être automatiquement indexé dans le MAM. Prévoir aussi une réconciliation pour détecter les fichiers ajoutés, modifiés ou supprimés en dehors de l’application.
- Éviter les doublons lors de l’indexation et conserver le lien entre chaque asset et son emplacement physique.
- Dans **Paramètres**, permettre de choisir le **format pivot** utilisé par le MAM, avec **MXF** comme format souhaité par défaut.
- Le format pivot reste configurable dans les paramètres ; MXF est le format souhaité par défaut.
- Tous les proxys vidéo sont transcodés en **H.264**, dans un conteneur compatible navigateur (par exemple MP4).
  Format pivot et format des proxys sont deux réglages distincts : quel que soit le format pivot, les proxys
  sont en H.264.
- Vérifier les paramètres FFmpeg et la compatibilité de lecture web, y compris pour les proxys en cours de
  création. Ne pas présenter un proxy comme lisible tant que le fichier et son conteneur ne le permettent pas.
- Prendre en charge la génération et la lecture de **proxys en cours de création** (*growing proxies*) lorsque le format et les outils utilisés le permettent. Signaler clairement les limites éventuelles du MXF ou du lecteur.
- Sécuriser les identifiants de connexion aux stockages et contrôler les droits d’accès.
- L’indexation et les transcodages doivent respecter les limites de ressources configurées, notamment **8 jobs FFmpeg au maximum**.
- 
- ### Dossiers et organisation des assets

- Présenter les dossiers avec une interface visuelle familière, inspirée d’un explorateur de fichiers, avec des icônes distinctes pour les dossiers et les sous-dossiers.
- Permettre de créer, renommer et supprimer des dossiers et sous-dossiers, selon les droits de l’utilisateur.
- Permettre de déplacer les assets dans les dossiers par glisser-déposer, avec une indication visuelle de la destination avant de confirmer le déplacement.
- Autoriser le déplacement d’un asset vers un dossier ou un sous-dossier, tout en conservant les métadonnées et le lien vers le fichier sur le stockage.
- Appliquer les droits définis pour chaque dossier : accès interdit, lecture seule ou modification.
- Prévoir une navigation claire dans l’arborescence et des états vides, erreurs et confirmations.
- 
- ### Format pivot et transcodage des proxys

- Le **format pivot du MAM** reste configurable dans les paramètres, avec **MXF** comme format souhaité par défaut.
- Tous les proxys vidéo générés par le MAM doivent être encodés en **H.264**.
- Le conteneur du proxy doit être compatible avec la lecture dans le navigateur, par exemple **MP4**, avec un encodage H.264 adapté au lecteur web.
- Ne pas confondre le format pivot des médias avec le format des proxys : le format pivot ne doit pas modifier l’exigence H.264 pour les proxys.
- Vérifier la compatibilité des proxys en cours de création (*growing proxies*) avec FFmpeg, le conteneur choisi et le lecteur web. Afficher un état clair si un proxy n’est pas encore lisible.
### Supervision complète avec Grafana

- Fournir Grafana pour superviser l’ensemble des services et conteneurs du MAM, en environnement Kubernetes et Minikube.
- Prévoir une collecte de métriques adaptée, par exemple avec Prometheus, ainsi que les exporters nécessaires pour Kubernetes, les conteneurs, Redis, les stockages et les autres composants déployés.
- Créer des tableaux de bord lisibles pour :
  - l’état général du MAM et la santé de ses services ;
  - les ressources des conteneurs et des nœuds : CPU, mémoire, stockage et réseau ;
  - les files de tâches, l’indexation, l’ingest, FFmpeg, les proxys H.264 et les vignettes ;
  - Redis, Elasticsearch et les stockages configurés ;
  - les erreurs, redémarrages, latences et volumes de requêtes.
- Relier la supervision aux logs Elasticsearch/Kibana et aux traces Jaeger lorsque possible, avec des liens permettant de passer d’un service ou d’une alerte aux logs et traces correspondants.
- Ajouter des alertes configurables pour les pannes, ressources saturées, erreurs répétées, tâches bloquées et retards d’indexation ou de transcodage.
- Provisionner automatiquement les sources de données, tableaux de bord et alertes au déploiement. Ne pas intégrer de secrets ou mots de passe en clair.
- ### Optimisation des performances et des conteneurs

- Analyse les performances de bout en bout : API, base de données, Elasticsearch, Redis, indexation, chargement des médias et tâches de transcodage.
- Identifie les vrais goulots d’étranglement avant de modifier le code. Évite les optimisations spéculatives et préserve le comportement fonctionnel.
- Réduis la taille des images de conteneurs : images multi-stage, base minimale adaptée, dépendances de build séparées des dépendances d’exécution, suppression des fichiers et outils inutiles.
- Exécute les services avec un utilisateur non privilégié et conserve uniquement les binaires et bibliothèques nécessaires.
- Définis des limites et demandes de ressources Kubernetes cohérentes, notamment pour les workers FFmpeg. Ne dépasse jamais la limite de 8 transcodages simultanés déjà spécifiée.
- Mesure et documente les résultats avant/après : taille des images, temps de démarrage et indicateurs de performance pertinents.
- Vérifie que le déploiement continue de fonctionner sous Minikube et Kubernetes.

### Refonte UI/UX pour un environnement de production TV

- Refonte l’interface pour qu’elle soit fluide, professionnelle, cohérente et ergonomique pour des personnes travaillant au quotidien dans la télévision et la production audiovisuelle.
- Conçois les parcours autour des tâches réelles : rechercher et parcourir les médias, consulter un asset, prévisualiser les vidéos, gérer les dossiers et leurs droits, suivre les jobs, relancer un job en échec et surveiller les proxys et vignettes.
- Priorise une navigation claire, une densité d’information maîtrisée et l’accès rapide aux actions fréquentes, y compris au clavier et par clic droit lorsque prévu.
- Affiche distinctement les états de chargement, succès, absence de résultat, erreur, permissions insuffisantes et média indisponible. Fournis des messages compréhensibles et des actions de récupération.
- Assure une prévisualisation fiable des médias disponibles et indique clairement quand un proxy, une vignette ou un original n’est pas encore prêt.
- Harmonise les composants, tableaux, filtres, menus, formulaires, icônes, couleurs, typographie et notifications. Respecte l’accessibilité, le contraste et les différentes tailles d’écran utiles en environnement professionnel.
- Ne retire aucune fonctionnalité existante sans remplacement validé. Ajoute ou adapte les tests UI et documente les principaux parcours.
