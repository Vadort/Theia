# Politique de sécurité

## Signaler une vulnérabilité
Merci de **ne pas** ouvrir d'issue publique pour une faille de sécurité.

Utilisez le signalement privé de GitHub : onglet **Security** du dépôt → **Report a vulnerability**
(*GitHub Security Advisories*). Indiquez si possible :
- le composant concerné (API, interface, worker, ingest, déploiement…) et la version (commit) ;
- les étapes pour reproduire et l'impact estimé ;
- toute piste de correction.

Nous accusons réception dès que possible, puis convenons avec vous d'un calendrier de correction et de
publication. Merci de laisser le temps de corriger avant toute divulgation publique.

## Versions prises en charge
Le projet est en phase MVP : seule la branche `main` reçoit des correctifs de sécurité.

## Bonnes pratiques de déploiement
- Changez tous les mots de passe de `.env.example` ; en Swarm, utilisez des secrets Docker (voir `docs/deployment.md`).
- Le compte administrateur initial se crée au premier démarrage, depuis la page de configuration : aucun mot de passe par défaut.
- N'exposez pas Loki, Prometheus, Elasticsearch, PostgreSQL ni Redis sur un réseau public ; activez TLS en production.
- Le service `ffmpeg-launcher` est le seul à accéder au socket Docker : ne donnez cet accès à aucun autre service.
