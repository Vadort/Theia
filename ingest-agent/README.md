# Theia Ingest

Agent d'ingest de [Theia](../README.md). Il tourne sur le poste où l'on branche les cartes caméra : il les décharge,
vérifie chaque copie, puis envoie les médias à Theia.

> **État du projet** : version 0.1, première version. Gardez vos cartes jusqu'à avoir contrôlé vos premières copies.

- **Copie vérifiée** vers un ou plusieurs disques : chaque copie est relue et comparée à la source (SHA-256). Rien n'est écrasé.
- **Aperçu des rushes** avant l'envoi : seuls les clips choisis vont dans Theia, dans le dossier INGEST.
- **Carte libérée tôt** : l'envoi à Theia part de la copie, pas de la carte.
- **Reprise** après une coupure de réseau, une carte retirée ou un arrêt du poste, au fichier ou au morceau près.
- **Cartes reconnues** : Sony XDCAM, XDCAM EX et XAVC S, Panasonic P2, Canon XF, AVCHD, RED, DCIM. Tout autre dossier se copie aussi.
- **Doublons signalés** : une carte déjà déchargée n'est pas recopiée sans confirmation.
- **Interface web locale** et ligne de commande. Aucune dépendance Python.

## Installer

| Système | Fichier | |
|---|---|---|
| Windows 10 et 11 | `theia-ingest-…-windows-x64-setup.exe` | double-clic |
| macOS | `theia-ingest-…-macos-arm64.pkg` (Apple Silicon) ou `…-x86_64.pkg` (Intel) | double-clic |
| Linux | `theia-ingest-…-linux-x86_64.tar.gz` | extraire, puis `./install.sh` |

Détails, mise à jour, désinstallation et construction : **[docs/installation.md](docs/installation.md)**.

Ouvrez ensuite « Theia Ingest ». La première page demande les dossiers de copie, puis votre compte Theia (facultatif).

## Utiliser

Branchez une carte, cliquez sur **Décharger…**, visionnez et cochez les clips à envoyer, donnez un nom. Quand la ligne affiche « Vérifiée, carte libérée », la carte peut être retirée.
Tout le reste est dans **[docs/utilisation.md](docs/utilisation.md)**.

## Développer

Python 3.11 ou plus, sans rien installer :

```bash
python -m unittest                                # tests
python -m theia_ingest --config config.toml serve # modèle : config.example.toml
```

| Module | Rôle |
|---|---|
| `cards.py` | lecture d'une carte, type de caméra, choix des médias |
| `copier.py` | copie vers plusieurs disques et vérification |
| `engine.py` | files de copie et d'envoi, reprises |
| `presence.py` | annonce du poste à Theia |
| `preview.py` | visionnage des clips |
| `theia.py` | client de l'API de Theia |
| `store.py` | état dans SQLite |
| `agent.py`, `web.py`, `ui/`, `cli.py` | réglages, interface web, ligne de commande |

## Licence

[Apache 2.0](LICENSE), comme Theia.
