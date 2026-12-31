# Installation

Téléchargez l'installeur depuis Theia : **Mon compte → Agent d'ingest** (Windows et Linux).

## Windows

Lancez `theia-ingest-…-setup.exe`. L'installation se fait pour votre compte, sans droits d'administrateur, dans
`%LOCALAPPDATA%\Programs\Theia Ingest`. L'agent démarre ensuite avec votre session.

L'installeur n'est pas signé : SmartScreen affiche un avertissement (**Informations complémentaires → Exécuter quand même**). N'installez
qu'un fichier que vous avez construit ou reçu de votre administrateur.

Désinstaller : **Paramètres → Applications**.

## macOS (non essayé, non fourni)

Aucun paquet macOS n'est proposé par Theia. Pour essayer, construisez-le avec `packaging/macos/build-beta.sh`, puis prenez le paquet **Apple Silicon** (M1 et suivants) ou **Intel**. Décompressez-le, puis dans Terminal : `sh`, une espace, glissez-y `install.sh`, Entrée.
L'app va dans le dossier Applications de votre compte et démarre avec votre session. À la première carte, macOS demande l'accès aux volumes amovibles :
acceptez, sinon les cartes sont illisibles.

L'app n'est pas signée par un compte Apple : le script retire la marque « téléchargé d'Internet » de cette app, sans quoi macOS la bloquerait.

Désinstaller : `sh ~/Applications/"Theia Ingest.app"/Contents/Resources/uninstall.sh`

### Paquet .pkg, pour tout le poste

Lancez le `.pkg` qui correspond à votre Mac. L'app va dans Applications, et un agent la lance à l'ouverture de session.

Le paquet n'est pas signé : macOS le bloque la première fois. Autorisez-le dans **Réglages Système → Confidentialité et sécurité → Ouvrir quand
même**. À la première carte, macOS demande l'accès aux volumes amovibles : acceptez, sinon les cartes sont illisibles.

Désinstaller :

```bash
launchctl bootout gui/$(id -u)/io.github.vadort.theia-ingest
sudo rm /Library/LaunchAgents/io.github.vadort.theia-ingest.plist
sudo rm -r "/Applications/Theia Ingest.app"
```

## Linux

```bash
tar xzf theia-ingest-*-linux-x86_64.tar.gz
cd theia-ingest-*-linux-x86_64
./install.sh
```

Sans `sudo` : tout va dans votre dossier personnel (`~/.local/opt/theia-ingest`), avec un service systemd utilisateur et une entrée de menu.
Les versions construites par GitHub Actions demandent la glibc 2.35 (Ubuntu 22.04, Debian 12 ou plus récent).

```bash
systemctl --user status theia-ingest           # état
systemctl --user restart theia-ingest          # relancer
~/.local/opt/theia-ingest/uninstall.sh         # désinstaller
```

Si `theia-ingest` est introuvable dans un terminal, ajoutez `~/.local/bin` à votre `PATH`.

## Mettre à jour

Installez la nouvelle version par-dessus. L'agent est arrêté puis relancé : une copie en cours reprend au même fichier.

## Où sont les données

| | Réglages et token | Historique et journal (`agent.log`) |
|---|---|---|
| Linux, macOS | `~/.config/theia-ingest` | `~/.local/share/theia-ingest` |
| Windows | `%APPDATA%\theia-ingest` | `%LOCALAPPDATA%\theia-ingest` |

La désinstallation les garde. Supprimez ces dossiers pour tout effacer ; vos copies n'y sont pas.

## Construire les installeurs

Depuis le dossier `ingest-agent/`. Chaque installeur se construit sur son propre système (PyInstaller ne sait pas le faire depuis un autre) :

```bash
python -m pip install -r packaging/requirements.txt
packaging/linux/build.sh          # Linux
packaging/macos/build.sh          # macOS
packaging\windows\build.ps1       # Windows, avec Inno Setup 6
```

Le résultat est dans `dist/`. Les paquets macOS bêta se font sans Mac :
`packaging/macos/build-beta.sh`. Pour que Theia le propose au téléchargement, remplacez l'ancien fichier dans `mam/integrations/ingest-agent/` ; un test vérifie
que la version correspond à celle du code. `python packaging/smoke.py PROGRAMME` lance un programme installé et lui fait décharger une fausse carte.

Le workflow `.github/workflows/ingest-agent.yml` fait tout cela pour Windows et Linux, et essaie chaque paquet. Il se lance à la main : onglet **Actions** sur
GitHub, **Run workflow**. Les installeurs sont joints à l'exécution.
Version de l'agent : `__version__` dans `theia_ingest/__init__.py`.

Signature : `packaging/macos/build.sh` accepte `CODESIGN_APP` et `CODESIGN_PKG` (compte développeur Apple requis ; la notarisation reste à
faire). Rien n'est prévu pour l'instant pour signer sous Windows.
