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
- Ne jamais construire une commande shell en concaténant des valeurs fournies
  par l’utilisateur ; appeler FFmpeg avec des arguments séparés.
- Le worker doit vérifier le type de média et gérer les formats non pris
  en charge sans bloquer la file.

## Scalabilité et ressources
- Séparer les processus : API, worker d’indexation et worker FFmpeg.
- Les workers sont sans état local durable : fichiers et dérivés vont dans
  le stockage objet, les états dans PostgreSQL.
- Utiliser Redis pour la file de tâches et le cache. Les tâches doivent avoir
  des retries limités, une visibilité sur les échecs et une stratégie
  anti-doublon.
- Chaque worker doit limiter sa concurrence FFmpeg par variable de configuration.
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
- Connexion, déconnexion, gestion de session et retours d’erreur.
- Tableau de bord avec état des services et des tâches, selon les droits
  de l’utilisateur.
- Bibliothèque média avec recherche, filtres, tri, pagination et vues liste
  ou vignettes.
- Fiche média avec métadonnées, aperçu, versions, statut de traitement
  et actions autorisées.
- Navigation dans les dossiers et gestion des droits d’accès.
- Dépôt de médias, suivi de progression et affichage des erreurs d’ingest.
- Suivi des tâches d’indexation, de proxy, de vignetage et de transcodage.
- Écrans d’administration des utilisateurs, rôles, tokens et sessions,
  visibles uniquement aux personnes autorisées.
- Configuration et état des watchfolders et des connecteurs d’ingest,
  selon les capacités réellement implémentées.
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
