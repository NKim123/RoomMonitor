from __future__ import annotations

import os
import re
import tomllib
from datetime import time
from pathlib import Path
from typing import Literal

import tomli_w
from platformdirs.unix import Unix
from pydantic import BaseModel, Field, field_validator, model_validator

APP_NAME = "roommonitor"


class UserConfig(BaseModel):
    name: str = Field(min_length=1)
    email: str
    uid: str

    @field_validator("email")
    @classmethod
    def validate_umd_email(cls, value: str) -> str:
        value = value.strip()
        allowed_domains = ("@umd.edu", "@terpmail.umd.edu", "@rhsmith.umd.edu")
        if not value.lower().endswith(allowed_domains):
            raise ValueError("email must be a UMD email address")
        return value

    @field_validator("uid")
    @classmethod
    def validate_uid(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"\d{9}", value):
            raise ValueError("uid must be exactly 9 digits")
        return value


class PreferencesConfig(BaseModel):
    days_ahead: int = Field(default=7, ge=0, le=30)
    time_window_start: time = time(13, 0)
    time_window_end: time = time(21, 0)
    duration_min_hours: int = Field(default=2, ge=1, le=4)
    duration_max_hours: int = Field(default=4, ge=1, le=4)
    selection_strategy: Literal["earliest", "latest", "longest", "midday"] = "earliest"

    @model_validator(mode="after")
    def validate_window_and_duration(self) -> "PreferencesConfig":
        if self.time_window_end <= self.time_window_start:
            raise ValueError("time_window_end must be after time_window_start")
        if self.duration_min_hours > self.duration_max_hours:
            raise ValueError("duration_min_hours must be <= duration_max_hours")
        return self


class DaemonConfig(BaseModel):
    poll_interval_seconds: int = Field(default=300, ge=60)
    jitter_seconds: int = Field(default=60, ge=0)
    dry_run: bool = True


class LibCalConfig(BaseModel):
    uid_field_name: str = "q16114"

    @field_validator("uid_field_name")
    @classmethod
    def validate_uid_field_name(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"q\d+", value):
            raise ValueError("uid_field_name must be blank or shaped like q1234")
        return value


class AppConfig(BaseModel):
    user: UserConfig
    preferences: PreferencesConfig = Field(default_factory=PreferencesConfig)
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)
    libcal: LibCalConfig = Field(default_factory=LibCalConfig)


def default_config_dir() -> Path:
    override = os.environ.get("ROOMMONITOR_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Unix(APP_NAME, appauthor=False).user_config_path


def default_data_dir() -> Path:
    override = os.environ.get("ROOMMONITOR_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return Unix(APP_NAME, appauthor=False).user_data_path


def default_config_path() -> Path:
    return default_config_dir() / "config.toml"


def default_state_path() -> Path:
    return default_data_dir() / "state.json"


def load_config(path: Path | None = None) -> AppConfig:
    config_path = path or default_config_path()
    with config_path.open("rb") as file:
        raw = tomllib.load(file)
    return AppConfig.model_validate(raw)


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    config_path = path or default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        tomli_w.dumps(config.model_dump(mode="json")),
        encoding="utf-8",
    )
    return config_path


def run_init_wizard(*, force: bool = False, path: Path | None = None) -> Path:
    from rich.console import Console
    from rich.prompt import Confirm, IntPrompt, Prompt

    console = Console()
    config_path = path or default_config_path()
    if config_path.exists() and not force:
        raise FileExistsError(f"{config_path} already exists; pass --force to overwrite")

    while True:
        name = Prompt.ask("Name").strip()
        email = Prompt.ask("UMD email").strip()
        uid = Prompt.ask("UID", password=True).strip()
        days_ahead = IntPrompt.ask("Days ahead", default=7)
        start = Prompt.ask("Earliest start", default="13:00").strip()
        end = Prompt.ask("Latest end", default="21:00").strip()
        min_hours = IntPrompt.ask("Minimum hours", default=2)
        max_hours = IntPrompt.ask("Maximum hours", default=4)
        strategy = Prompt.ask(
            "Selection strategy",
            choices=["earliest", "latest", "longest", "midday"],
            default="earliest",
        )
        poll_interval = IntPrompt.ask("Poll interval seconds", default=300)
        jitter = IntPrompt.ask("Jitter seconds", default=60)
        dry_run = Confirm.ask("Start in dry-run mode", default=True)

        try:
            config = AppConfig.model_validate(
                {
                    "user": {"name": name, "email": email, "uid": uid},
                    "preferences": {
                        "days_ahead": days_ahead,
                        "time_window_start": start,
                        "time_window_end": end,
                        "duration_min_hours": min_hours,
                        "duration_max_hours": max_hours,
                        "selection_strategy": strategy,
                    },
                    "daemon": {
                        "poll_interval_seconds": poll_interval,
                        "jitter_seconds": jitter,
                        "dry_run": dry_run,
                    },
                    "libcal": {"uid_field_name": "q16114"},
                }
            )
        except Exception as exc:
            console.print(f"[red]Invalid config:[/red] {exc}")
            console.print("Let's try those answers again.\n")
            continue

        default_data_dir().mkdir(parents=True, exist_ok=True)
        return save_config(config, config_path)
