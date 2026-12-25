"""Droits sur les outils et les actions sensibles (en plus des droits par dossier, mam.permissions).

- Attribués directement à un utilisateur (table user_capabilities) ou à un groupe (group_capabilities) ; les droits
  effectifs d'un compte sont l'union des deux. Un administrateur global (`users.is_admin`) les a tous.
- Droits d'**outils** (« voir » / « gérer ») : ouvrent une page et ses actions (Ingest, MXL, Stockage…).
- Droits d'**action sur les médias** : s'ajoutent au droit du dossier, sans le remplacer (ex. Send to = `assets.send`
  ET dépôt sur le dossier du média).
- Comptes créés (interface, API, CLI, synchronisation AD) : DEFAULT_CAPABILITIES, qui reproduisent l'accès d'un
  compte ordinaire avant l'introduction de ces droits (migration 0030).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Capability:
    key: str
    label: str
    description: str
    category: str
    kind: str          # tool | action


CATALOG: tuple[Capability, ...] = (
    Capability("ingest.view", "Voir", "page Ingest : sources, enregistrements, adresse de connexion, suivi", "Ingest", "tool"),
    Capability("ingest.manage", "Gérer", "créer, modifier, tester, redémarrer et supprimer des sources ; relancer un "
               "enregistrement", "Ingest", "tool"),
    Capability("ingest.record", "Enregistrer (REC / STOP)", "démarrer, arrêter et planifier l'enregistrement d'une source SRT "
               "(droit de dépôt sur le dossier de destination aussi requis)", "Ingest", "tool"),
    Capability("mxl.view", "Voir", "page MXL : état du domaine, flux, aperçu en direct", "MXL", "tool"),
    Capability("mxl.manage", "Gérer", "domaine par défaut, démarrer et arrêter des enregistrements MXL", "MXL", "tool"),
    Capability("storages.view", "Voir", "page Stockage : stockages, état, historique des scans", "Stockage", "tool"),
    Capability("storages.manage", "Gérer", "ajouter, modifier, tester et supprimer des stockages SMB/NFS", "Stockage", "tool"),
    Capability("storages.scan", "Lancer un scan", "indexer maintenant le contenu d'un stockage", "Stockage", "tool"),
    Capability("workflows.view", "Voir", "page Workflows : workflows, exécutions et leurs étapes", "Workflows", "tool"),
    Capability("workflows.manage", "Gérer", "créer, modifier, activer et supprimer des workflows ; les lancer sur un média, "
               "relancer ou annuler une exécution (les actions s'exécutent avec les droits du compte qui enregistre)",
               "Workflows", "tool"),
    Capability("workflows.run", "Lancer", "lancer un workflow actif sur un média que l'on peut lire (compris dans « Gérer ») ; "
               "ses briques agissent avec les droits du propriétaire du workflow", "Workflows", "tool"),
    Capability("workflows.approve", "Valider", "valider ou refuser les jobs qui attendent une décision (brique « Validation "
               "par une personne ») ; lecture du média requise", "Workflows", "tool"),
    Capability("settings.manage", "Gérer", "format pivot et champs de métadonnées descriptives", "Paramètres", "tool"),
    Capability("users.manage", "Gérer les comptes", "créer, modifier, désactiver et supprimer des comptes ; leurs droits",
               "Utilisateurs", "tool"),
    Capability("groups.manage", "Gérer les groupes", "créer, modifier et supprimer des groupes ; leurs membres et leurs "
               "droits", "Utilisateurs", "tool"),
    Capability("directory.manage", "Gérer", "synchronisation de l'annuaire AD/LDAP et groupes liés (serveur et recherche : administrateurs)", "Annuaire", "tool"),
    Capability("activity.view", "Voir", "page Activité : services, workers, files de tâches", "Activité", "tool"),
    Capability("stats.view", "Voir les statistiques", "page Activité : heures ingérées, livrées et stockées par service, et passages à "
               "l'antenne (tous dossiers confondus)", "Activité", "tool"),
    Capability("rundowns.view", "Voir", "page Conduites : conduites de la rédaction et état de leurs vidéos ; médias à glisser dans un sujet",
               "Conduites", "tool"),
    Capability("rundowns.edit", "Associer un média", "associer un média à une vidéo attendue par la rédaction, ou retirer cette demande",
               "Conduites", "tool"),
    Capability("audit.view", "Consulter", "journal d'audit (connexions, droits, dépôts, suppressions…)", "Audit", "tool"),
    Capability("assets.download", "Télécharger l'original", "original, versions précédentes et format pivot (droit de "
               "lecture du dossier aussi requis)", "Actions sur les médias", "action"),
    Capability("assets.send", "Send to", "envoyer un média lisible vers les stockages de playout choisis ci-dessous, ou "
               "vers ceux dont on a le droit de dépôt sur le dossier", "Actions sur les médias", "action"),
    Capability("assets.classify", "Classer en lecture seule", "déplacer un média dans un dossier où l'on n'a que la "
               "lecture (droit de modification du dossier d'origine toujours requis)", "Actions sur les médias", "action"),
    Capability("jobs.retry", "Relancer les traitements", "indexation, vignette, proxy, format pivot (droit de "
               "modification du dossier aussi requis)", "Actions sur les médias", "action"),
    Capability("jobs.remove", "Retirer des jobs", "retirer un job de la page Jobs (droit de suppression du dossier aussi "
               "requis)", "Actions sur les médias", "action"),
    Capability("assets.archive", "Archiver et restaurer", "envoyer l'original vers une archive et le retirer du stockage de Theia, le rapatrier, ou "
               "rapatrier seulement un subclip (droit de modification du dossier aussi requis ; dépôt pour un subclip)", "Actions sur les médias", "action"),
    Capability("assets.delete", "Supprimer des médias", "suppression définitive (droit de suppression du dossier aussi "
               "requis)", "Actions sur les médias", "action"),
)
KEYS: frozenset[str] = frozenset(c.key for c in CATALOG)
ACTION_KEYS: frozenset[str] = frozenset(c.key for c in CATALOG if c.kind == "action")
# Utilisables avec un token d'API (dans la limite de ses permissions) : actions sur les médias et consultations déjà
# ouvertes aux tokens avant ces droits. Les autres (gestion des outils) exigent une session, comme avant.
# (« users.manage » passe aussi avec un token muni de la permission « users », pour la seule création et la liste
# des comptes : voir mam.api.deps.require_user_admin.)
TOKEN_KEYS: frozenset[str] = ACTION_KEYS | {"ingest.view", "activity.view"}

# Accès d'un compte ordinaire avant ces droits : vue Ingest et Activité, et toutes les actions sur les médias (alors
# déduites des seuls droits du dossier). Les outils de gestion étaient réservés aux administrateurs.
DEFAULT_CAPABILITIES: frozenset[str] = frozenset({
    "ingest.view", "activity.view", "assets.download", "assets.send", "jobs.retry", "jobs.remove", "assets.delete"})
