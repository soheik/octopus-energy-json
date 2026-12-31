#!/usr/bin/env python3
"""Fetch Octopus Energy Japan 30-minute usage and generate JSON for Tab5."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Final

BASE_DIR: Final = Path(__file__).resolve().parent
VENDOR_DIR: Final = BASE_DIR / "vendor"
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

import aiohttp  # noqa: E402
from octopus_energy_japan.adder_baseline import (  # noqa: E402
    AdderBaselineError,
    baseline_schedule,
)
from octopus_energy_japan.api import (  # noqa: E402
    AuthenticatedGraphQLClient,
    AuthSession,
    Capability,
    CapabilityAvailability,
    CapabilitySnapshot,
    EnergyReading,
    EnergyUnit,
    GenericReadingsProvider,
    LegacyHalfHourlyProvider,
    OejpAccount,
    OejpAuthenticationError,
    OejpAuthorizationError,
    OejpError,
    OejpGraphQLClient,
    OejpGraphQLError,
    OejpNoReadingProviderError,
    OejpQueryValidationError,
    OejpRateLimitError,
    OejpSupplyPoint,
    OejpToken,
    ReadingDirection,
    ReadingProviderRouter,
    ResourceLifecycle,
    SupplyPointTariff,
    async_detect_capabilities,
    async_discover_generic_devices,
    async_discover_resources,
    async_discover_supply_starts,
    async_fetch_supply_point_tariffs,
    async_obtain_token,
    async_renew_token,
    attach_generic_devices,
    attach_supply_starts,
    parse_supply_point_tariffs,
)
from octopus_energy_japan.api.tou import JST, scheme_for, slot_at  # noqa: E402
from octopus_energy_japan.billing_period import BillingPeriodCalendar  # noqa: E402
from octopus_energy_japan.tariff_cost import project_hourly_cost  # noqa: E402
from octopus_energy_japan.tariff_history import (  # noqa: E402
    AdderSchedule,
    ArchivedAdder,
    TariffHistoryError,
    deserialize_adders,
    merge_observed,
    observed_adders,
    serialize_adders,
    with_baseline,
)

DEFAULT_CONFIG_PATH: Final = BASE_DIR / "config.json"
DEFAULT_CREDENTIALS_PATH: Final = Path("~/.config/octopus/credentials.json")
DEFAULT_DRY_RUN_OUTPUT_PATH: Final = BASE_DIR / "octopus.sample.json"
DEFAULT_FIXTURE_PATH: Final = BASE_DIR / "fixtures" / "dry_run_fixture.json"
DEFAULT_DB_REL_PATH: Final = "data/usage.sqlite3"
DEFAULT_TARIFF_HISTORY_REL_PATH: Final = "data/tariff_history.json"

DEFAULT_CONFIG_DATA: Final[dict[str, Any]] = {
    "cycle_start_day": 18,
    "happy_hour": {
        "enabled": True,
        "from": "2026-12-15",
        "to": "2027-02-15",
        "start": "11:00",
        "end": "13:00",
        "yen_per_kwh": 2.0,
    },
    "government_subsidy": {
        "enabled": True,
        "periods": [
            {
                "from": "2026-12-18",
                "to": "2027-01-17",
                "yen_per_kwh": 1.0,
            },
            {
                "from": "2027-01-18",
                "to": "2027-02-17",
                "yen_per_kwh": 4.5,
            },
            {
                "from": "2027-02-18",
                "to": "2027-03-17",
                "yen_per_kwh": 4.5,
            },
        ],
    },
    "output": "octopus.json",
}

SLOT_DURATION: Final = timedelta(minutes=30)
SLOTS_PER_DAY: Final = 48
RECENT_FETCH_HOURS: Final = 72
FETCH_CHUNK_DAYS: Final = 7

_HHMM_RE: Final = re.compile(r"^(?P<hour>\d{2}):(?P<minute>\d{2})$")
_VALID_OUTPUT_BANDS: Final = frozenset({"day", "night", "standard"})


class UsageError(RuntimeError):
    """Expected operational error reported as a single line to stderr."""


@dataclass(frozen=True, slots=True)
class HappyHourConfig:
    enabled: bool
    from_date: date
    to_date: date
    start_minutes: int
    end_minutes: int
    yen_per_kwh: Decimal


@dataclass(frozen=True, slots=True)
class GovernmentSubsidyPeriod:
    from_date: date
    to_date: date
    yen_per_kwh: Decimal


@dataclass(frozen=True, slots=True)
class GovernmentSubsidyConfig:
    enabled: bool = False
    periods: tuple[GovernmentSubsidyPeriod, ...] = ()


@dataclass(frozen=True, slots=True)
class AppConfig:
    cycle_start_day: int
    happy_hour: HappyHourConfig
    output_path: Path
    db_path: Path
    tariff_history_path: Path
    government_subsidy: GovernmentSubsidyConfig = GovernmentSubsidyConfig()


@dataclass(frozen=True, slots=True)
class Credentials:
    email: str
    password: str


@dataclass(frozen=True, slots=True)
class StoredReading:
    start_at: datetime  # UTC
    end_at: datetime  # UTC
    kwh: Decimal
    official_cost: Decimal | None = None
    version: str | None = None
    source: str | None = None


@dataclass(frozen=True, slots=True)
class PricedSlot:
    start_at: datetime  # UTC
    end_at: datetime  # UTC
    kwh: Decimal
    gross_yen: Decimal | None
    discount_yen: Decimal
    net_yen: Decimal | None
    band: str
    gov_subsidy_discount_yen: Decimal = Decimal(0)


# ---------------------------------------------------------------------------
# Configuration & Credentials
# ---------------------------------------------------------------------------


def _parse_hhmm(value: Any, field_name: str, *, allow_24: bool = False) -> int:
    if not isinstance(value, str):
        raise UsageError(f"Invalid config: {field_name} must be a HH:MM string")
    matched = _HHMM_RE.fullmatch(value.strip())
    if matched is None:
        raise UsageError(f"Invalid config: {field_name} must be formatted as HH:MM")
    hour = int(matched.group("hour"))
    minute = int(matched.group("minute"))
    if allow_24 and hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise UsageError(f"Invalid config: {field_name} has out-of-range time")
    return hour * 60 + minute


def _parse_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str):
        raise UsageError(f"Invalid config: {field_name} must be a YYYY-MM-DD string")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as err:
        raise UsageError(f"Invalid config: {field_name} must be a valid YYYY-MM-DD date") from err


def _parse_decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise UsageError(f"Invalid config: {field_name} must be a number")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as err:
        raise UsageError(f"Invalid config: {field_name} must be a finite number") from err
    if not parsed.is_finite():
        raise UsageError(f"Invalid config: {field_name} must be a finite number")
    return parsed


def _resolve_config_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def load_or_create_config(config_path: Path) -> tuple[AppConfig, bool]:
    """Load config.json, creating it with defaults when absent.

    Returns ``(config, created)``.
    """
    created = False
    if not config_path.exists():
        atomic_write_json(config_path, DEFAULT_CONFIG_DATA, mode=0o644)
        created = True

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError as err:
        raise UsageError(f"Failed to read config file: {config_path}") from err
    except json.JSONDecodeError as err:
        raise UsageError(f"Invalid JSON in config file: {config_path}") from err

    if not isinstance(raw, Mapping):
        raise UsageError("Invalid config: root must be a JSON object")

    cycle_start_day = raw.get("cycle_start_day")
    if (
        not isinstance(cycle_start_day, int)
        or isinstance(cycle_start_day, bool)
        or not 1 <= cycle_start_day <= 31
    ):
        raise UsageError("Invalid config: cycle_start_day must be an integer between 1 and 31")

    hh_raw = raw.get("happy_hour")
    if not isinstance(hh_raw, Mapping):
        raise UsageError("Invalid config: happy_hour must be an object")

    enabled = hh_raw.get("enabled")
    if not isinstance(enabled, bool):
        raise UsageError("Invalid config: happy_hour.enabled must be a boolean")

    from_date = _parse_iso_date(hh_raw.get("from"), "happy_hour.from")
    to_date = _parse_iso_date(hh_raw.get("to"), "happy_hour.to")
    if from_date > to_date:
        raise UsageError("Invalid config: happy_hour.from must be on or before happy_hour.to")

    start_minutes = _parse_hhmm(hh_raw.get("start"), "happy_hour.start", allow_24=False)
    end_minutes = _parse_hhmm(hh_raw.get("end"), "happy_hour.end", allow_24=True)
    if start_minutes >= end_minutes:
        raise UsageError("Invalid config: happy_hour.start must be earlier than happy_hour.end")

    yen_per_kwh = _parse_decimal(hh_raw.get("yen_per_kwh"), "happy_hour.yen_per_kwh")
    if yen_per_kwh < 0:
        raise UsageError("Invalid config: happy_hour.yen_per_kwh must be >= 0")

    gs_config = _parse_government_subsidy_config(raw.get("government_subsidy"))

    output_raw = raw.get("output")
    if not isinstance(output_raw, str) or not output_raw.strip():
        raise UsageError("Invalid config: output must be a non-empty path string")

    config_dir = config_path.resolve().parent
    db_raw = raw.get("db_path", DEFAULT_DB_REL_PATH)
    if not isinstance(db_raw, str) or not db_raw.strip():
        raise UsageError("Invalid config: db_path must be a non-empty path string")
    tariff_hist_raw = raw.get("tariff_history_path", DEFAULT_TARIFF_HISTORY_REL_PATH)
    if not isinstance(tariff_hist_raw, str) or not tariff_hist_raw.strip():
        raise UsageError("Invalid config: tariff_history_path must be a non-empty path string")

    return (
        AppConfig(
            cycle_start_day=cycle_start_day,
            happy_hour=HappyHourConfig(
                enabled=enabled,
                from_date=from_date,
                to_date=to_date,
                start_minutes=start_minutes,
                end_minutes=end_minutes,
                yen_per_kwh=yen_per_kwh,
            ),
            output_path=_resolve_config_path(output_raw, config_dir),
            db_path=_resolve_config_path(db_raw, config_dir),
            tariff_history_path=_resolve_config_path(tariff_hist_raw, config_dir),
            government_subsidy=gs_config,
        ),
        created,
    )


def _parse_government_subsidy_config(raw: Any) -> GovernmentSubsidyConfig:
    """Parse optional government_subsidy section; absent means disabled (backwards compatible)."""
    if raw is None:
        return GovernmentSubsidyConfig(enabled=False, periods=())
    if not isinstance(raw, Mapping):
        raise UsageError("Invalid config: government_subsidy must be an object")

    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise UsageError("Invalid config: government_subsidy.enabled must be a boolean")

    periods_raw = raw.get("periods", [])
    if not isinstance(periods_raw, list):
        raise UsageError("Invalid config: government_subsidy.periods must be a list")

    periods: list[GovernmentSubsidyPeriod] = []
    for idx, item in enumerate(periods_raw):
        prefix = f"government_subsidy.periods[{idx}]"
        if not isinstance(item, Mapping):
            raise UsageError(f"Invalid config: {prefix} must be an object")
        from_date = _parse_iso_date(item.get("from"), f"{prefix}.from")
        to_date = _parse_iso_date(item.get("to"), f"{prefix}.to")
        if from_date > to_date:
            raise UsageError(f"Invalid config: {prefix}.from must be on or before {prefix}.to")
        yen_per_kwh = _parse_decimal(item.get("yen_per_kwh"), f"{prefix}.yen_per_kwh")
        if yen_per_kwh < 0:
            raise UsageError(f"Invalid config: {prefix}.yen_per_kwh must be >= 0")
        periods.append(
            GovernmentSubsidyPeriod(
                from_date=from_date,
                to_date=to_date,
                yen_per_kwh=yen_per_kwh,
            )
        )

    return GovernmentSubsidyConfig(enabled=enabled, periods=tuple(periods))


def check_credentials_permissions(cred_path: Path) -> str | None:
    """Return a warning message if credentials file permissions are looser than 0600."""
    try:
        mode = stat.S_IMODE(cred_path.stat().st_mode)
    except OSError:
        return None
    if mode & 0o077:
        return (
            f"WARNING: credentials file {cred_path} has loose permissions "
            f"(0{mode:03o}); run: chmod 600 {cred_path}"
        )
    return None


def load_credentials(cred_path: Path) -> tuple[Credentials, str | None]:
    """Load credentials JSON without ever leaking secret values in errors."""
    resolved = cred_path.expanduser()
    if not resolved.exists():
        raise UsageError(
            f"Credentials file not found: {resolved} "
            "(create JSON with email and password, chmod 600)"
        )
    if resolved.is_dir():
        raise UsageError(f"Credentials path is a directory: {resolved}")

    warning = check_credentials_permissions(resolved)

    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except OSError as err:
        raise UsageError(f"Failed to read credentials file: {resolved}") from err
    except json.JSONDecodeError as err:
        raise UsageError(f"Credentials file is not valid JSON: {resolved}") from err

    if not isinstance(raw, Mapping):
        raise UsageError(f"Credentials file must contain a JSON object: {resolved}")

    email = raw.get("email")
    password = raw.get("password")
    if not isinstance(email, str) or not email.strip():
        raise UsageError(f"Credentials file is missing a non-empty 'email' field: {resolved}")
    if not isinstance(password, str) or not password.strip():
        raise UsageError(f"Credentials file is missing a non-empty 'password' field: {resolved}")

    return Credentials(email=email.strip(), password=password), warning


# ---------------------------------------------------------------------------
# Authentication & Discovery
# ---------------------------------------------------------------------------


class PasswordAuthSession(AuthSession):
    """Minimal HA-free AuthSession using OEJP email/password login."""

    def __init__(
        self,
        client: OejpGraphQLClient,
        *,
        email: str,
        password: str,
        scheme: str = "Bearer",
    ) -> None:
        self._client = client
        self._email = email
        self._password = password
        self._scheme = scheme
        self._token: OejpToken | None = None
        self._lock = asyncio.Lock()

    async def async_get_authorization_header(self) -> str:
        if self._token is None:
            async with self._lock:
                if self._token is None:
                    self._token = await async_obtain_token(
                        self._client,
                        self._email,
                        self._password,
                    )
        token_value = self._token.access_token
        return f"{self._scheme} {token_value}" if self._scheme else token_value

    async def async_refresh(self) -> None:
        async with self._lock:
            now = datetime.now(UTC)
            if (
                self._token is not None
                and self._token.refresh_token
                and (
                    self._token.refresh_expires_at is None
                    or self._token.refresh_expires_at > now + timedelta(seconds=60)
                )
            ):
                try:
                    self._token = await async_renew_token(
                        self._client,
                        self._token.refresh_token,
                    )
                    return
                except OejpAuthenticationError:
                    pass
            self._token = await async_obtain_token(
                self._client,
                self._email,
                self._password,
            )

    async def async_revoke(self) -> None:
        self._token = None


def select_primary_supply_point(
    accounts: Sequence[OejpAccount],
) -> tuple[OejpAccount, OejpSupplyPoint]:
    """Select the first active electricity import supply point."""
    candidates: list[tuple[tuple[int, int, int], OejpAccount, OejpSupplyPoint]] = []
    for account in accounts:
        acct_rank = {
            ResourceLifecycle.ACTIVE: 0,
            ResourceLifecycle.UNKNOWN: 1,
            ResourceLifecycle.HISTORICAL: 2,
        }[account.lifecycle]
        for prop in account.properties:
            for point in prop.supply_points:
                point_rank = {
                    ResourceLifecycle.ACTIVE: 0,
                    ResourceLifecycle.UNKNOWN: 1,
                    ResourceLifecycle.HISTORICAL: 2,
                }[point.lifecycle]
                dir_rank = 1 if point.direction is ReadingDirection.EXPORT else 0
                candidates.append(((acct_rank, point_rank, dir_rank), account, point))

    if not candidates:
        raise UsageError("No electricity supply point found on this Octopus account")

    candidates.sort(key=lambda item: item[0])
    _, account, point = candidates[0]
    return account, point


def series_hash_for(account_number: str, supply_point_id: str) -> str:
    """Return a non-reversible local key so PII is never written to storage."""
    digest = hashlib.sha256(f"{account_number}:{supply_point_id}".encode("utf-8")).hexdigest()
    return digest[:16]


async def async_discover_primary(
    client: AuthenticatedGraphQLClient,
) -> tuple[OejpAccount, OejpSupplyPoint, CapabilitySnapshot]:
    """Run upstream discovery flow and select the primary active supply point."""
    accounts = await async_discover_resources(client)
    supply_starts: dict[str, datetime] = {}
    for account in accounts:
        try:
            supply_starts |= await async_discover_supply_starts(client, account.number)
        except OejpAuthenticationError:
            raise
        except OejpError:
            continue
    if supply_starts:
        accounts = attach_supply_starts(accounts, supply_starts)

    try:
        capabilities = await async_detect_capabilities(client)
    except OejpAuthenticationError:
        raise
    except OejpError:
        capabilities = CapabilitySnapshot()

    if capabilities.availability(Capability.DEVICES) is CapabilityAvailability.SUPPORTED:
        external_identifiers = sorted(
            {
                point.spin or point.id
                for account in accounts
                for prop in account.properties
                for point in prop.supply_points
            }
        )
        try:
            discovered_devices = [
                await async_discover_generic_devices(client, ext_id)
                for ext_id in external_identifiers
            ]
        except OejpAuthenticationError:
            raise
        except OejpAuthorizationError:
            capabilities = capabilities.replace(
                (Capability.DEVICES, Capability.REGISTERS),
                CapabilityAvailability.FORBIDDEN,
                "generic_device_discovery_forbidden",
            )
        except OejpQueryValidationError:
            capabilities = capabilities.replace(
                (Capability.DEVICES, Capability.REGISTERS),
                CapabilityAvailability.UNSUPPORTED,
                "generic_device_schema_mismatch",
            )
        except OejpRateLimitError:
            raise
        except OejpGraphQLError:
            capabilities = capabilities.replace(
                (Capability.DEVICES, Capability.REGISTERS),
                CapabilityAvailability.UNSUPPORTED,
                "generic_device_discovery_unavailable",
            )
        else:
            accounts = attach_generic_devices(
                accounts,
                dict(zip(external_identifiers, discovered_devices, strict=True)),
            )

    account, supply_point = select_primary_supply_point(accounts)
    return account, supply_point, capabilities


# ---------------------------------------------------------------------------
# Time, Cycle, Band, Happy Hour, and Missing Range Logic
# ---------------------------------------------------------------------------


def floor_to_30min(dt: datetime) -> datetime:
    utc = dt.astimezone(UTC)
    minute = 0 if utc.minute < 30 else 30
    return utc.replace(minute=minute, second=0, microsecond=0)


def cycle_start_for(now: datetime, cycle_start_day: int) -> datetime:
    """Return the JST midnight datetime where the current billing cycle began."""
    cal = BillingPeriodCalendar.from_reading_day(cycle_start_day, local_timezone=JST)
    return cal.period_start(now).astimezone(JST)


def classify_ev_band(moment: datetime) -> str:
    """Classify a moment into EV Octopus JST bands: day (11-13), night (1-5), standard."""
    local = moment.astimezone(JST)
    hour = local.hour
    if 11 <= hour < 13:
        return "day"
    if 1 <= hour < 5:
        return "night"
    return "standard"


def band_for_moment(moment: datetime, tariff: SupplyPointTariff | None = None) -> str:
    """Return output band name ('day'|'night'|'standard') for a moment."""
    if tariff is not None and tariff.is_time_of_use and tariff.grid_operator_code is not None:
        scheme = scheme_for(tariff.tou_scheme)
        if scheme is not None:
            resolved = slot_at(scheme, tariff.grid_operator_code, moment)
            if resolved is not None:
                lower = resolved.lower()
                if lower in _VALID_OUTPUT_BANDS:
                    return lower
    return classify_ev_band(moment)


def happy_hour_overlap_fraction(start_at: datetime, config: HappyHourConfig) -> Decimal:
    """Return fraction [0, 1] of the 30-min slot starting at start_at covered by Happy Hour."""
    if not config.enabled or config.yen_per_kwh <= 0:
        return Decimal(0)
    local = start_at.astimezone(JST)
    slot_date = local.date()
    if not (config.from_date <= slot_date <= config.to_date):
        return Decimal(0)
    slot_start = local.hour * 60 + local.minute
    slot_end = slot_start + 30
    overlap = min(slot_end, config.end_minutes) - max(slot_start, config.start_minutes)
    if overlap <= 0:
        return Decimal(0)
    if overlap >= 30:
        return Decimal(1)
    return Decimal(overlap) / Decimal(30)


def is_happy_hour_active_at(moment: datetime, config: HappyHourConfig) -> bool:
    """Return True if Happy Hour is active at the instant ``moment``."""
    if not config.enabled or config.yen_per_kwh <= 0:
        return False
    local = moment.astimezone(JST)
    if not (config.from_date <= local.date() <= config.to_date):
        return False
    minute_of_day = local.hour * 60 + local.minute
    return config.start_minutes <= minute_of_day < config.end_minutes


def compute_happy_hour_discount(
    start_at: datetime,
    kwh: Decimal,
    config: HappyHourConfig,
) -> Decimal:
    """Return the yen discount (positive Decimal) for one 30-minute slot."""
    if kwh <= 0:
        return Decimal(0)
    fraction = happy_hour_overlap_fraction(start_at, config)
    if fraction <= 0:
        return Decimal(0)
    return kwh * config.yen_per_kwh * fraction


def government_subsidy_rate_at(
    moment: datetime,
    config: GovernmentSubsidyConfig | None,
) -> Decimal:
    """Return the active government subsidy rate (yen/kWh) for the JST date of ``moment``."""
    if config is None or not config.enabled or not config.periods:
        return Decimal(0)
    local_date = moment.astimezone(JST).date()
    for period in config.periods:
        if period.from_date <= local_date <= period.to_date:
            return period.yen_per_kwh if period.yen_per_kwh > 0 else Decimal(0)
    return Decimal(0)


def compute_government_subsidy_discount(
    start_at: datetime,
    kwh: Decimal,
    config: GovernmentSubsidyConfig | None,
) -> Decimal:
    """Return the government subsidy yen discount (positive Decimal) for one 30-minute slot."""
    if kwh <= 0:
        return Decimal(0)
    rate = government_subsidy_rate_at(start_at, config)
    if rate <= 0:
        return Decimal(0)
    return kwh * rate


def compute_fetch_windows(
    now_utc: datetime,
    cycle_start_utc: datetime,
    existing_starts_utc: set[datetime],
    *,
    recent_hours: int = RECENT_FETCH_HOURS,
    chunk_days: int = FETCH_CHUNK_DAYS,
) -> list[tuple[datetime, datetime]]:
    """Compute fetch windows: missing cycle ranges plus the trailing 72 hours.

    Always includes ``[recent_start, fetch_end]`` so newly published and corrected
    readings over the last 72 hours are always refreshed. For ``[cycle_start_utc, recent_start)``,
    only missing slots are requested, merged into bounded chunks.
    """
    fetch_end = floor_to_30min(now_utc) + SLOT_DURATION
    recent_start = floor_to_30min(now_utc - timedelta(hours=recent_hours))
    effective_cycle_start = floor_to_30min(cycle_start_utc)

    windows: list[tuple[datetime, datetime]] = []

    if effective_cycle_start < recent_start:
        missing_starts: list[datetime] = []
        cursor = effective_cycle_start
        while cursor < recent_start:
            if cursor not in existing_starts_utc:
                missing_starts.append(cursor)
            cursor += SLOT_DURATION

        if missing_starts:
            # Merge missing slots into contiguous fetch chunks up to chunk_days wide.
            max_span = timedelta(days=chunk_days)
            merge_gap = timedelta(hours=6)
            span_start = missing_starts[0]
            span_end = span_start + SLOT_DURATION
            for slot_start in missing_starts[1:]:
                slot_end = slot_start + SLOT_DURATION
                if (slot_start - span_end) <= merge_gap and (slot_end - span_start) <= max_span:
                    span_end = slot_end
                else:
                    windows.append((span_start, span_end))
                    span_start = slot_start
                    span_end = slot_end
            windows.append((span_start, span_end))

    # Always refresh the recent 72h window (split if somehow longer than chunk_days).
    cursor = recent_start
    max_span = timedelta(days=chunk_days)
    while cursor < fetch_end:
        chunk_end = min(cursor + max_span, fetch_end)
        windows.append((cursor, chunk_end))
        cursor = chunk_end

    return windows


# ---------------------------------------------------------------------------
# Reading Normalization & Local SQLite Storage
# ---------------------------------------------------------------------------


def _reading_to_kwh(reading: EnergyReading) -> Decimal:
    if reading.unit is EnergyUnit.WH:
        return reading.value / Decimal(1000)
    if reading.unit is EnergyUnit.MWH:
        return reading.value * Decimal(1000)
    return reading.value


def _reading_priority(reading: EnergyReading) -> tuple[int, int, datetime]:
    target_depth = (
        2 if reading.register_id is not None else (1 if reading.device_id is not None else 0)
    )
    unit_rank = {
        EnergyUnit.WH: 2,
        EnergyUnit.KWH: 1,
        EnergyUnit.MWH: 0,
    }[reading.unit]
    fetched = reading.fetched_at or datetime.min.replace(tzinfo=UTC)
    return (target_depth, unit_rank, fetched)


def normalize_half_hourly_readings(readings: Iterable[EnergyReading]) -> list[StoredReading]:
    """Filter to 30-minute import readings, convert units to kWh, and deduplicate."""
    best_by_start: dict[datetime, tuple[tuple[int, int, datetime], StoredReading]] = {}
    for reading in readings:
        if reading.direction is ReadingDirection.EXPORT:
            continue
        start_utc = reading.start_at.astimezone(UTC)
        end_utc = reading.end_at.astimezone(UTC)
        if end_utc - start_utc != SLOT_DURATION:
            continue
        stored = StoredReading(
            start_at=start_utc,
            end_at=end_utc,
            kwh=_reading_to_kwh(reading),
            official_cost=reading.official_cost,
            version=reading.version,
            source=reading.source.value,
        )
        priority = _reading_priority(reading)
        existing = best_by_start.get(start_utc)
        if existing is None or priority >= existing[0]:
            best_by_start[start_utc] = (priority, stored)
    return [best_by_start[key][1] for key in sorted(best_by_start)]


class UsageStore:
    """SQLite persistence for 30-minute readings (corrected values overwrite)."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS readings_30m (
                series_hash TEXT NOT NULL,
                start_at_utc TEXT NOT NULL,
                end_at_utc TEXT NOT NULL,
                kwh TEXT NOT NULL,
                official_cost TEXT,
                version TEXT,
                source TEXT,
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY (series_hash, start_at_utc)
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> UsageStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def upsert_readings(
        self,
        series_hash: str,
        readings: Sequence[StoredReading],
        *,
        updated_at: datetime,
    ) -> int:
        if not readings:
            return 0
        updated_iso = _utc_iso(updated_at)
        rows = [
            (
                series_hash,
                _utc_iso(item.start_at),
                _utc_iso(item.end_at),
                str(item.kwh),
                None if item.official_cost is None else str(item.official_cost),
                item.version,
                item.source,
                updated_iso,
            )
            for item in readings
        ]
        self._conn.executemany(
            """
            INSERT INTO readings_30m (
                series_hash, start_at_utc, end_at_utc, kwh,
                official_cost, version, source, updated_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(series_hash, start_at_utc) DO UPDATE SET
                end_at_utc = excluded.end_at_utc,
                kwh = excluded.kwh,
                official_cost = excluded.official_cost,
                version = excluded.version,
                source = excluded.source,
                updated_at_utc = excluded.updated_at_utc
            """,
            rows,
        )
        self._conn.commit()
        return len(rows)

    def get_existing_starts(
        self,
        series_hash: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> set[datetime]:
        cur = self._conn.execute(
            """
            SELECT start_at_utc FROM readings_30m
            WHERE series_hash = ? AND start_at_utc >= ? AND start_at_utc < ?
            """,
            (series_hash, _utc_iso(start_utc), _utc_iso(end_utc)),
        )
        return {_parse_utc_iso(row[0]) for row in cur.fetchall()}

    def load_readings(
        self,
        series_hash: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[StoredReading]:
        cur = self._conn.execute(
            """
            SELECT start_at_utc, end_at_utc, kwh, official_cost, version, source
            FROM readings_30m
            WHERE series_hash = ? AND start_at_utc >= ? AND start_at_utc < ?
            ORDER BY start_at_utc ASC
            """,
            (series_hash, _utc_iso(start_utc), _utc_iso(end_utc)),
        )
        results: list[StoredReading] = []
        for start_s, end_s, kwh_s, cost_s, version, source in cur.fetchall():
            results.append(
                StoredReading(
                    start_at=_parse_utc_iso(start_s),
                    end_at=_parse_utc_iso(end_s),
                    kwh=Decimal(kwh_s),
                    official_cost=None if cost_s is None else Decimal(cost_s),
                    version=version,
                    source=source,
                )
            )
        return results

    def latest_reading_end(self, series_hash: str) -> datetime | None:
        cur = self._conn.execute(
            """
            SELECT MAX(end_at_utc) FROM readings_30m WHERE series_hash = ?
            """,
            (series_hash,),
        )
        row = cur.fetchone()
        if row is None or row[0] is None:
            return None
        return _parse_utc_iso(row[0])


# ---------------------------------------------------------------------------
# Tariff Adder Archive & Pricing Engine
# ---------------------------------------------------------------------------


def load_archived_adders(path: Path, series_hash: str) -> tuple[ArchivedAdder, ...]:
    if not path.exists():
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    if not isinstance(payload, Mapping):
        return ()
    series_payload = payload.get(series_hash)
    if not isinstance(series_payload, Mapping):
        return ()
    try:
        return deserialize_adders(series_payload)
    except TariffHistoryError:
        return ()


def save_archived_adders(
    path: Path,
    series_hash: str,
    records: Sequence[ArchivedAdder],
) -> None:
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}
    existing[series_hash] = serialize_adders(records)
    atomic_write_json(path, existing, mode=0o600)


def build_adder_schedule(
    tariff: SupplyPointTariff | None,
    *,
    archived: tuple[ArchivedAdder, ...],
    observed_at: datetime,
) -> tuple[AdderSchedule, tuple[ArchivedAdder, ...] | None]:
    """Combine observed tariff adders, local archive, and shipped baseline."""
    updated_archive: tuple[ArchivedAdder, ...] | None = None
    effective_observed = archived
    if tariff is not None:
        merged = merge_observed(archived, observed_adders(tariff), observed_at=observed_at)
        if merged is not None:
            updated_archive = merged
            effective_observed = merged

    try:
        grid_code = tariff.grid_operator_code if tariff is not None else None
        fuel_confirmed_absent = tariff is not None and tariff.fuel_cost_adjustment is None
        baseline = baseline_schedule(
            grid_code,
            include_fuel_cost_adjustment=not fuel_confirmed_absent,
        )
        combined = with_baseline(effective_observed, baseline.records)
        return AdderSchedule(combined), updated_archive
    except AdderBaselineError:
        return AdderSchedule(effective_observed), updated_archive


def price_readings(
    readings: Sequence[StoredReading],
    *,
    tariff: SupplyPointTariff | None,
    adders: AdderSchedule,
    cycle_start_day: int,
    happy_hour: HappyHourConfig,
    government_subsidy: GovernmentSubsidyConfig | None = None,
) -> tuple[dict[datetime, PricedSlot], str]:
    """Price 30-minute readings using upstream tariff_cost or EV-band fallback.

    Returns ``(priced_by_start_utc, pricing_mode)`` where ``pricing_mode`` is one of
    ``'upstream_tariff_cost'``, ``'ev_band_fallback'``, ``'official_cost_fallback'``,
    or ``'unpriced'``.
    """
    if not readings:
        return {}, "upstream_tariff_cost" if (tariff and tariff.is_priceable) else "unpriced"

    ordered = sorted(readings, key=lambda item: item.start_at)
    gross_by_start: dict[datetime, Decimal | None] = {}
    pricing_mode = "unpriced"

    # Primary path: upstream tariff_cost.project_hourly_cost.
    # Because project_hourly_cost divides standing_charge_per_day by 24 (one hour),
    # halving standing_charge_per_day gives exact per-30-min proration (1/48 of daily
    # standing charge per 30-min slot) without modifying upstream tariff_cost.py.
    if tariff is not None and tariff.is_priceable:
        tariff_30m = dataclasses.replace(
            tariff,
            standing_charge_per_day=(
                tariff.standing_charge_per_day / Decimal(2)
                if tariff.standing_charge_per_day is not None
                else None
            ),
        )
        periods = BillingPeriodCalendar.from_reading_day(cycle_start_day, local_timezone=JST)
        hourly_costs = project_hourly_cost(
            [(item.start_at, item.kwh) for item in ordered],
            tariff_30m,
            periods=periods,
            adders=adders,
            direction=ReadingDirection.IMPORT,
        )
        if hourly_costs:
            gross_by_start = {cost.start: cost.amount for cost in hourly_costs}
            pricing_mode = "upstream_tariff_cost"

    # Fallback path: EV time-of-use bands (day 11-13, night 1-5, standard otherwise)
    # when upstream tariff_cost cannot price the tariff (e.g., an uncatalogued TOU scheme
    # identifier that still supplies DAY/NIGHT/STANDARD band prices).
    if not gross_by_start and tariff is not None and tariff.bands:
        standing_per_30m = (
            tariff.standing_charge_per_day / Decimal(SLOTS_PER_DAY)
            if tariff.standing_charge_per_day is not None
            else Decimal(0)
        )
        fallback_ok = True
        temp_gross: dict[datetime, Decimal | None] = {}
        for item in ordered:
            ev_slot = classify_ev_band(item.start_at).upper()
            unit_price = tariff.price_for_slot(ev_slot, item.start_at)
            if unit_price is None:
                fallback_ok = False
                break
            adder_rate = adders.rate_at(item.start_at)
            temp_gross[item.start_at] = (
                item.kwh * (unit_price + adder_rate.total) + standing_per_30m
            )
        if fallback_ok:
            gross_by_start = temp_gross
            pricing_mode = "ev_band_fallback"

    # Last-resort fallback: provider official_cost if carried on readings.
    if not gross_by_start:
        if any(item.official_cost is not None for item in ordered):
            gross_by_start = {item.start_at: item.official_cost for item in ordered}
            pricing_mode = "official_cost_fallback"
        else:
            gross_by_start = {item.start_at: None for item in ordered}
            pricing_mode = "unpriced"

    priced: dict[datetime, PricedSlot] = {}
    for item in ordered:
        gross = gross_by_start.get(item.start_at)
        discount = compute_happy_hour_discount(item.start_at, item.kwh, happy_hour)
        gov_discount = compute_government_subsidy_discount(
            item.start_at, item.kwh, government_subsidy
        )
        net = None if gross is None else (gross - discount - gov_discount)
        priced[item.start_at] = PricedSlot(
            start_at=item.start_at,
            end_at=item.end_at,
            kwh=item.kwh,
            gross_yen=gross,
            discount_yen=discount,
            net_yen=net,
            band=band_for_moment(item.start_at, tariff),
            gov_subsidy_discount_yen=gov_discount,
        )
    return priced, pricing_mode


def current_band_info(
    now: datetime,
    *,
    tariff: SupplyPointTariff | None,
    adders: AdderSchedule,
    happy_hour: HappyHourConfig,
    cycle_kwh_so_far: Decimal,
    government_subsidy: GovernmentSubsidyConfig | None = None,
) -> dict[str, Any]:
    """Build current_band {name, yen_per_kwh} for the output JSON."""
    now_utc = now.astimezone(UTC)
    band_name = band_for_moment(now_utc, tariff)
    unit_energy: Decimal | None = None

    if tariff is not None:
        if tariff.is_time_of_use:
            scheme = scheme_for(tariff.tou_scheme)
            if scheme is not None and tariff.grid_operator_code is not None:
                resolved_slot = slot_at(scheme, tariff.grid_operator_code, now_utc)
                if resolved_slot is not None:
                    unit_energy = tariff.price_for_slot(resolved_slot, now_utc)
            if unit_energy is None:
                unit_energy = tariff.price_for_slot(classify_ev_band(now_utc).upper(), now_utc)
        elif tariff.steps:
            unit_energy = tariff.marginal_price(cycle_kwh_so_far, now_utc)

    if unit_energy is None:
        return {"name": band_name, "yen_per_kwh": None}

    adder_rate = adders.rate_at(now_utc).total
    hh_discount = (
        happy_hour.yen_per_kwh if is_happy_hour_active_at(now_utc, happy_hour) else Decimal(0)
    )
    gov_discount = government_subsidy_rate_at(now_utc, government_subsidy)
    effective_rate = unit_energy + adder_rate - hh_discount - gov_discount
    return {
        "name": band_name,
        "yen_per_kwh": _round_float(effective_rate, 2),
    }


# ---------------------------------------------------------------------------
# Output JSON Construction & Atomic Write
# ---------------------------------------------------------------------------


def build_output_payload(
    *,
    now: datetime,
    readings: Sequence[StoredReading],
    latest_reading_end: datetime | None,
    tariff: SupplyPointTariff | None,
    adders: AdderSchedule,
    config: AppConfig,
) -> dict[str, Any]:
    """Build the output JSON (today / yesterday / cycle / slots / current band)."""
    now_jst = now.astimezone(JST)
    today_date = now_jst.date()
    yesterday_date = today_date - timedelta(days=1)

    today_start_jst = datetime(today_date.year, today_date.month, today_date.day, tzinfo=JST)
    tomorrow_start_jst = today_start_jst + timedelta(days=1)
    yesterday_start_jst = today_start_jst - timedelta(days=1)
    cycle_start_jst = cycle_start_for(now_jst, config.cycle_start_day)

    priced_by_start, _ = price_readings(
        readings,
        tariff=tariff,
        adders=adders,
        cycle_start_day=config.cycle_start_day,
        happy_hour=config.happy_hour,
        government_subsidy=config.government_subsidy,
    )

    # Today's 48 half-hour slots (00:00 .. 23:30 JST).
    slots_json: list[dict[str, Any]] = []
    today_kwh = Decimal(0)
    today_yen_sum = Decimal(0)
    today_yen_known = True
    today_discount = Decimal(0)
    today_gov_discount = Decimal(0)
    today_present_count = 0

    for idx in range(SLOTS_PER_DAY):
        slot_start_jst = today_start_jst + idx * SLOT_DURATION
        slot_start_utc = slot_start_jst.astimezone(UTC)
        priced = priced_by_start.get(slot_start_utc)
        if priced is None:
            slots_json.append(
                {
                    "start": slot_start_jst.strftime("%H:%M"),
                    "kwh": None,
                    "yen": None,
                    "band": band_for_moment(slot_start_utc, tariff),
                }
            )
        else:
            today_present_count += 1
            today_kwh += priced.kwh
            today_discount += priced.discount_yen
            today_gov_discount += priced.gov_subsidy_discount_yen
            if priced.net_yen is not None:
                today_yen_sum += priced.net_yen
            else:
                today_yen_known = False
            slots_json.append(
                {
                    "start": slot_start_jst.strftime("%H:%M"),
                    "kwh": _round_float(priced.kwh, 3),
                    "yen": None if priced.net_yen is None else _round_float(priced.net_yen, 2),
                    "band": priced.band,
                }
            )

    today_yen: float | None
    if today_present_count == 0:
        today_yen = 0.0
    elif today_yen_known:
        today_yen = _round_float(today_yen_sum, 2)
    else:
        today_yen = None

    # Yesterday aggregation.
    y_start_utc = yesterday_start_jst.astimezone(UTC)
    t_start_utc = today_start_jst.astimezone(UTC)
    y_kwh, y_yen, y_gov_discount = _aggregate_range(priced_by_start, y_start_utc, t_start_utc)

    # Current billing cycle aggregation (from cycle_start_jst through end of today).
    c_start_utc = cycle_start_jst.astimezone(UTC)
    c_end_utc = tomorrow_start_jst.astimezone(UTC)
    c_kwh, c_yen, c_gov_discount = _aggregate_range(priced_by_start, c_start_utc, c_end_utc)

    effective_latest = latest_reading_end
    if effective_latest is None and readings:
        effective_latest = max(item.end_at for item in readings)

    return {
        "updated": now_jst.isoformat(timespec="seconds"),
        "latest_reading_end": (
            None
            if effective_latest is None
            else effective_latest.astimezone(JST).isoformat(timespec="seconds")
        ),
        "estimate": True,
        "today": {
            "date": today_date.isoformat(),
            "kwh": _round_float(today_kwh, 3),
            "yen": today_yen,
            "complete": today_present_count == SLOTS_PER_DAY,
            "happy_hour_discount_yen": _round_float(today_discount, 2),
            "gov_subsidy_discount_yen": _round_float(today_gov_discount, 2),
        },
        "yesterday": {
            "date": yesterday_date.isoformat(),
            "kwh": _round_float(y_kwh, 3),
            "yen": y_yen,
            "gov_subsidy_discount_yen": _round_float(y_gov_discount, 2),
        },
        "cycle": {
            "from": cycle_start_jst.date().isoformat(),
            "kwh": _round_float(c_kwh, 3),
            "yen": c_yen,
            "gov_subsidy_discount_yen": _round_float(c_gov_discount, 2),
        },
        "slots": slots_json,
        "current_band": current_band_info(
            now_jst,
            tariff=tariff,
            adders=adders,
            happy_hour=config.happy_hour,
            cycle_kwh_so_far=c_kwh,
            government_subsidy=config.government_subsidy,
        ),
    }


def _aggregate_range(
    priced_by_start: Mapping[datetime, PricedSlot],
    start_utc: datetime,
    end_utc: datetime,
) -> tuple[Decimal, float | None, Decimal]:
    total_kwh = Decimal(0)
    total_yen = Decimal(0)
    total_gov_discount = Decimal(0)
    count = 0
    yen_known = True
    for slot_start, slot in priced_by_start.items():
        if start_utc <= slot_start < end_utc:
            count += 1
            total_kwh += slot.kwh
            total_gov_discount += slot.gov_subsidy_discount_yen
            if slot.net_yen is not None:
                total_yen += slot.net_yen
            else:
                yen_known = False
    if count == 0:
        return Decimal(0), 0.0, Decimal(0)
    if not yen_known:
        return total_kwh, None, total_gov_discount
    return total_kwh, _round_float(total_yen, 2), total_gov_discount


def atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int = 0o644) -> None:
    """Write JSON atomically using temp file + fsync + os.replace."""
    resolved = path.expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=resolved.parent,
            prefix=f".{resolved.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, resolved)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# End-to-End Modes (--once, --dry-run, --check-config)
# ---------------------------------------------------------------------------


async def run_once(
    config: AppConfig,
    *,
    credentials_path: Path,
    output_override: Path | None = None,
) -> dict[str, Any]:
    creds, warning = load_credentials(credentials_path)
    if warning:
        print(warning, file=sys.stderr)

    now_utc = datetime.now(UTC)
    now_jst = now_utc.astimezone(JST)
    today_start_jst = datetime(now_jst.year, now_jst.month, now_jst.day, tzinfo=JST)
    tomorrow_start_utc = (today_start_jst + timedelta(days=1)).astimezone(UTC)
    yesterday_start_utc = (today_start_jst - timedelta(days=1)).astimezone(UTC)
    cycle_start_utc = cycle_start_for(now_jst, config.cycle_start_day).astimezone(UTC)
    store_window_start_utc = min(cycle_start_utc, yesterday_start_utc)

    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        raw_client = OejpGraphQLClient(session)
        auth_session = PasswordAuthSession(
            raw_client,
            email=creds.email,
            password=creds.password,
        )
        client = AuthenticatedGraphQLClient(raw_client, auth_session)

        try:
            account, supply_point, capabilities = await async_discover_primary(client)
            tariffs = await async_fetch_supply_point_tariffs(client, account.number)
        except OejpAuthenticationError as err:
            raise UsageError("Octopus Energy Japan authentication failed (check email/password)") from err
        except OejpRateLimitError as err:
            raise UsageError("Octopus Energy Japan API rate limit reached") from err
        except OejpError as err:
            raise UsageError(f"Octopus Energy Japan API error during discovery: {err}") from err

        tariff = _select_tariff_for_point(tariffs, supply_point)
        s_hash = series_hash_for(account.number, supply_point.id)

        router = ReadingProviderRouter(
            GenericReadingsProvider(client, capabilities),
            LegacyHalfHourlyProvider(client, capabilities),
            capabilities,
        )

        with UsageStore(config.db_path) as store:
            existing_starts = store.get_existing_starts(
                s_hash,
                store_window_start_utc,
                tomorrow_start_utc,
            )
            windows = compute_fetch_windows(
                now_utc,
                store_window_start_utc,
                existing_starts,
            )

            fetched_readings: list[EnergyReading] = []
            for win_start, win_end in windows:
                try:
                    result = await router.async_get_readings(
                        supply_point,
                        ReadingDirection.IMPORT,
                        win_start,
                        win_end,
                    )
                except OejpNoReadingProviderError as err:
                    raise UsageError(f"No compatible reading API available: {err}") from err
                except OejpRateLimitError as err:
                    raise UsageError("Octopus Energy Japan API rate limit reached") from err
                except OejpAuthenticationError as err:
                    raise UsageError("Octopus Energy Japan authentication expired or rejected") from err
                except OejpError as err:
                    raise UsageError(f"Octopus Energy Japan API error fetching readings: {err}") from err
                fetched_readings.extend(result.readings)

            normalized = normalize_half_hourly_readings(fetched_readings)
            store.upsert_readings(s_hash, normalized, updated_at=now_utc)

            stored_readings = store.load_readings(
                s_hash,
                store_window_start_utc,
                tomorrow_start_utc,
            )
            latest_end = store.latest_reading_end(s_hash)

    archived_adders = load_archived_adders(config.tariff_history_path, s_hash)
    adder_schedule, updated_archive = build_adder_schedule(
        tariff,
        archived=archived_adders,
        observed_at=now_utc,
    )
    if updated_archive is not None:
        save_archived_adders(config.tariff_history_path, s_hash, updated_archive)

    payload = build_output_payload(
        now=now_jst,
        readings=stored_readings,
        latest_reading_end=latest_end,
        tariff=tariff,
        adders=adder_schedule,
        config=config,
    )
    target_path = output_override if output_override is not None else config.output_path
    atomic_write_json(target_path, payload, mode=0o644)
    return payload


def _select_tariff_for_point(
    tariffs: Sequence[SupplyPointTariff],
    supply_point: OejpSupplyPoint,
) -> SupplyPointTariff | None:
    target_ids = {supply_point.id}
    if supply_point.spin:
        target_ids.add(supply_point.spin)
    for item in tariffs:
        if item.supply_point_id in target_ids:
            return item
    return tariffs[0] if tariffs else None


def run_dry_run(
    config: AppConfig,
    *,
    fixture_path: Path = DEFAULT_FIXTURE_PATH,
    output_path: Path = DEFAULT_DRY_RUN_OUTPUT_PATH,
) -> dict[str, Any]:
    """Generate sample JSON from bundled fictional fixture without network or credentials."""
    try:
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    except OSError as err:
        raise UsageError(f"Dry-run fixture not found: {fixture_path}") from err
    except json.JSONDecodeError as err:
        raise UsageError(f"Dry-run fixture is not valid JSON: {fixture_path}") from err

    now_jst = datetime.fromisoformat(fixture["now"]).astimezone(JST)
    now_utc = now_jst.astimezone(UTC)

    tariff_payload = fixture["tariff_graphql_response"]
    account_number = tariff_payload["account"]["number"]
    tariffs = parse_supply_point_tariffs(tariff_payload, account_number)
    tariff = tariffs[0] if tariffs else None

    raw_readings: list[StoredReading] = []
    for entry in fixture["readings"]:
        start_at = datetime.fromisoformat(entry["start_at"]).astimezone(UTC)
        end_at = datetime.fromisoformat(entry["end_at"]).astimezone(UTC)
        raw_readings.append(
            StoredReading(
                start_at=start_at,
                end_at=end_at,
                kwh=Decimal(str(entry["kwh"])),
                source="fixture",
            )
        )

    # Exercise SQLite storage path in memory without touching disk.
    series_hash = "fixture"
    today_start_jst = datetime(now_jst.year, now_jst.month, now_jst.day, tzinfo=JST)
    tomorrow_start_utc = (today_start_jst + timedelta(days=1)).astimezone(UTC)
    yesterday_start_utc = (today_start_jst - timedelta(days=1)).astimezone(UTC)
    cycle_start_utc = cycle_start_for(now_jst, config.cycle_start_day).astimezone(UTC)
    window_start_utc = min(cycle_start_utc, yesterday_start_utc)

    with UsageStore(":memory:") as store:
        store.upsert_readings(series_hash, raw_readings, updated_at=now_utc)
        stored_readings = store.load_readings(series_hash, window_start_utc, tomorrow_start_utc)
        latest_end = store.latest_reading_end(series_hash)

    adder_schedule, _ = build_adder_schedule(
        tariff,
        archived=(),
        observed_at=now_utc,
    )

    payload = build_output_payload(
        now=now_jst,
        readings=stored_readings,
        latest_reading_end=latest_end,
        tariff=tariff,
        adders=adder_schedule,
        config=config,
    )
    atomic_write_json(output_path, payload, mode=0o644)
    return payload


def run_check_config(config_path: Path, credentials_path: Path) -> int:
    """Validate config.json, vendored modules, and credentials file status."""
    config, created = load_or_create_config(config_path)
    status = "created default" if created else "loaded"
    print(f"config: OK ({status}: {config_path})")
    print(
        f"  cycle_start_day={config.cycle_start_day}, "
        f"happy_hour.enabled={config.happy_hour.enabled} "
        f"({config.happy_hour.from_date}..{config.happy_hour.to_date} "
        f"{_fmt_hhmm(config.happy_hour.start_minutes)}-{_fmt_hhmm(config.happy_hour.end_minutes)} "
        f"-{config.happy_hour.yen_per_kwh} yen/kWh)"
    )
    gs_periods_desc = ", ".join(
        f"{p.from_date}..{p.to_date} -{p.yen_per_kwh} yen/kWh"
        for p in config.government_subsidy.periods
    )
    print(
        f"  government_subsidy.enabled={config.government_subsidy.enabled}"
        + (f" ({gs_periods_desc})" if gs_periods_desc else "")
    )
    print(f"  output={config.output_path}")
    print(f"  db_path={config.db_path}")

    # Verify shipped adder baseline loads cleanly.
    try:
        sched = baseline_schedule("03")
        print(f"vendor baseline: OK ({len(sched.records)} records for area 03)")
    except AdderBaselineError as err:
        raise UsageError(f"Vendored adder baseline error: {err}") from err

    cred_resolved = credentials_path.expanduser()
    if not cred_resolved.exists():
        print(f"credentials: NOT FOUND ({cred_resolved}) -- required for --once")
        return 0

    _, warning = load_credentials(cred_resolved)
    if warning:
        print(warning, file=sys.stderr)
        print(f"credentials: PRESENT with loose permissions ({cred_resolved})")
    else:
        print(f"credentials: OK ({cred_resolved}, mode 0600)")
    return 0


# ---------------------------------------------------------------------------
# Helpers & CLI Entrypoint
# ---------------------------------------------------------------------------


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC)


def _round_float(value: Decimal, places: int) -> float:
    quant = Decimal(10) ** (-places)
    return float(value.quantize(quant, rounding=ROUND_HALF_UP))


def _fmt_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch Octopus Energy Japan 30-min usage and generate Tab5 JSON.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--once",
        action="store_true",
        help="Authenticate, fetch latest/missing 30-min readings, and write output JSON.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate octopus.sample.json from bundled fictional fixture (no network/auth).",
    )
    mode.add_argument(
        "--check-config",
        action="store_true",
        help="Validate config.json (creating default if absent) and check credentials status.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to config.json (default: ./config.json).",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=DEFAULT_CREDENTIALS_PATH,
        help="Path to credentials.json (default: ~/.config/octopus/credentials.json).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Override output JSON path.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if args.check_config:
            return run_check_config(args.config, args.credentials)

        config, _ = load_or_create_config(args.config)
        if args.dry_run:
            target = args.output if args.output is not None else DEFAULT_DRY_RUN_OUTPUT_PATH
            run_dry_run(config, output_path=target)
            return 0

        if args.once:
            asyncio.run(
                run_once(
                    config,
                    credentials_path=args.credentials,
                    output_override=args.output,
                )
            )
            return 0
    except UsageError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    except Exception as err:  # pragma: no cover - defensive top-level guard
        print(f"ERROR: Unexpected failure ({type(err).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
