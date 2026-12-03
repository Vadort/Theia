# Contribuer à Theia

Merci de votre intérêt ! Les contributions (signalements, documentation, code) sont les bienvenues.

## Signaler un problème
- Ouvrez une *issue* GitHub en décrivant : ce que vous faisiez, le résultat attendu, le résultat obtenu,
  la version (commit) et l'environnement (Docker Compose ou Swarm).
- Joignez les logs utiles **après en avoir retiré** mots de passe, tokens, cookies et adresses internes.
- Une faille de sécurité ne se signale **pas** dans une issue publique : voir [SECURITY.md](SECURITY.md).

## Préparer l'environnement
```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env   # puis changer tous les mots de passe
docker compose up -d   # pile locale, voir docs/configuration.md « Lancement local »
```

## Tests
```bash
pytest                       # tests Python (les tests JavaScript de l'interface sont lancés par tests/test_ui.py, Node requis)
TEST_DATABASE_URL=postgresql+psycopg://postgres:test@localhost:55432/mam_test pytest   # avec les tests de migration
scripts/verify_stack.sh      # vérification de bout en bout sur une pile Compose
```
Chaque changement doit être livré avec ses tests, sa migration Alembic s'il touche au schéma, et sa
documentation (README.md ou docs/).

## Proposer une modification
1. Créez une branche depuis `main`.
2. Gardez des changements ciblés : une fonctionnalité ou une correction par *pull request*.
3. Messages de commit au format `type(portée): résumé` (`feat`, `fix`, `perf`, `docs`, `test`…), en français.
4. Vérifiez que `pytest` passe et décrivez dans la PR ce qui a été testé, et ce qui n'a pas pu l'être.

## Règles du projet
- Aucun secret dans Git (mots de passe, tokens, clés, fichiers `.env`) ; utiliser `.env.example` et les secrets Docker.
- Ne jamais construire de commande shell en concaténant des valeurs fournies par l'utilisateur ; FFmpeg est appelé
  avec des arguments séparés.
- Les droits sont toujours vérifiés côté API, pas seulement dans l'interface.
- Pas de nouvelle dépendance ni de nouveau service sans justification dans la PR.

## Licence
En contribuant, vous acceptez que votre contribution soit distribuée sous la licence
[Apache 2.0](LICENSE) du projet (section 5 de la licence).
