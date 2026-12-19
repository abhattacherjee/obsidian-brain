from datetime import date

import pytest

from timeline import period_labels


@pytest.mark.parametrize(
    ("day", "week", "month", "quarter"),
    [
        ("2026-09-28", "2026-W40", "2026-10", "2026-Q4"),
        ("2026-11-01", "2026-W44", "2026-10", "2026-Q4"),
        ("2026-11-02", "2026-W45", "2026-11", "2026-Q4"),
        ("2027-01-01", "2026-W53", "2026-12", "2026-Q4"),
    ],
)
def test_thursday_owns_the_iso_week(day, week, month, quarter):
    assert period_labels(date.fromisoformat(day)) == (day, week, month, quarter)
