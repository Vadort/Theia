# Installation

Téléchargez l'installeur depuis Theia : **Mon compte → Agent d'ingest** (Windows et Linux).

## Windows

Lancez `theia-ingest-…-setup.exe`. L'installation se fait pour votre compte, sans droits d'administrateur, dans
`%LOCALAPPDATA%\Programs\Theia Ingest`. L'agent démarre ensuite avec votre session.

L'installeur n'est pas signé : SmartScreen affiche un avertissement (**Informations complémentaires → Exécuter quand même**). N'installez
qu'un fichier que vous avez construit ou reçu de votre administrateur.

Désinstaller : **Paramètres → Applications**.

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
| Linux | `~/.config/theia-ingest` | `~/.local/share/theia-ingest` |
| Windows | `%APPDATA%\theia-ingest` | `%LOCALAPPDATA%\theia-ingest` |

La désinstallation les garde. Supprimez ces dossiers pour tout effacer ; vos copies n'y sont pas.

## Construire les installeurs

Depuis le dossier `ingest-agent/`. Chaque installeur se construit sur son propre système (PyInstaller ne sait pas le faire depuis un autre) :

```bash
python -m pip install -r packaging/requirements.txt
packaging/linux/build.sh          # Linux
packaging\windows\build.ps1       # Windows, avec Inno Setup 6
```

Le résultat est dans `dist/`. Pour que Theia le propose au téléchargement, remplacez l'ancien fichier dans `mam/integrations/ingest-agent/` ; un test vérifie
que la version correspond à celle du code. `python packaging/smoke.py PROGRAMME` lance un programme installé et lui fait décharger une fausse carte.

Le workflow `.github/workflows/ingest-agent.yml` fait tout cela pour Windows et Linux, et essaie chaque paquet. Il se lance à la main : onglet **Actions** sur
GitHub, **Run workflow**. Les installeurs sont joints à l'exécution.
Version de l'agent : `__version__` dans `theia_ingest/__init__.py`.

Les installeurs ne sont pas signés.

**macOS** n'est pas pris en charge pour l'instant. `packaging/macos/` contient des scripts de construction, jamais essayés sur un Mac.
