from __future__ import annotations

import random
import signal
import threading
import time as time_module
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from rich.console import Console

from .config import AppConfig, default_state_path
from .libcal import BookingError, LibCalClient, NetworkError, ParseError, RateLimitError
from .selector import pick
from .state import StateStore


@dataclass(frozen=True)
class LoopResult:
    live_posts: int = 0
    live_attempts: int = 0
    dry_run_matches: int = 0
    retry_after_seconds: int | None = None
    transient_failure: bool = False


def run_once(
    config: AppConfig,
    *,
    store: StateStore | None = None,
    client: LibCalClient | None = None,
    dry_run: bool | None = None,
    today: date | None = None,
    console: Console | None = None,
) -> LoopResult:
    console = console or Console()
    store = store or StateStore(default_state_path())
    actual_today = today or date.today()
    actual_dry_run = config.daemon.dry_run if dry_run is None else dry_run
    owns_client = client is None
    client = client or LibCalClient()
    live_posts = 0
    live_attempts = 0
    dry_run_matches = 0

    try:
        with store.locked() as state:
            state.prune_before(actual_today)
            targets = [
                actual_today + timedelta(days=offset)
                for offset in range(config.preferences.days_ahead + 1)
            ]
            uncovered = [day for day in targets if not state.is_covered(day)]

            for day in uncovered:
                try:
                    html = client.fetch_availability(day)
                except RateLimitError as exc:
                    state.add_failure(day, str(exc))
                    state.mark_polled()
                    return LoopResult(
                        retry_after_seconds=exc.retry_after_seconds,
                        transient_failure=True,
                    )
                except NetworkError as exc:
                    state.add_failure(day, str(exc))
                    state.mark_polled()
                    return LoopResult(transient_failure=True)

                try:
                    slots = client_parse_sids(html, day)
                except ParseError as exc:
                    state.add_failure(day, str(exc))
                    _dump_debug_availability(store.path.parent, day, html)
                    console.log(f"[red]parse failure for {day}:[/red] {exc}")
                    continue

                block = pick(slots, config.preferences)
                if block is None:
                    state.add_failure(day, "no acceptable slots in window")
                    console.log(f"no acceptable slots for {day}")
                    continue

                if actual_dry_run:
                    dry_run_matches += 1
                    console.log(f"DRY: would book {block.label} ({block.sid_pipe})")
                    continue

                try:
                    live_attempts += 1
                    result = client.book(block, config.user, config.libcal.uid_field_name)
                except (BookingError, NetworkError) as exc:
                    state.add_failure(day, str(exc))
                    console.log(f"[red]booking failed for {day}:[/red] {exc}")
                    if isinstance(exc, NetworkError):
                        state.mark_polled()
                        return LoopResult(
                            live_attempts=live_attempts,
                            transient_failure=True,
                        )
                    break

                state.add_booking(day, block, result)
                live_posts += 1
                if result.confirmation_pending:
                    console.log(
                        f"[yellow]confirmation pending[/yellow] for {block.label}; "
                        "check your email to finish the reservation"
                    )
                else:
                    console.log(f"[green]booked[/green] {block.label}")
                break

            state.mark_polled()
    finally:
        if owns_client:
            client.close()

    return LoopResult(
        live_posts=live_posts,
        live_attempts=live_attempts,
        dry_run_matches=dry_run_matches,
    )


def run_forever(config: AppConfig, *, dry_run: bool | None = None) -> None:
    console = Console()
    stop = threading.Event()

    def _request_stop(signum, frame):
        stop.set()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    failure_streak = 0
    console.log("RoomMonitor started")
    with LibCalClient() as client:
        while not stop.is_set():
            try:
                result = run_once(config, client=client, dry_run=dry_run, console=console)
            except Exception:
                failure_streak += 1
                console.print_exception()
                delay = _backoff_delay(config, failure_streak)
            else:
                if result.transient_failure:
                    failure_streak += 1
                    delay = result.retry_after_seconds or _backoff_delay(config, failure_streak)
                else:
                    failure_streak = 0
                    delay = _poll_delay(config)

            _sleep_until_stop(stop, delay)

    console.log("RoomMonitor stopped")


def _poll_delay(config: AppConfig) -> float:
    jitter = random.uniform(-config.daemon.jitter_seconds, config.daemon.jitter_seconds)
    return max(60.0, config.daemon.poll_interval_seconds + jitter)


def _backoff_delay(config: AppConfig, failure_streak: int) -> float:
    base = max(60, config.daemon.poll_interval_seconds)
    return min(3600.0, base * (2 ** min(failure_streak, 5)))


def _sleep_until_stop(stop: threading.Event, delay: float) -> None:
    deadline = time_module.monotonic() + delay
    while not stop.is_set() and time_module.monotonic() < deadline:
        stop.wait(min(1.0, deadline - time_module.monotonic()))


def client_parse_sids(html: str, day: date):
    from .libcal import parse_sids

    return parse_sids(html, day)


def _dump_debug_availability(data_dir: Path, day: date, body: str) -> Path:
    debug_dir = data_dir / "debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    path = debug_dir / f"availability-{day.isoformat()}.html"
    path.write_text(body, encoding="utf-8")
    return path
