# Journal des modifications

Les versions suivent la [gestion sémantique de version](https://semver.org/lang/fr/). Avant la 1.0, une version mineure
peut contenir des changements incompatibles, signalés ici.

## Non publié

Première version publique, en préparation (0.1.0).

- Médiathèque, recherche, droits par dossier, versions, subclips, métadonnées personnalisées
- Proxys H.264, vignettes, format pivot, encodage NVENC facultatif, chaque encodage dans un conteneur isolé
- Ingest SRT (attente ou rendez-vous), RTMP, RTMPS et MXL (bêta), stockages SMB / NFS, Send to
- Workflows en briques, avec déclencheurs, livraison, archivage et transcription
- Statistiques d'activité : heures ingérées, livrées et stockées, par service et par mois
- Journal de diffusion du playout : passages à l'antenne sur chaque fiche, rapport CSV ; playout simulé pour essayer
- Profils d'encodage et brique « Transcoder » : VBR, CBR, débit maximal, GOP et images B
- Restauration d'un extrait : seuls les octets utiles reviennent de l'archive, sans réencodage (brique et bouton)
- Stockage « Médias déjà archivés » : reprise d'une archive existante, sans déplacer les originaux
- Double authentification (application du téléphone, codes de secours) et compte d'entreprise (OpenID Connect), dans Paramètres → Connexions, désactivés par défaut
- Workflows : l'historique indique la sortie prise par le job (« Réussi → non conforme ») ; bouton pour copier l'ID d'un média
- Enregistrements (Ingest et MXL) : « Origine : REC » inscrit d'office dans les métadonnées de la fiche
- Fiche d'un média : bouton de retour au dossier, fichiers en arborescence avec leur chemin
- Ingest et MXL : icônes « Lire » et « Ouvrir le média » identiques dans les deux tableaux, même lecteur flottant
- Ingest SRT, RTMP et RTMPS : REC déjà armé, l'enregistrement commence à la première image reçue (jusqu'à 1 s manquait), sans trou
  entre deux fichiers quand la durée maximale est atteinte ; durée affichée sans l'attente après la dernière image
- Interface : fichiers compressés une seule fois et gardés en mémoire (ouverture simultanée de 40 pages 3 fois plus rapide)
- Page de connexion : planète gravée en noir et blanc, étoiles, Theia en orbite ; sans WebGL
- Sous-titres EBU-STL et SCC (lus et écrits), extraction du Teletext et du CEA-608 contenus dans une vidéo
- Brique « Comparer deux fichiers » : SSIM et PSNR de chaque image, ou égalité stricte de l'image et du son décodés
- Watch folder sur un serveur SFTP, FTP ou S3
- Brique « Fichier maître » : AVC-Intra, JPEG 2000, AS-11 UK DPP, IMF, DCP, médias Avid (OP-Atom)
- Brique « Assembler » : plusieurs médias bout à bout, ou une EDL CMX 3600
- Livraison par Aspera (programme `ascp` non fourni)
- Projets de montage : listes de plans Avid `.ale` acceptées à côté des LUT
- « Comparer deux fichiers » : une étiquette de couleur absente d'un seul côté n'est plus prise pour une différence d'image
- HTTPS activé ou désactivé dans Paramètres → Connexions, sans redéployer (installation en production)
- Plusieurs workers : état de la carte graphique de chacun (Paramètres → Médias, retiré d’Activité), « Revérifier » les interroge tous ; page Jobs, colonne
  « Worker » et étapes des jobs de workflow : le nœud qui a fait le travail
- Pare-feu (`scripts/firewall.sh`) : ports MOS ouverts au seul serveur de rédaction (`--newsroom`), fermés s'il n'y en a pas
- Stockage SMB : un fichier déposé autrement que par SMB sur un NAS récent (Samba 4.22) n'est plus invisible
- Boutons « Archiver » et « Restaurer » sur la fiche d'un média ; sur un subclip archivé, seul son passage est restauré
- Conduites de la rédaction par MOS : page « Conduites », vidéos prêtes ou manquantes, statuts renvoyés à la rédaction ; rédaction
  simulée pour essayer (`scripts/simulators/nrcs.py`) ; tableau de bord et alertes
- Panneaux Premiere Pro et After Effects (bêta d’Adobe) : chercher, importer un proxy, renvoyer le montage avec les masters à la place des proxys
- Envoi d'un gros fichier par morceaux (`/uploads`), avec reprise
- Traitements plus rapides : filtres GPU compilés une seule fois, source copiée une seule fois (briques, vignette, proxy),
  fichier produit par une brique repris sur place par la suivante, proxys en `ultrafast` ;
  longs médias : changement de cadence fait par la carte quand la taille ne change pas, détection de flashs quatre fois moins coûteuse en HD, jusqu'à 2 cœurs par job quand le serveur en a de libres
- Workflows : encodages qui se suivent et analyses d'un même fichier faits en un seul passage (environ 40 % de temps en moins)
- Sonie des encodages : un gain constant remplace la normalisation variable quand il suffit ; dynamique du son conservée, calcul plus court
- Encodage 4K sur processeur dans un grand conteneur : il était arrêté faute de mémoire (code 137)
- Workflows : « le dernier fichier produit » prend l'original quand aucune brique placée avant ne produit de fichier, au lieu d'échouer
- Cluster : `scripts/swarm.sh stop-cluster` le défait en gardant les données et enregistre ses secrets, `start-cluster` le recrée ;
  de nouveaux mots de passe ne sont plus créés quand une base existe déjà
- Workflows : la page rouvre le dernier workflow affiché, au lieu du premier de la liste
- Workflows : recherche dans la liste des briques (nom, catégorie ou description) et dans celle des workflows, dont l'ordre se
  change à la souris ou au clavier
- Sauvegardes de la base : copie locale activée par défaut (`/srv/DB_PGSQL/BACKUP` sur le serveur de
  la base), en plus de la
  réplique et d'une autre destination
- Restauration de la base depuis Paramètres : fichier choisi dans la liste ou glissé dans la page, aperçu de ce qui change,
  ancienne base gardée pour revenir en arrière
- Subclips : chacun est aussi un média (fiche, ID, proxy, vignette, métadonnées), sans copie de l'original
- Subclips d'enregistrements `.ts` et `.mpg` exacts à l'image près : image perdue au début et proxy refusé corrigés
- Briques « Marqueurs » et OCR : une longue vidéo sans changement de plan n'est plus arrêtée à tort (« FFmpeg ne progresse plus »)
- Subclips supprimés pendant le recalcul de leur proxy : leurs fichiers ne restent plus dans le stockage objet
- Carte graphique : proxys des directs entièrement sur la carte et recherche des plans réduite par la carte quand la source s'y prête ;
  sinon, le processeur prend le relais
- Brique « Incrustation » : le logo prend enfin la largeur demandée, en pourcentage de la vidéo (il sortait beaucoup trop petit), et le
  reste de l'image garde ses couleurs exactes
- Sonie relevée une seule fois, pendant l'encodage du proxy, puis reprise par les briques « Analyse » et « Correction de sonie »
- Vérification du déploiement : un service de montage qui vient de démarrer n'est plus dit absent à tort
- Interface : une petite bille par état de média : verte indexé, bleue subclip, orange archivé, rouge fichier absent
- Installation : matériel détecté (ce serveur et les workers) et configuration conseillée pour chaque service, à appliquer, modifier
  ou ignorer ; `--hardware` pour la voir, `--profile auto` pour l'appliquer sans question
- Profils d'encodage personnels (Paramètres → Workflows) : proposés dans « Transcoder » et comme format de sortie des autres briques ; une modification s'applique aux jobs suivants
- Logos : nouvelle rubrique dans Paramètres (PNG ou JPEG) ; la brique « Incrustation » les propose avec un aperçu, et remplacer une image la change dans tous les workflows
- Fiche d'un média : chaque subclip montre sa vignette et sa durée ; un clic sur la vignette ou le titre ouvre sa fiche
- Traitements : 24 en même temps par serveur au lieu de 12 pour tout le cluster, 10 au plus sur la carte graphique ; les briques de
  workflow en même temps suivent le nombre de places
- Workflows : « Send to » livre le dernier fichier produit par les briques d'avant (les workflows existants gardent l'original) ; une brique reliée
  après un traitement prend son résultat, et l'éditeur signale celles qui repartent de l'original
- FFmpeg : un changement du nombre de places s'applique en une seule mise à jour (le transcodage attend le lanceur redémarré)
- Workflows : l'historique dit si chaque job est réussi, en échec ou abandonné, au lieu de « Terminé »
- Installation : 6 places FFmpeg sur la carte NVIDIA par défaut au lieu de 4 ; elles restaient à 0 avec
  une première installation Compose sans questions (`--yes`)
- Utilisateurs : action « Débloquer la connexion » après « Trop de tentatives » (administrateurs seulement)
- Menu : nombre de jobs de workflow en cours ou en attente à côté de « Workflows », comme pour « Jobs »
- Recherche : type « Projet » (Premiere Pro, After Effects, Resolve) à la place de « Document » ; un MXF est classé en vidéo
- Grafana, « FFmpeg » : pour chaque brique, attente d'une place, travail réel et copies comptés à part
- Docker lent quelques secondes : un job terminé n'est plus pris pour un job interrompu, puis refait
- GPU : un serveur trop chargé pour répondre n'est plus pris pour une carte absente
- Paramètres, « GPU détecté » : affiche « Non » quand la carte ne répond plus, au lieu de « Oui »
- Coupure brutale d'un worker : les fichiers temporaires des jobs interrompus sont supprimés, au lieu de rester sur son disque
- Grafana, « Conteneurs et nœuds » : utilisation, mémoire, encodeur, décodeur et température de la carte graphique
- Traitements : à priorité égale, proxys, vignettes et formes d'onde des médias déposés passent avant les briques de workflow (avance de 30 min au plus) ; forme d'onde relevée pendant l'encodage du proxy, un conteneur de moins par média
- Métriques : l'attente d'une place FFmpeg n'est plus comptée comme une erreur
- Interface : fichiers gardés par le navigateur jusqu'à la mise à jour suivante
- GPU : un service qui redémarre n'est plus affiché comme un GPU absent (nouvel essai toutes les 15 s) ; modèle de la carte et pilote affichés, bouton « Revérifier »
- Fiche média : bouton « Envoyer vers un workflow », onglet « Workflows » (jobs du média, en cours et passés), bouton de retour du subclip vers son média d'origine
- Ingest : le direct s'ouvre dans une petite fenêtre flottante, à agrandir au besoin
- Accueil refait : médias à reprendre là où la lecture s'est arrêtée, traitements en cours, dépôts de la semaine, validations et échecs à traiter
- Mise à jour en une commande, `scripts/upgrade.sh` : sauvegarde, nouvelle version, test complet par le dépôt d'une courte vidéo,
  retour à la version précédente (`--rollback`) ; `--test` teste une installation à tout moment
- Médias : filtre par type « Subclip » (après la mise à jour, lancer `scripts/swarm.sh reindex` une fois pour les subclips existants)
- Médias : recherche avancée (est, n'est pas, contient, plus grand que, au moins…) sur le type, la résolution, la durée, la taille,
  les dates et les champs descriptifs ; utilisable aussi par l'API et les recherches enregistrées
- Projets de montage : onglet présent seulement sur la fiche d'un projet
- Transcription minutée sur la fiche, cliquable et cherchable dans Médias
- Projets de montage Premiere Pro, After Effects et DaVinci Resolve : versions, dossier complet en ZIP, LUT dans le projet Resolve
- Projets de montage : ni « Send to » ni workflow
- Mentions **Archivé** et **Restauré** sur la fiche, les listes et les vignettes, comme **Subclip** (« Archivé » ne s'affichait pas)
- Grandes médiathèques : liste des médias et historique plus rapides (index), pastille des jobs allégée ; PostgreSQL momentanément
  injoignable : réponse 503 et réessai au lieu d'une erreur 500
- Page Jobs et liste des médias : jusqu'à 50 fois plus rapides quand un utilisateur voit des centaines de dossiers
- Subclips : proxy et vignette découpés dans le proxy du média d'origine, l'original n'est plus relu
- Workflows : une brique qui lit le proxy l'attend au lieu d'échouer ; fichiers intermédiaires supprimés 24 h après la réussite du job
- Médias : titre toujours visible avec l'aperçu ouvert, et clic droit toujours sur le bon média
- API TAMS 8.2 en lecture seule (à activer), briques « Envoyer vers TAMS » et « Importer depuis TAMS »
- Droit « Lancer un workflow » séparé de « Gérer »
- Page de connexion animée : Theia tourne autour d'une planète dessinée par le navigateur, sans image ni bibliothèque
- Paramètres en rubriques avec recherche ; suppression automatique des jobs réglable ; une seule session par compte, au choix
- Interface plus légère à l'ouverture, listes de choix, droits et page Activité refaits ; briques rangées par section et par couleur
- « Transcoder » regroupé avec l'encodage qui le suit ; contrôle des couleurs EBU R 103 du « Contrôle qualité » sur le GPU
- Pop-up de 3 secondes quand un workflow ou un proxy lancé par l'utilisateur échoue
- Alertes par courriel ou Matrix, groupées et sans répétition, aux administrateurs (désactivées par défaut) ; aussi à
  l'utilisateur dont le workflow ou le proxy échoue, si l'administrateur le choisit
- Service `guardian` : prévient quand Theia ne répond plus, même manager éteint, et relit les fichiers originaux pour signaler un
  fichier abîmé ou disparu
- Workflows : un média qui tourne en boucle est arrêté (plus de 5 passages en 5 min, réglable dans Paramètres)
- Panne d'un service (Redis, MinIO, PostgreSQL, worker, réseau…) : workflows, envois et proxys attendent son retour au lieu
  d'échouer ; tâches d'un worker mort reprises en 3 min au lieu de 15. Testé par `scripts/pannes/`
- Destinations FTPS : serveurs qui exigent la réutilisation de session TLS (vsftpd, ProFTPD)
- Profils AV1 (MP4 8 et 10 bits, WebM), proposés aussi par les briques qui réencodent l'image
- Briques « Agrandir (upscale) » et « Réduire (downscale) » ; un fichier livré n'est jamais redimensionné par la carte, moins
  fidèle que le processeur
- Priorité modifiable par job ; places FFmpeg données par priorité, puis par ordre d'arrivée
- Comptes, groupes, annuaire AD/LDAP, tokens d'API, audit
- Déploiement Docker Compose ou Swarm (HTTPS), supervision Grafana, réplique et sauvegardes de la base
- Agent d'ingest (`ingest-agent/`) pour Windows, macOS et Linux : cartes caméra copiées et vérifiées, aperçu des rushes, connexion avec son compte Theia,
  envoi des seuls clips choisis dans le dossier INGEST, créé au besoin (`POST /folders/ingest`)
- Postes d'ingest dans Paramètres → Échanges : ordinateurs connectés, carte en cours, bouton Kill ; événements au journal d'audit et dans les logs ; poste
  d'origine sur la fiche des clips
- Installeurs Windows, Linux et macOS (bêta) de l'agent d'ingest à télécharger dans Mon compte et dans Paramètres → Postes d'ingest
