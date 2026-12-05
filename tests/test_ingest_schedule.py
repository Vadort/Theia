"""Planification des enregistrements : créneaux, répétitions (heure locale, changement d'heure), marges, conflits."""
from datetime import date, datetime, timedelta, timezone

import pytest

from mam.ingest.schedule import Rule, active, iso, occurrences, overlaps, validate

UTC = timezone.utc


def paris(y, mo, d, h, mi=0):
    from zoneinfo import ZoneInfo
    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("Europe/Paris")).astimezone(UTC)


def rule(start, minutes=30, **kw):
    return Rule(starts_at=start, ends_at=start + timedelta(minutes=minutes), timezone=kw.pop("timezone", "Europe/Paris"), **kw)


def test_single_occurrence_and_margins():
    r = rule(paris(2026, 12, 7, 13), pre_roll_seconds=60, post_roll_seconds=120)
    assert list(occurrences(r, paris(2026, 12, 1, 0), paris(2026, 12, 31, 0))) == [(paris(2026, 12, 7, 13), paris(2026, 12, 7, 13, 30))]
    assert active(r, paris(2026, 12, 7, 12, 58)) is None
    assert active(r, paris(2026, 12, 7, 12, 59)) == (paris(2026, 12, 7, 13), paris(2026, 12, 7, 13, 30))   # marge avant
    assert active(r, paris(2026, 12, 7, 13, 31)) is not None                                               # marge après
    assert active(r, paris(2026, 12, 7, 13, 32)) is None


def test_daily_keeps_local_time_across_dst():
    """Chaque jour à 13:00 heure de Paris, de part et d'autre du passage à l'heure d'été (29 mars 2026)."""
    r = rule(paris(2026, 3, 27, 13), repeat="daily", repeat_until=date(2026, 3, 31))
    starts = [s for s, _ in occurrences(r, paris(2026, 3, 1, 0), paris(2026, 5, 1, 0))]
    assert [s.astimezone(paris(2026, 1, 1, 0).tzinfo) for s in starts] == starts
    assert [(s.hour, s.minute) for s in starts] == [(12, 0), (12, 0), (11, 0), (11, 0), (11, 0)]   # UTC : 13:00 locales
    assert len(starts) == 5                                                                        # jusqu'au 31 inclus


def test_weekdays_weekly_and_skipped():
    friday = paris(2026, 12, 4, 19)
    wd = rule(friday, repeat="weekdays")
    days = [s.astimezone(UTC).date().isoformat() for s, _ in occurrences(wd, friday, friday + timedelta(days=7))]
    assert days == ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
    wk = rule(friday, repeat="weekly", repeat_days=(1, 4))                                         # mardi, vendredi
    days = [s.date().isoformat() for s, _ in occurrences(wk, friday, friday + timedelta(days=14))]
    assert days == ["2026-12-04", "2026-12-08", "2026-12-11", "2026-12-15"]
    skipped = rule(friday, repeat="weekdays", skipped=frozenset({iso(paris(2026, 12, 7, 19))}))
    assert active(skipped, paris(2026, 12, 7, 19, 10)) is None and active(skipped, paris(2026, 12, 8, 19, 10))


def test_far_future_occurrence_found_quickly():
    r = rule(paris(2026, 1, 1, 6), repeat="daily")
    assert active(r, paris(2029, 6, 15, 6, 10)) == (paris(2029, 6, 15, 6), paris(2029, 6, 15, 6, 30))


def test_conflicts_with_margins_and_repeats():
    a = rule(paris(2026, 12, 7, 13), repeat="daily")
    assert overlaps(rule(paris(2026, 12, 9, 13, 15)), a) == (paris(2026, 12, 9, 13, 15), paris(2026, 12, 9, 13, 45))
    assert overlaps(rule(paris(2026, 12, 9, 13, 30)), a) is None                                  # bout à bout : permis
    assert overlaps(rule(paris(2026, 12, 9, 13, 30), pre_roll_seconds=60), a)                    # marge avant : conflit
    assert overlaps(rule(paris(2026, 12, 6, 13, 15)), a) is None                                  # avant la série
    weekly = rule(paris(2026, 12, 12, 13), repeat="weekly", repeat_days=(5,))                     # samedis
    assert overlaps(weekly, a) and overlaps(weekly, rule(paris(2026, 12, 7, 13), repeat="weekdays")) is None


@pytest.mark.parametrize("over, message", [
    ({"minutes": -5}, "fin doit être après"), ({"minutes": 25 * 60}, "24 h"),
    ({"repeat": "weekly"}, "au moins un jour"), ({"timezone": "Mars/Olympus"}, "fuseau"),
    ({"pre_roll_seconds": 3600}, "marge"), ({"repeat": "daily", "repeat_until": date(2026, 12, 1)}, "précède"),
])
def test_validation(over, message):
    minutes = over.pop("minutes", 30)
    with pytest.raises(ValueError, match=message):
        validate(rule(paris(2026, 12, 7, 13), minutes, **over), paris(2026, 12, 5, 12))


def test_past_single_slot_refused():
    with pytest.raises(ValueError, match="déjà passé"):
        validate(rule(paris(2026, 12, 1, 13)), paris(2026, 12, 5, 12))
