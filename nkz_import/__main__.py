from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path

from .core import connect, daily_summary, import_events, load_events


def json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(type(value).__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Импорт событий CRM и дневная SQL-сводка")
    parser.add_argument("--db", default="nkz.sqlite", help="Путь к SQLite-базе")
    subparsers = parser.add_subparsers(dest="command", required=True)

    import_parser = subparsers.add_parser("import", help="Импортировать JSONL-файл событий")
    import_parser.add_argument("events", type=Path, help="Путь к events.jsonl")

    summary_parser = subparsers.add_parser("summary", help="Показать дневную сводку")
    summary_parser.add_argument("--date", required=True, help="Дата по Москве, YYYY-MM-DD")
    summary_parser.add_argument("--json", action="store_true", help="Вывести JSON вместо таблицы")

    args = parser.parse_args()
    conn = connect(args.db)

    if args.command == "import":
        result = import_events(conn, load_events(args.events))
        print(json.dumps({"applied": result.applied, "skipped_duplicates": result.skipped_duplicates}, ensure_ascii=False))
        return

    summary = daily_summary(conn, args.date)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, default=json_default))
    else:
        print(f"Дата: {summary['date']}")
        print(f"Уникальные заявки: {summary['unique_leads']}")
        print(f"Первые предоплаты: {summary['first_prepayments_count']} на {summary['first_prepayments_amount_rub']:.2f} руб.")
        print(f"Проданные домо-ночи: {summary['sold_domo_nights']}")


if __name__ == "__main__":
    main()
