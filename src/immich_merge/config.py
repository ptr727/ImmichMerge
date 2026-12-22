"""Environment, secrets, and live tool settings."""

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

# The largest distance cap a search accepts, for the setting and for the API query alike.
MAX_DISTANCE_CAP = 1.0
DEFAULT_SCAN_INTERVAL_HOURS = 6
MAX_SCAN_INTERVAL_HOURS = 168
ENV_PREFIX = "IMMICHMERGE_"
OLD_ENV_PREFIX = "PEOPLEMERGE_"
RENAMED_SETTINGS = (
    "ALLOW_UNTESTED_VERSION",
    "CACHE_DIR",
    "CONFIG_DIR",
    "ML_URL",
    "PORT",
    "SCAN_INTERVAL",
    "STATIC_DIR",
)


def read_secret(env: Mapping[str, str], name: str) -> str | None:
    """Return a secret from NAME_FILE or NAME; the file wins, and a missing secret is None."""
    file_path = env.get(f"{name}_FILE", "").strip()
    if file_path:
        try:
            value = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if value:
            return value
    plain = env.get(name, "").strip()
    return plain or None


@dataclass(frozen=True)
class Environment:
    """Process configuration read from environment variables."""

    immich_url: str | None
    immich_external_url: str | None
    api_key: str | None
    admin_api_key: str | None
    database_url: str | None
    config_dir: Path
    cache_dir: Path
    port: int
    static_dir: Path
    allow_untested_version: bool = False
    scan_interval_hours: int = DEFAULT_SCAN_INTERVAL_HOURS
    ml_url: str | None = None

    def __repr__(self) -> str:
        """Hide secret values from any log line or traceback."""
        return (
            f"Environment(immich_url={self.immich_url!r}, config_dir={self.config_dir!r}, "
            f"api_key={'set' if self.api_key else 'unset'}, "
            f"admin_api_key={'set' if self.admin_api_key else 'unset'}, "
            f"database_url={'set' if self.database_url else 'unset'})"
        )


def clean_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().rstrip("/")
    return cleaned or None


def read_old_prefix(env: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """Return the environment with each old PEOPLEMERGE_ setting under its new name, and a warning for each one given.

    A setting given under both prefixes keeps the new one. A blank value counts as not given.
    """
    merged = dict(env)
    warnings: list[str] = []
    for setting in RENAMED_SETTINGS:
        old, new = OLD_ENV_PREFIX + setting, ENV_PREFIX + setting
        if not env.get(old, "").strip():
            continue
        if env.get(new, "").strip():
            warnings.append(f"{old} is ignored because {new} is set. Remove {old}.")
        else:
            merged[new] = env[old]
            warnings.append(f"{old} is deprecated and stops working in version 0.4. Rename it to {new}.")
    return merged, warnings


def load_environment(env: Mapping[str, str] | None = None) -> Environment:
    """Read the environment.

    A setting given only under the old PEOPLEMERGE_ prefix still applies.
    A missing value never raises. An invalid IMMICHMERGE_PORT or IMMICHMERGE_SCAN_INTERVAL raises ValueError.
    """
    source, _ = read_old_prefix(os.environ if env is None else env)
    raw_interval = source.get("IMMICHMERGE_SCAN_INTERVAL", "").strip() or str(DEFAULT_SCAN_INTERVAL_HOURS)
    try:
        scan_interval_hours = int(raw_interval)
    except ValueError:
        scan_interval_hours = -1
    if not 0 <= scan_interval_hours <= MAX_SCAN_INTERVAL_HOURS:
        raise ValueError(
            f"IMMICHMERGE_SCAN_INTERVAL must be a whole number of hours from 0 to {MAX_SCAN_INTERVAL_HOURS}, "
            f"got {raw_interval!r}"
        )
    raw_port = source.get("IMMICHMERGE_PORT", "").strip() or "8080"
    try:
        port = int(raw_port)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise ValueError(f"IMMICHMERGE_PORT must be a port number from 1 to 65535, got {raw_port!r}")
    return Environment(
        immich_url=clean_url(source.get("IMMICH_URL")),
        immich_external_url=clean_url(source.get("IMMICH_EXTERNAL_URL")),
        api_key=read_secret(source, "IMMICH_API_KEY"),
        admin_api_key=read_secret(source, "IMMICH_ADMIN_API_KEY"),
        database_url=read_secret(source, "DATABASE_URL"),
        config_dir=Path(source.get("IMMICHMERGE_CONFIG_DIR", "/config")),
        cache_dir=Path(source.get("IMMICHMERGE_CACHE_DIR", "/cache")),
        port=port,
        static_dir=Path(source.get("IMMICHMERGE_STATIC_DIR", "/app/static")),
        allow_untested_version=source.get("IMMICHMERGE_ALLOW_UNTESTED_VERSION", "").strip().lower() == "true",
        scan_interval_hours=scan_interval_hours,
        ml_url=clean_url(source.get("IMMICHMERGE_ML_URL")),
    )


class Settings(BaseModel):
    """Tool settings persisted in settings.json."""

    schema_version: int = 1
    default_distance_cap: float = Field(default=0.6, gt=0, le=MAX_DISTANCE_CAP)
    merge_chunk_size: int = Field(default=50, ge=1)
    dry_run: bool = True
    theme: Literal["dark", "light"] = "dark"
    allow_immich_config_writes: bool = False


def write_settings(path: Path, settings: Settings) -> None:
    """Write settings atomically so a reader never sees a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(settings.model_dump_json(indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        Path(temp_name).replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(temp_name).unlink()
        raise


class SettingsFileError(Exception):
    """A settings change refused because of the file on disk or a field that does not exist."""


class SettingsStore:
    """Settings that are re-read whenever the file's mtime changes."""

    def __init__(self, config_dir: Path) -> None:
        self.path = config_dir / "settings.json"
        self._lock = threading.Lock()
        self._mtime_ns: int | None = None
        self._settings = Settings()
        self.error: str | None = None

    def _load(self) -> Settings:
        if not self.path.exists():
            self._settings = Settings()
            write_settings(self.path, self._settings)
            self._mtime_ns = self.path.stat().st_mtime_ns
            return self._settings
        mtime_ns = self.path.stat().st_mtime_ns
        if mtime_ns != self._mtime_ns:
            # An unreadable file keeps the last good settings rather than crashing a poll, and says why.
            try:
                self._settings = Settings.model_validate(json.loads(self.path.read_text(encoding="utf-8")))
                self.error = None
            except (OSError, ValueError) as error:
                self.error = f"{self.path.name} could not be read, so the last good settings apply: {error}"[:500]
            self._mtime_ns = mtime_ns
        return self._settings

    def get(self) -> Settings:
        """Return current settings, creating the file with defaults when absent."""
        with self._lock:
            return self._load()

    def update(self, changes: dict[str, Any]) -> tuple[Settings, Settings]:
        """Apply a partial change and return (before, after).

        Raises SettingsFileError while the file on disk is unreadable, since writing then would replace the
        user's file with defaults. It raises the same for a field that does not exist, and
        pydantic.ValidationError for an invalid value.
        """
        with self._lock:
            before = self._load()
            if self.error is not None:
                raise SettingsFileError(self.error)
            unknown = sorted(set(changes) - set(Settings.model_fields))
            if unknown:
                raise SettingsFileError(f"Unknown settings: {', '.join(unknown)}")
            # The schema_version field describes the file layout, so a caller never sets it.
            after = Settings.model_validate({**before.model_dump(), **changes, "schema_version": before.schema_version})
            write_settings(self.path, after)
            self._settings = after
            self._mtime_ns = self.path.stat().st_mtime_ns
            return before, after
