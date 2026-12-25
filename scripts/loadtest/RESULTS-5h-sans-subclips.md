# Troisième test de charge de 5 h : sans subclips (2026-12-25, version `0c8b351`)

Même cluster, mêmes médias et même méthode que le [premier](RESULTS-5h.md) (version `3a3f20b`) et le
[deuxième](RESULTS-5h-proxys.md) (version `51c8cc4`). Données de test supprimées à la fin ; les 43 médias existants vérifiés intacts.

## Ce qui n'est pas identique

- **Aucun subclip**, ni créé par les utilisateurs, ni envoyé aux workflows. Dans le premier test, ils n'avaient pas de proxy
  et comptaient pour 37 workflows sur 123 ; dans le deuxième, leurs proxys et vignettes ont ralenti le début de la nuit.
- Les utilisateurs simulés font le même nombre de requêtes que dans le premier test, réparties entre les autres actions.

## Résultats

| | Test 1 | Test 2 | Ce test |
|---|---|---|---|
| Médias déposés prêts | 158 sur 158 | 158 sur 158 | 158 sur 158 |
| Proxy d'un média de 30 s, après le dépôt : médiane | 6 min 51 | 2 min 12 | **1 min 49** |
| — 95 % des médias en moins de | 23 min 06 | 8 min 23 | **6 min 31** |
| Proxy d'un média de 30 min : médiane | 13 min 32 | **4 min 31** | 5 min 10 |
| Vignette d'un média de 30 s : médiane | 20 s | 9 s | **7 s** |
| API : médiane / 95 % / 99 % des réponses en moins de | 23 / 86 / 232 ms | 26 / 50 / 92 ms | 23 / **47** / **90 ms** |
| Page Dossiers, 95 % en moins de | 279 ms | 105 ms | **103 ms** |
| Page Jobs, 95 % en moins de | 205 ms | 65 ms | **63 ms** |
| Page Ingest, 95 % en moins de | 237 ms | **56 ms** | **56 ms** |
| Erreurs 5xx ou réseau | aucune | aucune | aucune |
| Workflows réussis | **123 sur 123** | 29 sur 30 | 110 sur 110 |
| Workflow d'un média de 30 s : médiane | **7 min 29** | 1 h 23 | 8 min 53 |
| Workflow d'un média de 30 min : médiane | 1 h 36 | 3 h 05 | **1 h 32** |
| Dernier média de 30 min sorti des workflows | **3 h 32** | 4 h 31 | 3 h 39 |
| Mémoire disponible au minimum (manager / worker) | 4,5 / 4,4 Go | 3,5 / 4,1 Go | 4,0 / 4,2 Go |

Workflow d'un média de 30 s : hors subclips.

## Lecture

- **Les proxys et l'interface gagnent nettement sur le premier test** : proxys de 30 s 3,8 fois plus tôt, 95 % des réponses de
  l'API presque deux fois plus rapides.
- **Les workflows sont au niveau du premier test, pas au-dessus** : l'écart entre les deux reste de quelques pour cent sur les
  longs médias, et les 13 workflows de moins s'expliquent par les 37 de subclips du premier. Le processeur du worker, occupé à
  98 %, fixe le débit ; la carte graphique l'est en moyenne à moins de 25 %.
- **Le retard du deuxième test a disparu** (110 workflows au lieu de 30), ce qui confirme qu'il venait des subclips. Ce test ne
  sépare pas leur absence de la correction de leur priorité.
- **Un seul incident** : à 08:50, Docker a mis plus de 30 s à répondre sur le worker chargé, et Theia a cru la carte absente. Un job est
  passé sur le processeur et a réussi. **Corrigé après le test.**
- 0,06 % de réponses 4xx : des utilisateurs simulés qui rouvrent un média qu'un workflow vient de supprimer.
