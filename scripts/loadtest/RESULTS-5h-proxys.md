# Second test de charge de 5 h : proxys prioritaires (2026-12-25, version `51c8cc4`)

Même cluster, mêmes réglages et même méthode que [le premier test de 5 h](RESULTS-5h.md) (version `3a3f20b`, la veille).
Données de test supprimées à la fin ; les 43 médias existants vérifiés intacts.

## Ce qui n'est pas identique

- **Les subclips ont maintenant leurs propres proxy et vignette**, ce qui n'existait pas la veille : environ 1 750 proxys et
  autant de vignettes en plus sur la nuit, surtout pendant les deux premières heures.
- **À 2 h (1 h 46 de charge), les créations de subclips ont été réduites de 80 %** en cours de test, pour se rapprocher de la veille.
- Les 8 médias de 30 min, prêts plus tôt, sont entrés presque tous ensemble dans les workflows (3 ou 4 à la fois la veille).

## Résultats

| | Veille | Cette nuit |
|---|---|---|
| Médias déposés prêts | 158 sur 158 | 158 sur 158 |
| Proxy d'un média de 30 s, après le dépôt : médiane | 6 min 51 | **2 min 12** |
| — 95 % des médias en moins de | 23 min 06 | **8 min 23** |
| Proxy d'un média de 30 min : médiane | 13 min 32 | **4 min 31** |
| Vignette d'un média de 30 s : médiane | 20 s | **9 s** |
| API : médiane / 95 % / 99 % des réponses en moins de | 23 / 86 / 232 ms | 26 / **50** / **92 ms** |
| Page Dossiers, 95 % en moins de | 279 ms | **105 ms** |
| Page Jobs, 95 % en moins de | 205 ms | **65 ms** |
| Page Ingest, 95 % en moins de | 237 ms | **56 ms** |
| Erreurs 5xx ou réseau | aucune | aucune |
| Workflows réussis | **123 sur 123** | 29 sur 30 |
| Dernier média de 30 min sorti des workflows | **3 h 32** | 4 h 31 |
| Mémoire disponible au minimum (manager / worker) | 4,5 / 4,4 Go | 3,5 / 4,1 Go |

## Lecture

- **30 workflows au lieu de 123 : le retard réel est d'environ une heure, pas d'un facteur 4.** Au moment où le dernier média de
  30 min se termine, les deux nuits avaient fini le même nombre de workflows courts : 21. La veille, il restait alors près
  d'une heure de charge sans aucun long média, où 94 workflows courts sont passés en quelques minutes chacun.
- **Ce retard est pris au début** : la première vague de workflows a duré 1 h 13 à 1 h 23, contre 28 à 34 min la veille,
  pendant que le worker produisait environ 400 proxys et 400 vignettes de subclips par demi-heure. Deux causes s'ajoutent,
  sans que ce test permette de les séparer : ce travail en plus, et la priorité donnée à ces proxys sur les briques.
  **Corrigé après le test** pour la seconde : seuls les proxys des médias déposés passent devant.
- **Un échec, brique « Marqueurs », sur un média de 30 min** : « FFmpeg ne progresse plus ». Sur une longue vidéo sans changement de
  plan, FFmpeg n'annonçait aucun avancement et la surveillance l'arrêtait au bout de 5 min. **Corrigé**, ainsi que l'OCR
  « par changement de plan », qui avait le même défaut.
- **17 fichiers orphelins** (proxys, vignettes et formes d'onde de 7 subclips) : supprimés juste après une nouvelle version de
  leur média, pendant que leurs fichiers allaient être refaits. **Corrigé.**
- **6 % de réponses 4xx, toutes dues au simulateur** : lecture au-delà de la fin des petits proxys de subclips (416), subclips
  de subclips (422), médias déjà supprimés (404). Les deux premières causes sont corrigées dans le simulateur.
