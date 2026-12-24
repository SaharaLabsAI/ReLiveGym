"""cron.next_after."""

from datetime import datetime, timezone

from rgym.harness import cron


def test_cron_next_after():
    t = datetime(2026, 10, 7, 7, 33, 17, tzinfo=timezone.utc)
    assert cron.next_after("0 * * * *", t) == datetime(2026, 10, 7, 8, 0, tzinfo=timezone.utc)
    assert cron.next_after("0 * * * *", datetime(2026, 10, 7, 8, 0)) == datetime(2026, 10, 7, 9, 0)
    # Wednesday 7 October: with both day fields restricted, the 13th or a Friday (the 9th) fires
    assert cron.next_after("0 9 13 * 5", t) == datetime(2026, 10, 9, 9, 0, tzinfo=timezone.utc)
    assert cron.next_after("0 9 13 * *", t) == datetime(2026, 10, 13, 9, 0, tzinfo=timezone.utc)
    assert cron.next_after("0 0 31 2 *", t) is None
