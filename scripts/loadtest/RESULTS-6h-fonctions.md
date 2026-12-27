# Test de charge de 6 h : 50 utilisateurs, 4 flux, tour des fonctions (2026-12-27, version `4c07cc5`)

Pile Swarm de développement (manager portable, worker 4 cœurs et GTX 1050 Ti). 40 utilisateurs en consultation, 10 qui écrivent,
150 médias déposés de 10 s à 30 min, 8 workflows à la fois, 4 enregistrements continus (SRT, SRT en rendez-vous, RTMP, RTMPS).
Données de test supprimées à la fin ; les 44 médias existants vérifiés intacts.

## Résultats

| | |
|---|---|
| Requêtes de l'API au palier | 133 513, aucune erreur 5xx ni réseau, 0,26 % de réponses 4xx |
| API : médiane / 95 % / 99 % en moins de | 24 / 38 / 52 ms (une réponse à 5 s) |
| Enregistrements | 49 sur 49, 23,7 h au total, aucune reconnexion ; proxy en direct réutilisé à chaque fois |
| Workflows complets | 50 sur 50, durée médiane 51 min |
| Fichiers maîtres, livraisons, LUT, sous-titres | 129 sur 136 (les 7 échecs : page Teletext non donnée par le test) |
| Vignette d'un média déposé : médiane / 95 % | 36 s / 6 min |
| **Proxy d'un média déposé : médiane après la 1re heure** | **2 h 25 à 2 h 30** (1 min 30 à 6 min au tout début) |
| Tour des fonctions | 1er tour : 19 sur 19. **Tours 2 à 11 : arrêtés au dépôt**, proxy non prêt en 25 min |
| Mémoire disponible au minimum (manager / worker) | 4,0 / 6,3 Go |

## Lecture

- **Le défaut trouvé : les subclips retardaient les médias déposés.** Les utilisateurs simulés en ont créé environ 3 500 (10 par
  minute, bien plus qu'une rédaction). Leur proxy et leur vignette attendaient dans la même file que ceux des médias déposés,
  par ordre d'arrivée. **Corrigé après le test** : tâches de fond, servies quand rien d'autre n'attend, et une fois sur cinq sinon.
- Les autres fonctions n'ont été contrôlées qu'une fois, au premier tour. L'archivage n'a pas été contrôlé pendant ce test (la
  destination SFTP n'existait pas encore) ; il l'avait été pendant l'essai court qui a précédé.
- Un seul incident : à la fin, Docker a mis plus de 30 s à répondre sur le worker ; une vignette a été refaite automatiquement.
- Les 4xx : surtout des médias qu'un workflow venait de supprimer, et des subclips déjà existants.
- Le cache de construction Docker du manager a été vidé pendant le test (02:39 à 02:44).
- Pour Teletext, donner la page : `--wf-teletext FICHIER,777`.
