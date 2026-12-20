# Workflows

Un **workflow** automatise un traitement répétitif en posant des **briques** sur un **canevas** et en les reliant
(à la manière de n8n ou Node-RED) : un **déclencheur** (quand le workflow démarre), puis des briques d'action reliées
par des liens courbes. Une brique peut avoir plusieurs suites : les branches s'exécutent en parallèle. Exemple :
« quand une vidéo est prête dans *Rushes*, renseigner le programme *Journal* et, en parallèle, écrire un log ; puis
la classer dans *Prêts* et l'envoyer au playout ».

Page **Workflows** de l'interface (menu de gauche), service `workflow` (`python -m mam.workflows.engine`), API
`/workflows` et `/workflow-runs` (tag `workflows` de la [documentation OpenAPI](api.md)).

Sommaire : [Briques](#briques) · [Créer un workflow](#créer-un-workflow) · [Jobs](#jobs-exécutions) ·
[Droits](#droits) · [Fiabilité](#fiabilité) · [Charge](#charge) · [Réglages](#réglages) · [Ajouter une brique](#ajouter-une-brique)

---

## Briques

| Brique | Type | Paramètres | Effet |
|---|---|---|---|
| **Média prêt** | déclencheur | dossier surveillé, sous-dossiers inclus (oui par défaut), type de média (tous, vidéos, sons, images) | démarre quand un média déposé, enregistré (ingest) ou trouvé sur un stockage indexé est **prêt** (indexation terminée). Une exécution par version du fichier : relancer l'indexation ne relance pas le workflow ; une nouvelle version du fichier le relance |
| **Lancement manuel** | déclencheur | — | uniquement à la demande, bouton **Lancer** sur un média choisi par son ID court |
| **Écrire des métadonnées** | action | valeurs des champs descriptifs (Paramètres → champs de métadonnées) | remplit les champs choisis ; les autres champs ne changent pas. Valeurs validées comme sur la fiche (liste de choix, date, nombre…) |
| **Déplacer le média** | action | dossier cible | classe le média dans un autre dossier (comme le glisser-déposer) |
| **Send to** | action | stockage de playout, sous-dossier, remplacer un fichier du même nom | crée un envoi Send to, comme le bouton de la fiche ; le transcodage se fait sur le **worker FFmpeg**, jamais dans le moteur. Un nom déjà pris sans « remplacer » : l'étape échoue avec la raison |
| **Attendre** | contrôle | délai (1 s à 24 h) | met le job **en pause** avant la brique suivante (sans occuper de fil) |
| **Fin** | contrôle | issue (terminé ou en échec), message | termine l'exécution ici ; les autres branches encore en cours sont **abandonnées** |
| **Logs** | journal | niveau (information, avertissement, erreur), message | écrit le message dans les logs (Loki, `event="workflow_log"`) et dans l'historique de l'exécution |

Les messages (Logs, Fin) acceptent des variables : `{asset.code}`, `{asset.title}`, `{asset.filename}`,
`{asset.id}`, `{asset.kind}`, `{asset.fields.<clé>}`, `{workflow.name}`, `{run.id}`, `{date}`, `{time}`. Une
variable inconnue est refusée à l'enregistrement.

Un workflow a **un seul déclencheur**, au moins une brique d'action reliée, **50 briques** au plus et **aucune
boucle** (un lien ne peut pas revenir vers une brique déjà passée). Les paramètres et les liens sont validés à
l'enregistrement : dossier inaccessible, champ inconnu, destination non autorisée, lien impossible ; la brique en
cause est entourée de rouge sur le canevas et le message s'affiche dans son panneau.

## Créer un workflow

1. **Workflows → Nouveau workflow** (droit `workflows.manage`). Le canevas s'ouvre avec un déclencheur.
2. Choisir le déclencheur et ses paramètres dans le panneau de droite.
3. **Poser des briques** : glisser une brique de la palette (à gauche) sur le canevas, ou cliquer dessus pour
   l'ajouter et la relier après la brique choisie.
4. **Relier** : tirer la pastille de droite d'une brique (sa sortie) vers une autre brique, ou utiliser « Relier
   à… » dans le panneau. Un lien se choisit d'un clic et se retire avec Suppr ; une brique aussi.
5. **Enregistrer**. Décocher **Actif** pour préparer un workflow sans qu'il se déclenche.

Le canevas se déplace en tirant le fond, se zoome à la molette ou avec − / + ; **Ajuster** montre tout le workflow.
Clavier : Tab pour aller de brique en brique, flèches pour déplacer la brique choisie, Suppr pour la retirer.

**Modifier** les briques ou les liens crée une nouvelle version : les jobs en cours gardent la leur (copie du
graphe au lancement). Déplacer seulement des briques sur le canevas ne change pas la version.

**Jonctions** : une brique où arrivent plusieurs liens s'exécute **une seule fois**, quand toutes les branches qui
peuvent encore l'atteindre y sont arrivées (état « en attente des branches »). Une branche abandonnée n'est pas
attendue.

## Jobs (exécutions)

Chaque déclenchement crée un **job** qui avance de brique en brique. Le canevas du workflow choisi montre en
direct (rafraîchi toutes les 2,5 s) le nombre de jobs sur chaque brique (en attente, en action, en pause, en
échec) et anime chaque passage d'une brique à la suivante par un point qui suit le lien (désactivé si le système
demande moins d'animations).

Sous le canevas, le tableau **Jobs** liste les plus récents : média, état, **étapes avant la fin** (la plus longue
branche restante), briques où se trouve le job, erreur. Le chevron ouvre le détail des étapes et colore le chemin
suivi par ce job sur le canevas.

| État | Sens |
|---|---|
| En attente | le job attend son tour (ou, sur une jonction, les autres branches) |
| En action | une brique travaille |
| En pause | attente d'un délai (brique Attendre) ou d'un nouvel essai |
| Terminé | toutes les branches terminées, ou brique Fin « terminé » |
| En échec | une brique a échoué (les autres branches sont abandonnées) : **Relancer** reprend la brique en échec et les branches abandonnées ; les étapes réussies ne sont pas refaites |
| Abandonné | **Annuler**, ou branche arrêtée par une brique Fin ou par l'échec d'une autre branche |

Les jobs terminés sont supprimés après `JOBS_RETENTION_DAYS` jours (purge horaire de l'indexer) ; le workflow
reste. Supprimer un workflow supprime son historique (refusé tant qu'un job est en cours).

API : `GET /workflows/{id}/live` (jobs par brique et passages des 20 dernières secondes),
`GET /workflow-runs` (`state`, `steps_done`, `steps_left`, `current`).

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
  l'action dans la même transaction que « étape terminée » et « briques suivantes prêtes » (une étape par brique et
par job : une jonction n'est jamais exécutée deux fois). Arrêt brutal au milieu :
  rien n'est validé, l'étape est reprise. Plusieurs fils ou réplicas ne prennent jamais la même étape (vérifié sur
  PostgreSQL 18 : 4 fils, 60 exécutions de 3 étapes, chaque étape exécutée une seule fois).
- **Échec sans trace** : en cas d'erreur, la transaction est annulée (l'action ne laisse rien), puis l'échec est
  noté. Erreur passagère (base, réseau) : nouvel essai après 30 s, 60 s… (`WORKFLOW_MAX_ATTEMPTS`, 3 par défaut) ;
  erreur définitive (droit, média supprimé, valeur refusée) : échec immédiat.
- **Ordre** : les exécutions les plus anciennes passent d'abord.

## Charge

Le moteur ne fait que des requêtes courtes en base ; le travail lourd (Send to) est mis en file pour le worker
FFmpeg comme depuis l'interface. Il tourne sur un **nœud media** (Swarm), limité à 0,25 CPU et 192 Mo, et n'ajoute
à l'indexation qu'une requête sur les workflows actifs par média prêt. Sans workflow, rien ne change pour le reste de
Theia.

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
`folder`, `bool`, `choice`, `fields`, `storage`, `text`, `template`, `number`), sa catégorie de palette et
ses **sorties** (une par défaut ; plusieurs, par exemple « conforme » / « non conforme », la fonction renvoyant
`{"_port": "<sortie>"}`), une fonction de **validation** (appelée à
l'enregistrement avec les droits de l'auteur) et une fonction d'**exécution** (avec les droits du propriétaire,
dans la transaction de l'étape ; `BrickError` pour un échec, `Postpone` pour reprendre plus tard). L'interface lit
le catalogue (`GET /workflows/bricks`) : la nouvelle brique apparaît dans la palette sans autre changement.
Tests : `tests/test_workflows.py`.
