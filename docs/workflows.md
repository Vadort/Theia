# Workflows

Un **workflow** automatise un traitement répétitif en assemblant des **briques** : un **déclencheur** (quand le
workflow démarre), puis une **chaîne d'actions** exécutées dans l'ordre. Exemple : « quand une vidéo est prête dans
*Rushes*, renseigner le programme *Journal*, la classer dans *Prêts*, puis l'envoyer au playout ».

Page **Workflows** de l'interface (menu de gauche), service `workflow` (`python -m mam.workflows.engine`), API
`/workflows` et `/workflow-runs` (tag `workflows` de la [documentation OpenAPI](api.md)).

Sommaire : [Briques](#briques) · [Créer un workflow](#créer-un-workflow) · [Exécutions](#exécutions) ·
[Droits](#droits) · [Fiabilité](#fiabilité) · [Charge](#charge) · [Réglages](#réglages) · [Ajouter une brique](#ajouter-une-brique)

---

## Briques

| Brique | Type | Paramètres | Effet |
|---|---|---|---|
| **Média prêt** | déclencheur | dossier surveillé, sous-dossiers inclus (oui par défaut), type de média (tous, vidéos, sons, images) | démarre quand un média déposé, enregistré (ingest) ou trouvé sur un stockage indexé est **prêt** (indexation terminée). Une exécution par version du fichier : relancer l'indexation ne relance pas le workflow ; une nouvelle version du fichier le relance |
| **Lancement manuel** | déclencheur | — | uniquement à la demande, bouton **Lancer** sur un média choisi par son ID court |
| **Écrire des métadonnées** | action | valeurs des champs descriptifs (Paramètres → champs de métadonnées) | remplit les champs choisis ; les autres champs ne changent pas. Valeurs validées comme sur la fiche (liste de choix, date, nombre…) |
| **Déplacer** | action | dossier cible | classe le média dans un autre dossier (comme le glisser-déposer) |
| **Send to** | action | stockage de playout, sous-dossier, remplacer un fichier du même nom | crée un envoi Send to, comme le bouton de la fiche ; le transcodage se fait sur le **worker FFmpeg**, jamais dans le moteur. Un nom déjà pris sans « remplacer » : l'étape échoue avec la raison |
| **Attendre** | action | délai (1 s à 24 h) | attend avant l'étape suivante (sans occuper de fil) |

Un workflow a un déclencheur et **1 à 20** briques d'action. Les paramètres sont validés à l'enregistrement
(dossier inaccessible, champ inconnu, destination non autorisée : refus avec le message près du champ).

## Créer un workflow

1. **Workflows → Nouveau workflow** (droit `workflows.manage`).
2. **1. Quand** : choisir le déclencheur et ses paramètres.
3. **2. Puis, dans l'ordre** : ajouter des briques depuis la palette ; ↑ ↓ pour les réordonner, ✕ pour en retirer.
4. **Enregistrer**. Décocher **Actif** pour préparer un workflow sans qu'il se déclenche.

Chaque carte montre la chaîne `déclencheur → brique → brique`, la version, le compte dont les droits s'appliquent
et le nombre d'exécutions par état. **Modifier** les briques crée une nouvelle version : les exécutions en cours
gardent la leur (copie des étapes au lancement).

## Exécutions

Le tableau **Exécutions** (rafraîchi toutes les 5 s) liste les plus récentes : workflow, média, état, étape en
cours, erreur. Le chevron ouvre le détail des étapes (état, essais, résultat, erreur).

| État | Sens |
|---|---|
| En attente | créée, aucune étape commencée |
| En cours | une étape s'exécute, attend (brique Attendre) ou attend son prochain essai |
| Terminé | toutes les étapes réussies |
| En échec | une étape a échoué : **Relancer** reprend à cette étape (les étapes réussies ne sont pas refaites) |
| Annulé | **Annuler** : les étapes restantes ne seront pas exécutées |

Les exécutions terminées sont supprimées après `JOBS_RETENTION_DAYS` jours (purge horaire de l'indexer) ; le
workflow reste. Supprimer un workflow supprime son historique (refusé tant qu'une exécution est en cours).

## Droits

| Droit | Ouvre |
|---|---|
| `workflows.view` | page Workflows : workflows, exécutions et leurs étapes |
| `workflows.manage` | créer, modifier, activer, supprimer, lancer, relancer, annuler |

Non attribués par défaut (administrateurs : toujours). Voir [Utilisateurs et droits](access-control.md#droits-sur-les-outils-et-les-actions).

**Avec quels droits les actions s'exécutent** : ceux du compte qui a **enregistré** les briques (le propriétaire,
affiché sur la carte). Ils sont vérifiés à l'enregistrement **et revérifiés à chaque étape** : un droit retiré
entre-temps (dossier, « Send to »), un compte désactivé ou supprimé font échouer l'étape avec la raison, sans
aucun effet. Un workflow ne permet donc jamais de faire plus que son propriétaire. Pour en changer, il suffit qu'un
autre compte réenregistre les briques.

Les exécutions affichées sont limitées aux médias que l'on peut lire. Chaque action est inscrite au journal
d'audit comme si elle venait de l'interface (`asset_moved`, `asset_fields_updated`, `asset_send_requested`), au nom
du propriétaire et avec l'identifiant du workflow et de l'exécution ; la gestion des workflows aussi
(`workflow_created`, `workflow_updated`, `workflow_deleted`, `workflow_run_started`, `workflow_run_retried`,
`workflow_run_cancelled`).

## Fiabilité

- **Jamais perdue, jamais en double** : l'exécution est créée **dans la même transaction** que la fin de
  l'indexation, avec une clé unique par workflow et par version du fichier. Rejouer l'indexation ne crée rien.
- **Une étape, une fois** : le service prend une étape prête avec `SELECT … FOR UPDATE SKIP LOCKED`, exécute
  l'action dans la même transaction que « étape terminée » et « étape suivante prête ». Arrêt brutal au milieu :
  rien n'est validé, l'étape est reprise. Plusieurs fils ou réplicas ne prennent jamais la même étape (vérifié sur
  PostgreSQL 18 : 4 fils, 60 exécutions de 3 étapes, chaque étape exécutée une seule fois).
- **Échec sans trace** : en cas d'erreur, la transaction est annulée (l'action ne laisse rien), puis l'échec est
  noté. Erreur passagère (base, réseau) : nouvel essai après 30 s, 60 s… (`WORKFLOW_MAX_ATTEMPTS`, 3 par défaut) ;
  erreur définitive (droit, média supprimé, valeur refusée) : échec immédiat.
- **Ordre** : les exécutions les plus anciennes passent d'abord.

## Charge

Le moteur ne fait que des requêtes courtes en base ; le travail lourd (Send to) est mis en file pour le worker
FFmpeg comme depuis l'interface. Il tourne sur un **nœud media** (Swarm), limité à 0,25 CPU et 192 Mo, et n'ajoute
à l'indexation qu'une requête sur les workflows actifs par média prêt. Sans workflow, rien ne change pour le reste du
MAM.

## Réglages

| Variable | Défaut | Rôle |
|---|---|---|
| `WORKFLOW_CONCURRENCY` | 4 | étapes exécutées en même temps par réplica |
| `WORKFLOW_POLL_SECONDS` | 1 | attente entre deux lectures de la file d'étapes quand elle est vide (délai de démarrage d'une étape) |
| `WORKFLOW_MAX_ATTEMPTS` | 3 | essais d'une étape en erreur passagère |
| `WORKFLOW_REPLICAS`, `WORKFLOW_CPUS`, `WORKFLOW_MEMORY` | 1, 0.25, 192M | Swarm : réplicas et limites du service |

Logs : `service="workflow"` dans Loki (événements `workflow_step_succeeded`, `workflow_run_failed`…), métriques
du processus sur le port 9100 (Prometheus, `app="workflow"`).

## Ajouter une brique

Une brique est déclarée dans `mam/workflows/bricks.py` : sa description (clé, libellé, icône, paramètres typés :
`folder`, `bool`, `choice`, `fields`, `storage`, `text`, `number`), une fonction de **validation** (appelée à
l'enregistrement avec les droits de l'auteur) et une fonction d'**exécution** (avec les droits du propriétaire,
dans la transaction de l'étape ; `BrickError` pour un échec, `Postpone` pour reprendre plus tard). L'interface lit
le catalogue (`GET /workflows/bricks`) : la nouvelle brique apparaît dans la palette sans autre changement.
Tests : `tests/test_workflows.py`.
