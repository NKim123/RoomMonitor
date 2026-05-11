from __future__ import annotations

from datetime import date
from typing import Annotated

import tomli_w
import typer
from rich.console import Console
from rich.table import Table

from .config import (
    AppConfig,
    default_config_path,
    default_state_path,
    load_config,
    run_init_wizard,
)
from .daemon import run_forever
from .libcal import LibCalClient, LibCalError, parse_sids
from .selector import pick
from .state import StateStore

app = typer.Typer(no_args_is_help=True)
config_app = typer.Typer(no_args_is_help=True)
console = Console()

DryRunOverride = Annotated[
    bool | None,
    typer.Option(
        "--dry-run/--live",
        help="Override config dry_run for this invocation.",
    ),
]


@app.command()
def init(
    force: Annotated[bool, typer.Option("--force", help="Overwrite existing config.")] = False,
) -> None:
    try:
        path = run_init_wizard(force=force)
    except FileExistsError as exc:
        raise typer.BadParameter(str(exc)) from exc
    console.print(f"[green]Wrote[/green] {path}")


@app.command()
def watch(dry_run: DryRunOverride = None) -> None:
    config = _load_or_exit()
    _ensure_live_ready(config, dry_run)
    run_forever(config, dry_run=dry_run)


@app.command()
def status() -> None:
    store = StateStore(default_state_path())
    state = store.load()

    bookings = Table(title="Bookings")
    for column in ("Date", "Start", "End", "SIDs", "Confirmation", "Pending"):
        bookings.add_column(column)
    for booking in state.bookings:
        bookings.add_row(
            str(booking.get("date", "")),
            str(booking.get("start", "")),
            str(booking.get("end", "")),
            "|".join(booking.get("sids", [])),
            str(booking.get("confirmation_id") or ""),
            "yes" if booking.get("confirmation_pending") else "",
        )
    console.print(bookings)
    console.print(f"Last poll: {state.last_poll_at or 'never'}")

    if state.failures:
        failures = Table(title="Recent Failures")
        for column in ("Date", "Reason", "At"):
            failures.add_column(column)
        for failure in state.failures[-10:]:
            failures.add_row(
                str(failure.get("date", "")),
                str(failure.get("reason", "")),
                str(failure.get("at", "")),
            )
        console.print(failures)


@app.command()
def book(
    day: Annotated[str, typer.Argument(help="Date to book, YYYY-MM-DD.")],
    dry_run: DryRunOverride = None,
) -> None:
    config = _load_or_exit()
    _ensure_live_ready(config, dry_run)
    target_day = _parse_day(day)
    actual_dry_run = config.daemon.dry_run if dry_run is None else dry_run
    store = StateStore(default_state_path())

    with LibCalClient() as client:
        try:
            html = client.fetch_availability(target_day)
            slots = parse_sids(html, target_day)
        except LibCalError as exc:
            console.print(f"[red]Failed:[/red] {exc}")
            raise typer.Exit(1) from exc

        block = pick(slots, config.preferences)
        if block is None:
            console.print(f"No acceptable slots for {target_day}")
            raise typer.Exit(1)

        if actual_dry_run:
            console.print(f"DRY: would book {block.label} ({block.sid_pipe})")
            return

        with store.locked() as state:
            state.prune_before(date.today())
            if state.is_covered(target_day):
                console.print(f"{target_day} is already covered in local state")
                return
            try:
                result = client.book(block, config.user, config.libcal.uid_field_name)
            except LibCalError as exc:
                state.add_failure(target_day, str(exc))
                console.print(f"[red]Booking failed:[/red] {exc}")
                raise typer.Exit(1) from exc
            state.add_booking(target_day, block, result)
            state.mark_polled()

    if result.confirmation_pending:
        console.print(
            f"[yellow]Confirmation pending for {block.label}; check your email to finish the reservation.[/yellow]"
        )
    else:
        console.print(f"[green]Booked[/green] {block.label}")


@app.command()
def doctor() -> None:
    config = _load_or_exit()
    today = date.today()
    try:
        with LibCalClient() as client:
            html = client.fetch_availability(today)
            slots = parse_sids(html, today)
    except LibCalError as exc:
        console.print(f"[red]Doctor failed:[/red] {exc}")
        raise typer.Exit(1) from exc

    console.print(f"[green]Config OK.[/green] Parsed {len(slots)} slots for {today}.")
    if not config.libcal.uid_field_name:
        console.print(
            "Live booking disabled until [libcal].uid_field_name is set.",
            style="yellow",
            markup=False,
        )


@app.command()
def cancel(day: Annotated[str, typer.Argument(help="Date to remove from local state.")]) -> None:
    target_day = _parse_day(day)
    store = StateStore(default_state_path())
    with store.locked() as state:
        booking = state.get_booking(target_day)
        removed = state.remove_booking(target_day)
    if removed:
        console.print(f"Removed {target_day} from local state.")
        if booking and booking.get("cancel_url"):
            console.print(f"Remote cancellation URL: {booking['cancel_url']}")
        else:
            console.print("Use the cancellation link in the LibCal confirmation email to cancel remotely.")
    else:
        console.print(f"No local booking found for {target_day}.")


@config_app.command("show")
def config_show() -> None:
    config = _load_or_exit()
    console.print(tomli_w.dumps(config.model_dump(mode="json")))


@config_app.command("path")
def config_path() -> None:
    console.print(f"Config: {default_config_path()}")
    console.print(f"State:  {default_state_path()}")


app.add_typer(config_app, name="config")


def _load_or_exit() -> AppConfig:
    try:
        return load_config()
    except FileNotFoundError as exc:
        console.print(f"[red]Missing config:[/red] run `roommonitor init` first.")
        raise typer.Exit(1) from exc
    except Exception as exc:
        console.print(f"[red]Invalid config:[/red] {exc}")
        raise typer.Exit(1) from exc


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter("date must be YYYY-MM-DD") from exc


def _ensure_live_ready(config: AppConfig, dry_run: bool | None) -> None:
    actual_dry_run = config.daemon.dry_run if dry_run is None else dry_run
    if not actual_dry_run and not config.libcal.uid_field_name:
        console.print("[red]Live booking requires [libcal].uid_field_name in config.[/red]")
        raise typer.Exit(1)
