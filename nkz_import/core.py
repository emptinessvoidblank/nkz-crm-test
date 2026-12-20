from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class ImportResult:
    applied: int
    skipped_duplicates: int


def parse_msk(value: str) -> datetime:
    """Парсит ISO-дату и приводит её к московскому времени."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK)
    return dt.astimezone(MSK)


def normalize_time(value: str) -> tuple[str, str]:
    dt = parse_msk(value)
    return dt.isoformat(timespec="seconds"), dt.date().isoformat()


def money_to_minor(value) -> int:
    amount = Decimal(str(value))
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;

        CREATE TABLE IF NOT EXISTS raw_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );

        -- Натуральный ключ заявки: источник + кабинет + внешний ID.
        -- Поэтому ID 42 из ВК-1 и ID 42 из ВК-2 остаются разными заявками.
        CREATE TABLE IF NOT EXISTS leads (
            source TEXT NOT NULL,
            source_account TEXT NOT NULL,
            external_id TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            first_seen_date TEXT NOT NULL,
            visit_id TEXT,
            PRIMARY KEY (source, source_account, external_id)
        );

        CREATE TABLE IF NOT EXISTS visits (
            visit_id TEXT PRIMARY KEY,
            occurred_at TEXT NOT NULL,
            occurred_date TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bookings (
            booking_id TEXT PRIMARY KEY,
            lead_source TEXT NOT NULL,
            lead_account TEXT NOT NULL,
            lead_external_id TEXT NOT NULL,
            domo_nights INTEGER NOT NULL CHECK (domo_nights >= 0),
            created_at TEXT NOT NULL,
            created_date TEXT NOT NULL
        );

        -- Отмена хранится отдельным фактом, чтобы событие могло прийти
        -- раньше создания брони или в другой партии импорта.
        CREATE TABLE IF NOT EXISTS booking_cancellations (
            booking_id TEXT PRIMARY KEY,
            canceled_at TEXT NOT NULL,
            canceled_date TEXT NOT NULL
        );

        -- Платеж тоже не требует, чтобы бронь уже была загружена:
        -- связь восстановится после прихода события брони.
        CREATE TABLE IF NOT EXISTS payments (
            payment_id TEXT PRIMARY KEY,
            booking_id TEXT NOT NULL,
            amount_minor INTEGER NOT NULL CHECK (amount_minor >= 0),
            kind TEXT NOT NULL CHECK (kind IN ('first_prepayment', 'additional')),
            occurred_at TEXT NOT NULL,
            occurred_date TEXT NOT NULL
        );
        """
    )


def event_fingerprint(event: dict) -> str:
    material = {
        "type": event.get("type"),
        "occurred_at": event.get("occurred_at"),
        "payload": event.get("payload"),
    }
    encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_events(path: str | Path) -> list[dict]:
    events: list[dict] = []
    for line_number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Некорректный JSON в строке {line_number}: {exc}") from exc
        events.append(event)
    return events


def import_events(conn: sqlite3.Connection, events: Iterable[dict]) -> ImportResult:
    init_db(conn)
    applied = 0
    skipped = 0
    with conn:
        for event in events:
            event_type = event.get("type")
            occurred_at = event.get("occurred_at")
            payload = event.get("payload")
            if not event_type or not occurred_at or not isinstance(payload, dict):
                raise ValueError("Каждое событие должно содержать type, occurred_at и объект payload")

            normalized_at, _ = normalize_time(occurred_at)
            event_id = str(event.get("event_id") or event_fingerprint(event))
            cursor = conn.execute(
                "INSERT OR IGNORE INTO raw_events(event_id, event_type, occurred_at, payload_json) VALUES (?, ?, ?, ?)",
                (event_id, event_type, normalized_at, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
            )
            if cursor.rowcount == 0:
                skipped += 1
                continue

            apply_event(conn, event_type, normalized_at, payload)
            applied += 1
    return ImportResult(applied=applied, skipped_duplicates=skipped)


def upsert_lead(
    conn: sqlite3.Connection,
    lead: dict,
    occurred_at: str,
    visit_id: str | None = None,
) -> None:
    source = str(lead["source"])
    account = str(lead["source_account"])
    external_id = str(lead["external_id"])
    iso_at, day = normalize_time(occurred_at)
    new_dt = parse_msk(iso_at)

    row = conn.execute(
        "SELECT * FROM leads WHERE source=? AND source_account=? AND external_id=?",
        (source, account, external_id),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO leads(source, source_account, external_id, first_seen_at, first_seen_date, visit_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (source, account, external_id, iso_at, day, visit_id),
        )
        return

    old_dt = parse_msk(row["first_seen_at"])
    best_at = iso_at if new_dt < old_dt else row["first_seen_at"]
    best_date = parse_msk(best_at).date().isoformat()
    best_visit = row["visit_id"] or visit_id
    conn.execute(
        """
        UPDATE leads
        SET first_seen_at=?, first_seen_date=?, visit_id=?
        WHERE source=? AND source_account=? AND external_id=?
        """,
        (best_at, best_date, best_visit, source, account, external_id),
    )


def upsert_visit(conn: sqlite3.Connection, visit_id: str, occurred_at: str) -> None:
    iso_at, day = normalize_time(occurred_at)
    row = conn.execute("SELECT occurred_at FROM visits WHERE visit_id=?", (visit_id,)).fetchone()
    if row is None or parse_msk(iso_at) < parse_msk(row["occurred_at"]):
        conn.execute(
            """
            INSERT INTO visits(visit_id, occurred_at, occurred_date) VALUES (?, ?, ?)
            ON CONFLICT(visit_id) DO UPDATE SET occurred_at=excluded.occurred_at, occurred_date=excluded.occurred_date
            """,
            (visit_id, iso_at, day),
        )


def upsert_booking(conn: sqlite3.Connection, payload: dict, occurred_at: str) -> None:
    lead = payload["lead"]
    upsert_lead(conn, lead, occurred_at)
    booking_id = str(payload["booking_id"])
    nights = int(payload["domo_nights"])
    iso_at, day = normalize_time(occurred_at)

    row = conn.execute("SELECT created_at FROM bookings WHERE booking_id=?", (booking_id,)).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO bookings(
                booking_id, lead_source, lead_account, lead_external_id,
                domo_nights, created_at, created_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                booking_id,
                str(lead["source"]),
                str(lead["source_account"]),
                str(lead["external_id"]),
                nights,
                iso_at,
                day,
            ),
        )
        return

    # Повтор события не создаёт вторую бронь. Время создания оставляем самое раннее,
    # количество домо-ночей обновляем идемпотентно по последней версии события.
    best_at = iso_at if parse_msk(iso_at) < parse_msk(row["created_at"]) else row["created_at"]
    conn.execute(
        "UPDATE bookings SET domo_nights=?, created_at=?, created_date=? WHERE booking_id=?",
        (nights, best_at, parse_msk(best_at).date().isoformat(), booking_id),
    )


def upsert_cancellation(conn: sqlite3.Connection, payload: dict, occurred_at: str) -> None:
    booking_id = str(payload["booking_id"])
    iso_at, day = normalize_time(occurred_at)
    row = conn.execute(
        "SELECT canceled_at FROM booking_cancellations WHERE booking_id=?",
        (booking_id,),
    ).fetchone()
    if row is None or parse_msk(iso_at) < parse_msk(row["canceled_at"]):
        conn.execute(
            """
            INSERT INTO booking_cancellations(booking_id, canceled_at, canceled_date) VALUES (?, ?, ?)
            ON CONFLICT(booking_id) DO UPDATE SET canceled_at=excluded.canceled_at, canceled_date=excluded.canceled_date
            """,
            (booking_id, iso_at, day),
        )


def insert_payment(conn: sqlite3.Connection, payload: dict, occurred_at: str) -> None:
    payment_id = str(payload["payment_id"])
    booking_id = str(payload["booking_id"])
    amount_minor = money_to_minor(payload["amount"])
    kind = str(payload.get("kind", "first_prepayment"))
    iso_at, day = normalize_time(occurred_at)

    row = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
    if row is not None:
        same = (
            row["booking_id"] == booking_id
            and row["amount_minor"] == amount_minor
            and row["kind"] == kind
            and row["occurred_at"] == iso_at
        )
        if not same:
            raise ValueError(f"Платёж {payment_id} пришёл повторно с другими данными")
        return

    conn.execute(
        """
        INSERT INTO payments(payment_id, booking_id, amount_minor, kind, occurred_at, occurred_date)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (payment_id, booking_id, amount_minor, kind, iso_at, day),
    )


def apply_event(conn: sqlite3.Connection, event_type: str, occurred_at: str, payload: dict) -> None:
    if event_type == "lead_created":
        upsert_lead(conn, payload, occurred_at, payload.get("visit_id"))
    elif event_type == "visit_created":
        upsert_visit(conn, str(payload["visit_id"]), occurred_at)
    elif event_type == "booking_created":
        upsert_booking(conn, payload, occurred_at)
    elif event_type == "booking_canceled":
        upsert_cancellation(conn, payload, occurred_at)
    elif event_type == "payment_received":
        insert_payment(conn, payload, occurred_at)
    else:
        raise ValueError(f"Неизвестный тип события: {event_type}")


def daily_summary(conn: sqlite3.Connection, day: str) -> dict:
    """Агрегаты дня по Москве. Отменённые брони исключаются из проданных домо-ночей."""
    datetime.fromisoformat(day)  # быстрая валидация формата YYYY-MM-DD

    leads = conn.execute(
        "SELECT COUNT(*) AS value FROM leads WHERE first_seen_date=?",
        (day,),
    ).fetchone()["value"]

    prepayment = conn.execute(
        """
        SELECT COUNT(*) AS count, COALESCE(SUM(amount_minor), 0) AS amount_minor
        FROM payments
        WHERE kind='first_prepayment' AND occurred_date=?
        """,
        (day,),
    ).fetchone()

    nights = conn.execute(
        """
        SELECT COALESCE(SUM(b.domo_nights), 0) AS value
        FROM bookings b
        LEFT JOIN booking_cancellations c ON c.booking_id = b.booking_id
        WHERE b.created_date=? AND c.booking_id IS NULL
        """,
        (day,),
    ).fetchone()["value"]

    return {
        "date": day,
        "unique_leads": int(leads),
        "first_prepayments_count": int(prepayment["count"]),
        "first_prepayments_amount_rub": Decimal(prepayment["amount_minor"]) / Decimal(100),
        "sold_domo_nights": int(nights),
    }
