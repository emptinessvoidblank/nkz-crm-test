"""Импорт событий CRM и дневная сводка для тестового задания НКЗ."""

from .core import connect, daily_summary, import_events, init_db, load_events

__all__ = ["connect", "daily_summary", "import_events", "init_db", "load_events"]
