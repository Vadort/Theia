# Utilisation

## Régler l'agent

Bouton **Réglages** de l'interface :

- **Dossiers de copie** : un par ligne, déjà créés. Chaque carte est copiée dans chacun. Deux dossiers du même disque ne protègent pas d'une panne.
- **Theia** : l'adresse, puis votre identifiant et votre mot de passe Theia (et le code, si la double authentification est active). Le mot de passe
  sert une seule fois : l'agent se crée un accès à son nom, limité à lire, déposer et modifier, visible et révocable dans Theia, **Mon compte**.
  Laissez l'adresse vide pour copier sans rien envoyer.
- **Compte d'entreprise (SSO)** : sans mot de passe Theia, créez un token d'API dans **Mon compte** (permissions `read`, `upload`, `edit`) et
  collez-le sous « Compte d'entreprise ».

L'accès expire au bout de la durée fixée par l'administrateur de Theia (un an au plus) : les envois s'arrêtent, les copies continuent.
Reconnectez-vous dans **Réglages**, puis cliquez sur **Reprendre**. Si Theia n'autorise qu'une session par personne, vous connecter dans l'agent
ferme votre session dans le navigateur.

Votre compte Theia doit pouvoir déposer dans le dossier choisi. Pour remplir les fiches (journaliste, caméra, description), il lui faut aussi le
droit de modifier : sans lui, les champs sont grisés.

Le fichier `config.toml` ([modèle](../config.example.toml)) permet en plus de changer le port et d'ajouter des dossiers toujours proposés comme sources.

## Décharger une carte

1. Branchez la carte (SD, microSD, CFexpress, P2… dans son lecteur, clé ou disque USB), ou indiquez le chemin d'un dossier. Sous Windows, un
   lecteur que le système déclare « disque fixe » n'est proposé que si une caméra est reconnue dessus.
2. **Décharger…** : visionnez les clips (**Voir**) et cochez ceux qui doivent aller dans Theia. **Rien n'est coché au départ** : sans choix, la
   carte est seulement copiée sur les disques.
3. Donnez un nom et, si des clips partent dans Theia, un dossier et une fiche.
4. Attendez **« Vérifiée, carte libérée »** pour retirer la carte. L'envoi à Theia continue seul.

Un clip oublié ? **Envoyer des clips…**, sur la ligne du déchargement : il part des copies, sans la carte.

L'agent n'efface et ne formate jamais une carte.

Sur chaque disque :

```
2026-12-31_Interview-mairie/           la carte, telle quelle
2026-12-31_Interview-mairie.sha256     les empreintes
```

Pour revérifier plus tard, depuis le disque : `sha256sum -c 2026-12-31_Interview-mairie.sha256` (macOS : `shasum -a 256 -c …`).

## L'aperçu

Pour une carte Sony, l'agent montre le proxy fait par la caméra, léger et lisible partout. Sinon, le navigateur lit le fichier lui-même (MP4 et MOV en
H.264, WAV). Les autres formats (MXF sans proxy, HEVC selon le navigateur) demandent **FFmpeg** sur le poste (`ffmpeg` dans le `PATH`) : l'agent en fait
une petite version à la volée. Relancez l'agent après avoir installé FFmpeg. Le BRAW et le R3D n'ont pas d'aperçu.

## Ce qui est envoyé à Theia

Les clips cochés, dans le dossier **INGEST** sauf si vous en choisissez un autre. Theia crée ce dossier dans « Médias » au premier envoi, avec les
mêmes droits ; s'il existe déjà (à la racine ou dans « Médias »), il est utilisé. Une version de Theia sans cette fonction reçoit les clips dans « Médias ». Les autres fichiers (XML, vignettes, proxys de la caméra) sont copiés sur les disques mais pas envoyés. Le titre est
« nom du déchargement - nom du fichier ».

## Ce que Theia sait de ce poste

Les administrateurs voient dans Theia le nom de l'ordinateur, son système, son adresse, la version de l'agent, et le nom, la taille et l'avancement des dix
derniers déchargements. Ils peuvent couper sa connexion ; les copies sur vos disques continuent. Sans adresse de Theia, rien n'est transmis.

## En cas de problème

| Message | Que faire |
|---|---|
| Nouvel essai dans … | Theia ne répond pas : l'agent réessaie seul, et reprend au morceau manquant |
| la source a changé | un fichier de la carte a été modifié pendant la copie : refaites un déchargement |
| copie différente de la source | la copie relue ne correspond pas : disque, câble ou lecteur à contrôler, puis **Reprendre** |
| la carte n'est plus là | remettez-la au même endroit (même lettre sous Windows), puis **Reprendre** |
| Input/output error | carte ou lecteur abîmé : essayez un autre lecteur, puis **Reprendre** |
| destination absente | le disque de copie n'est pas branché |
| place insuffisante | libérez de la place, puis **Reprendre** |
| connexion à Theia coupée ou expirée | un administrateur a coupé ce poste, ou l'accès a expiré : reconnectez-vous dans **Réglages**, puis **Reprendre** |
| média envoyé, mais sa fiche n'a pas pu être remplie | le média est dans Theia ; demandez le droit de modifier, puis **Reprendre** |

## Ligne de commande

L'agent doit tourner. Sous Windows, le programme est `theia-ingest.exe` dans le dossier d'installation.

```bash
theia-ingest check                                           # disques et connexion à Theia
theia-ingest offload /run/media/moi/A001 --name "Mairie, caméra A"             # copie seule
theia-ingest offload /run/media/moi/A001 --name Mairie --clip PRIVATE/M4ROOT/CLIP/C0001.MP4 --meta Journaliste=Ana
theia-ingest offload /chemin/dossier --name Archives --all                    # tous les clips dans Theia
theia-ingest status
```

## Sécurité

- L'interface n'écoute que sur ce poste (127.0.0.1) et refuse les requêtes venues d'autres sites. Elle n'a **pas de mot de passe** : toute personne
  ayant une session sur ce poste peut l'utiliser.
- Votre mot de passe n'est jamais enregistré. L'accès obtenu (un token) est dans un fichier à part, lisible par vous seul sous Linux et macOS, et
  n'est jamais renvoyé par l'interface.
- Utilisez une adresse `https://` : en `http://`, le mot de passe, le token et les médias passent en clair sur le réseau.

## Limites connues

- Theia contrôle la taille des morceaux reçus, pas leur empreinte : la vérification SHA-256 porte sur les copies locales.
- La relecture évite le cache mémoire sous Linux ; sous Windows et macOS, elle peut venir en partie de la mémoire.
- Panasonic P2 : l'image et les pistes son sont des fichiers séparés, envoyés comme des médias séparés. Les plans coupés en plusieurs fichiers
  (spanning) ne sont pas réunis.
- Un seul déchargement est copié à la fois ; les suivants attendent.
- Liens symboliques et fichiers spéciaux ne sont pas copiés ; ils sont listés avant de lancer.
