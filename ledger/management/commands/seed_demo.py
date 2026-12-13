from __future__ import annotations

from datetime import date
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser

from ledger.seed import seed


class Command(BaseCommand):
    help = "Seed a year of books for a sample bicycle repair shop. Safe to run twice."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--year", type=int, default=2025)
        parser.add_argument(
            "--close-through",
            type=date.fromisoformat,
            default=None,
            help="Close the books through this date (default: Nov 30 of --year).",
        )
        parser.add_argument("--no-close", action="store_true")
        parser.add_argument(
            "--no-demo-user", action="store_true", help="Skip creating the demo/demo login"
        )

    def handle(self, *args: Any, **opts: Any) -> None:
        year: int = opts["year"]
        close = None if opts["no_close"] else (opts["close_through"] or date(year, 11, 30))
        demo_user = settings.DEBUG and not opts["no_demo_user"]
        result = seed(year, close_through=close, demo_user=demo_user)
        self.stdout.write(
            self.style.SUCCESS(
                f"accounts created: {result.accounts_created}, "
                f"entries created: {result.entries_created}, "
                f"replayed: {result.entries_replayed}, reversals: {result.reversals}, "
                f"closed through: {result.closed_through}"
            )
        )
        if demo_user:
            self.stdout.write("Log in at /login/ as demo / demo (local development only).")
