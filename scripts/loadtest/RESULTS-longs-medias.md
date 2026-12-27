# Test avec des vidéos de 30 minutes (2026-12-23, version `ff47a86`)

Quatre vidéos de 30 min (720p) déposées en même temps, un workflow complet de 31 briques chacune : mesure des passages
regroupés ([workflows.md](../../docs/workflows.md#passages-regroupés)). Matériel de développement : manager portable,
worker Xeon W3550 (4 cœurs) et GTX 1050 Ti. Données de test supprimées à la fin, médias existants vérifiés intacts.

```bash
scripts/loadtest/swarm.sh --confirm-swarm mam --base https://theia.av --cacert secrets/tls/ca.pem \
  --users 10 --folders 2 --media 4 --media-seconds 1800 --ingests 0 --workflows 4 --wf-subclips 0 --wf-drain 7200 \
  --think 3,15 --ramp 20 --steady 460 --down 20 --budget-gb 80 --min-free-gb 10
```

| | `c99e695`, rien de regroupé | `ff47a86`, regroupé | Écart |
|---|---|---|---|
| Workflows réussis | 4 sur 4 | 4 sur 4 | |
| Durée d'un workflow (moyenne) | 53 min | **41 min** | −24 % |
| Durée du plus long | 63 min | **49 min** | −23 % |
| Tout terminé après | 64 min | **50 min** | −22 % |
| Conversion + incrustation | 637 + 707 s | **732 s** | −46 % |
| Silences et noirs + flashs | 276 + 328 s | **458 s** | −24 % |
| Requêtes au palier (p95) | 29 ms | 31 ms | |

- Aucun passage regroupé n'a dû être refait séparément ; aucune erreur HTTP.
- Dans `c99e695`, le regroupement existait mais ne se déclenchait pas dans ce workflow (corrigé par `ff47a86`) : c'est donc
  la même version, sans regroupement.
- Une seule mesure de chaque côté. Sans regroupement, trois versions précédentes ont donné 48 à 64 min par workflow.
- La quatrième vidéo a attendu 21 min avant son premier traitement : les 4 places servent d'abord les workflows les plus
  anciens. Elle a quand même fini plus tôt que dans la mesure de référence.
