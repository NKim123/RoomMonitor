# RoomMonitor

Foreground CLI daemon that maintains rolling reservation coverage for UMD McKeldin Library 4-hour study carrels on [LibCal](https://umd.libcal.com/reserve/carrels-4hr).

The library exposes hourly slots up to a 4-hour daily cap per user, with bookings opening on a rolling window. RoomMonitor polls availability, picks the best contiguous block for each upcoming day based on your time-of-day and duration preferences, and books it before the popular slots disappear. It persists state across restarts so it never double-books a date.

It defaults to dry-run mode after `init`. Going live is an explicit opt-in.

## Install

Requires Python 3.11+.

```bash
python -m pip install -e .
```

or, with uv:

```bash
uv pip install -e .
```

## Quickstart

```bash
roommonitor init             # interactive wizard, writes config in dry-run mode
roommonitor config path      # show config + state paths
roommonitor doctor           # validates config and fetches today's availability
roommonitor watch --dry-run  # see what it would book, without booking
```

Default paths:

```
~/.config/roommonitor/config.toml
~/.local/share/roommonitor/state.json
```

Override with `ROOMMONITOR_CONFIG_DIR` / `ROOMMONITOR_DATA_DIR`.

## Commands

| Command | Description |
| --- | --- |
| `roommonitor init` | Interactive setup wizard. Validates UMD email and 9-digit UID. Writes config with `dry_run = true`. |
| `roommonitor watch` | Start the foreground daemon. `--dry-run` and `--live` override the config for this run. |
| `roommonitor status` | Rich table of upcoming bookings, last poll time, and recent failures. |
| `roommonitor book <YYYY-MM-DD>` | One-shot booking for a single date using the same selector + booking path. |
| `roommonitor doctor` | Validate config, fetch today's availability, count parsed slots. Non-zero exit on failure. |
| `roommonitor cancel <YYYY-MM-DD>` | Remove a date from local state and print the LibCal cancel URL if known. (Programmatic cancellation is deferred to v2.) |
| `roommonitor config show` / `config path` | Debug helpers. |

## Configuration

`~/.config/roommonitor/config.toml`:

```toml
[user]
name = "Noah Kim"
email = "noahkim@umd.edu"     # validated: @umd.edu, @terpmail.umd.edu, @rhsmith.umd.edu
uid = "123456789"             # validated: 9 digits

[preferences]
days_ahead = 7                # maintain coverage for the next N days
time_window_start = "13:00"   # earliest acceptable slot start
time_window_end   = "21:00"   # latest acceptable slot end
duration_min_hours = 2        # accept shorter blocks if 4hr unavailable
duration_max_hours = 4        # LibCal's per-day cap
selection_strategy = "earliest"  # earliest | latest | longest | midday

[daemon]
poll_interval_seconds = 300   # minimum 60
jitter_seconds = 60           # randomized ±jitter to avoid lockstep polling
dry_run = true                # explicit opt-in required for live booking

[libcal]
uid_field_name = "q16114"     # verified UMD LibCal UID custom-field name
```

## Selector

For each uncovered day, the selector:

1. Filters available slots to those that start ≥ `time_window_start` and end ≤ `time_window_end`.
2. Groups slots into maximal back-to-back runs within the same room.
3. Generates candidate blocks between `duration_min_hours` and `duration_max_hours`.
4. Ranks by `selection_strategy` and returns the top block.

The logic in `roommonitor/selector.py` is pure: no I/O, easy to unit-test with synthetic slot lists.

## Live Booking

Once you have verified everything in dry-run mode, switch the config (`dry_run = false`) or pass `--live`. Live mode requires `[libcal].uid_field_name` to be set.

The newer LibCal Spaces flow uses three POSTs:

1. `/spaces/availability/booking/add` — creates a pending hold.
2. `/ajax/space/times` — returns the booking form HTML (including a session token and the `q####` UID field name).
3. `/ajax/space/book` — submits the final form. The honeypot field present in the form is intentionally not posted.

The older `process_roombookings.php?m=booking_full` flow is also implemented as a fallback for legacy 9-digit SID fragments.

If LibCal's form drifts, capture a fresh manual booking via Chrome DevTools ("Copy as cURL"), then use the included `parse_curl_form()` helper to identify the current UID field name and any new fields. All LibCal-specific code is in `roommonitor/libcal.py`.

## Layout

```
RoomMonitor/
├── pyproject.toml
├── README.md
├── plan.md
├── roommonitor/
│   ├── __init__.py
│   ├── __main__.py    # python -m roommonitor entry point
│   ├── cli.py         # Typer subcommands
│   ├── config.py      # TOML + pydantic validation + first-run wizard
│   ├── state.py       # JSON state, atomic writes, fcntl lock
│   ├── libcal.py      # availability fetch + SID parsing + booking POSTs
│   ├── selector.py    # pure slot-selection logic
│   └── daemon.py      # watch loop with backoff + signal handling
└── tests/
    ├── test_config.py
    ├── test_daemon.py
    ├── test_libcal.py
    ├── test_selector.py
    └── test_state.py
```

## Tests

```bash
python -m unittest discover -s tests -v
```

## macOS Sleep

For long-running sessions on macOS, start under `caffeinate` so display sleep doesn't kill the daemon:

```bash
caffeinate -i roommonitor watch
```

## Safety

This is a single-user convenience tool. The minimum poll interval is enforced at 60 seconds with added jitter; the daemon caps itself to one booking POST per loop iteration; rate-limit (429) and `Retry-After` headers are honored. Use dry-run mode while tuning preferences, and make sure your usage complies with UMD Libraries and LibCal policies.
