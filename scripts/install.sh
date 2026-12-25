#!/usr/bin/env bash
# Installation de Theia : Docker Compose (un serveur) ou Docker Swarm. Guide complet : docs/installation.md.
#
#   scripts/install.sh            installe ou met à niveau ; les questions sont posées dans le terminal
#   scripts/install.sh --check    vérifie seulement les prérequis (aucune modification)
#   scripts/install.sh --hardware affiche le matériel des serveurs et la configuration conseillée (aucune modification)
#   scripts/install.sh --help     toutes les options (exécution sans terminal : --yes)
#
# Ce fichier donne l'ordre des étapes ; chacune est dans scripts/lib/install/.
# Relançable sans risque : .env, secrets, volumes et données existants sont conservés.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
LIB=scripts/lib/install

# 1. Outils communs, options et réglages
. scripts/lib/diagnose.sh          # cause probable d'un service qui ne démarre pas
. $LIB/common.sh                   # affichage, confirmations, .env
. $LIB/options.sh                  # options de la ligne de commande
. $LIB/settings.sh                 # réglages (--set, --settings)

# 2. Questions (terminal seulement ; Entrée : valeur inchangée)
. $LIB/questions.sh
. $LIB/hardware.sh                 # matériel des serveurs, configuration conseillée
ask_mode                           # local ou production
ask_ready                          # configuration relue ?
ask_options                        # composants, réseau, certificat
ask_hardware                       # tableau « en place / conseillé » : appliquer, modifier ou garder
ask_settings                       # capacité, mémoire de Whisper, conservation, ressources

# 3. Vérification du serveur
. $LIB/requirements.sh             # Docker, mémoire, disque, ports
. $LIB/gpu.sh                      # GPU NVIDIA et son toolkit
. $LIB/swarm-mode.sh               # MODE=compose ou swarm
if [ "$CHECK_ONLY" = 1 ]; then
  printf '\nPrérequis vérifiés (%d avertissement(s)). Aucune modification faite.\n' "${#WARNINGS[@]}"; exit 0
fi

# 4. Médias et comptes d'administration
. $LIB/media-storage.sh            # disque et espace maximal des médias (MinIO)
. $LIB/credentials.sh              # comptes Grafana et Traefik

# 5. Installation en mode Swarm (le script s'arrête ici)
if [ "$MODE" = swarm ]; then
  . $LIB/swarm.sh
  swarm_install
fi

# 5 bis. Installation en mode Compose
. $LIB/compose-config.sh           # .env, ports, dossier des stockages
if [ "$START" = 0 ]; then
  printf '\nConfiguration prête (--no-start) : docker compose up -d pour démarrer.\n'; exit 0
fi
. $LIB/compose-start.sh            # images, démarrage, essais du GPU
. $LIB/compose-check.sh            # vérification et résumé
