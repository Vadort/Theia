"""Planification des enregistrements SRT : créneaux (occurrences), répétitions, marges et conflits. Fonctions pures.

Une planification décrit un premier créneau [starts_at, ends_at[ (instants UTC) saisi dans le fuseau du navigateur
(`timezone`, nom IANA). Les répétitions se calculent dans ce fuseau : « chaque jour à 13:00 » reste à 13:00 heure
locale, changement d'heure compris (la durée du créneau, elle, est constante).

- repeat : « none » (une fois), « daily » (chaque jour), « weekdays » (du lundi au vendredi), « weekly » (jours
  choisis, `repeat_days` : 0 = lundi … 6 = dimanche) ; `repeat_until` : dernier jour inclus (date locale), sinon sans fin.
- Marges : l'enregistrement commence `pre_roll_seconds` avant le créneau et finit `post_roll_seconds` après.
- `skipped` : débuts (ISO, UTC) des occurrences annulées une à une (STOP pendant un créneau, « Annuler cette
  occurrence »).
"""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPEATS = ("none", "daily", "weekdays", "weekly")
MAX_MARGIN_SECONDS = 600
MAX_DURATION = timedelta(hours=24)
CONFLICT_HORIZON = timedelta(days=366)       # répétitions sans fin : conflits vérifiés sur un an


@dataclass(frozen=True)
class Rule:
    starts_at: datetime
    ends_at: datetime
    timezone: str = "UTC"
    repeat: str = "none"
    repeat_days: tuple[int, ...] = ()
    repeat_until: date | None = None
    pre_roll_seconds: int = 0
    post_roll_seconds: int = 0
    skipped: frozenset[str] = frozenset()

    @classmethod
    def of(cls, s) -> "Rule":
        """Depuis un objet (modèle IngestSchedule ou équivalent)."""
        return cls(starts_at=aware(s.starts_at), ends_at=aware(s.ends_at), timezone=s.timezone or "UTC",
                   repeat=s.repeat or "none", repeat_days=tuple(s.repeat_days or ()), repeat_until=s.repeat_until,
                   pre_roll_seconds=s.pre_roll_seconds or 0, post_roll_seconds=s.post_roll_seconds or 0,
                   skipped=frozenset(s.skipped or ()))

    @property
    def duration(self) -> timedelta:
        return self.ends_at - self.starts_at

    @property
    def pre(self) -> timedelta:
        return timedelta(seconds=self.pre_roll_seconds)

    @property
    def post(self) -> timedelta:
        return timedelta(seconds=self.post_roll_seconds)


def aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"fuseau horaire inconnu : « {name} »") from exc


def iso(dt: datetime) -> str:
    return aware(dt).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _days(rule: Rule, from_day: date | None = None) -> Iterator[date]:
    """Jours locaux des occurrences, à partir du premier (ou de `from_day` s'il est postérieur)."""
    tz = zone(rule.timezone)
    day = rule.starts_at.astimezone(tz).date()
    if from_day is not None and rule.repeat != "none" and from_day > day:
        day = from_day
    while rule.repeat_until is None or day <= rule.repeat_until:
        if (rule.repeat in ("none", "daily") or (rule.repeat == "weekdays" and day.weekday() < 5)
                or (rule.repeat == "weekly" and day.weekday() in rule.repeat_days)):
            yield day
        if rule.repeat == "none":
            return
        day += timedelta(days=1)


def occurrences(rule: Rule, since: datetime, until: datetime, *, with_skipped: bool = False) -> Iterator[tuple[datetime, datetime]]:
    """Créneaux [début, fin[ (UTC, sans les marges) qui chevauchent [since, until[ (marges comprises)."""
    tz = zone(rule.timezone)
    local_time: time = rule.starts_at.astimezone(tz).timetz().replace(tzinfo=None)
    # On saute directement près de la plage demandée (répétition ancienne : pas de parcours depuis le premier jour).
    from_day = (since - rule.duration - rule.post).astimezone(tz).date() - timedelta(days=2)
    for day in _days(rule, from_day):
        start = datetime.combine(day, local_time, tzinfo=tz).astimezone(timezone.utc)
        if start < rule.starts_at:              # (jour du premier créneau calculé dans un autre fuseau)
            continue
        end = start + rule.duration
        if start - rule.pre >= until:
            return
        if end + rule.post <= since:
            continue
        if not with_skipped and iso(start) in rule.skipped:
            continue
        yield start, end


def active(rule: Rule, now: datetime) -> tuple[datetime, datetime] | None:
    """Créneau en cours à `now`, marges comprises (None sinon)."""
    for start, end in occurrences(rule, now - rule.duration - rule.post - timedelta(days=1), now + rule.pre + timedelta(seconds=1)):
        if start - rule.pre <= now < end + rule.post:
            return start, end
    return None


def overlaps(a: Rule, b: Rule, *, horizon: timedelta = CONFLICT_HORIZON) -> tuple[datetime, datetime] | None:
    """Premier créneau de `a` qui chevauche un créneau de `b` (marges comprises) ; None si aucun conflit."""
    since = min(a.starts_at, b.starts_at) - a.pre - b.pre
    until = max(a.starts_at, b.starts_at) + horizon
    others = [(s - b.pre, e + b.post) for s, e in occurrences(b, since, until)]
    if not others:
        return None
    for s, e in occurrences(a, since, until):
        lo, hi = s - a.pre, e + a.post
        for os_, oe in others:
            if lo < oe and os_ < hi:
                return s, e
    return None


def validate(rule: Rule, now: datetime) -> None:
    """Contrôles de saisie (ValueError avec un message compréhensible)."""
    zone(rule.timezone)
    if rule.ends_at <= rule.starts_at:
        raise ValueError("la fin doit être après le début")
    if rule.duration > MAX_DURATION:
        raise ValueError("un créneau dure 24 h au plus")
    if rule.repeat not in REPEATS:
        raise ValueError(f"répétition inconnue : « {rule.repeat} »")
    if rule.repeat == "weekly" and (not rule.repeat_days or any(d not in range(7) for d in rule.repeat_days)):
        raise ValueError("choisissez au moins un jour de la semaine")
    if rule.repeat == "none" and rule.ends_at + rule.post <= now:
        raise ValueError("ce créneau est déjà passé")
    if rule.repeat_until is not None and rule.repeat_until < rule.starts_at.astimezone(zone(rule.timezone)).date():
        raise ValueError("la date de fin de répétition précède le premier créneau")
    for margin in (rule.pre_roll_seconds, rule.post_roll_seconds):
        if not 0 <= margin <= MAX_MARGIN_SECONDS:
            raise ValueError(f"marge entre 0 et {MAX_MARGIN_SECONDS // 60} minutes")
    if next(occurrences(rule, rule.starts_at - rule.pre, rule.starts_at + CONFLICT_HORIZON), None) is None:
        raise ValueError("aucun créneau ne correspond à cette répétition")
