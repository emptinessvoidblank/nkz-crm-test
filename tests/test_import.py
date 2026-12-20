from __future__ import annotations

import copy
from decimal import Decimal
from pathlib import Path

from nkz_import.core import connect, daily_summary, import_events, load_events

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_EVENTS = ROOT / "examples" / "events.jsonl"
DAY = "2026-01-10"


def make_conn(tmp_path):
    return connect(tmp_path / "test.sqlite")


def test_repeat_import_is_idempotent(tmp_path):
    conn = make_conn(tmp_path)
    events = load_events(EXAMPLE_EVENTS)

    first = import_events(conn, events)
    second = import_events(conn, list(events))
    summary = daily_summary(conn, DAY)

    assert first.applied == len(events) - 2
    assert first.skipped_duplicates == 2
    assert second.applied == 0
    assert second.skipped_duplicates == len(events)
    assert summary == {
        "date": DAY,
        "unique_leads": 3,
        "first_prepayments_count": 1,
        "first_prepayments_amount_rub": Decimal("6000"),
        "sold_domo_nights": 2,
    }


def test_reversed_event_order_gives_same_summary(tmp_path):
    conn = make_conn(tmp_path)
    events = load_events(EXAMPLE_EVENTS)

    import_events(conn, list(reversed(events)))
    summary = daily_summary(conn, DAY)

    assert summary["unique_leads"] == 3
    assert summary["first_prepayments_count"] == 1
    assert summary["first_prepayments_amount_rub"] == Decimal("6000")
    assert summary["sold_domo_nights"] == 2


def test_semantic_duplicates_do_not_change_metrics(tmp_path):
    conn = make_conn(tmp_path)
    events = load_events(EXAMPLE_EVENTS)

    repeated_lead = copy.deepcopy(events[0])
    repeated_lead["event_id"] = "E001-RETRY-FROM-TRANSPORT"
    repeated_payment = copy.deepcopy(events[5])
    repeated_payment["event_id"] = "E005-RETRY-FROM-TRANSPORT"

    import_events(conn, [*events, repeated_lead, repeated_payment])
    summary = daily_summary(conn, DAY)

    assert summary["unique_leads"] == 3
    assert summary["first_prepayments_count"] == 1
    assert summary["first_prepayments_amount_rub"] == Decimal("6000")
    assert summary["sold_domo_nights"] == 2


def test_form_is_linked_to_late_visit(tmp_path):
    conn = make_conn(tmp_path)
    events = load_events(EXAMPLE_EVENTS)
    import_events(conn, events)

    lead = conn.execute(
        "SELECT visit_id FROM leads WHERE source=? AND source_account=? AND external_id=?",
        ("site_form", "site", "F1"),
    ).fetchone()
    visit = conn.execute("SELECT visit_id FROM visits WHERE visit_id='V1'").fetchone()

    assert lead["visit_id"] == "V1"
    assert visit["visit_id"] == "V1"


def test_same_external_id_in_different_vk_cabinets_is_not_a_duplicate(tmp_path):
    conn = make_conn(tmp_path)
    import_events(conn, load_events(EXAMPLE_EVENTS))

    count = conn.execute(
        "SELECT COUNT(*) AS value FROM leads WHERE source='vk' AND external_id='42'"
    ).fetchone()["value"]
    assert count == 2
