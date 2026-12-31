"""Unit tests for octopus_usage.py."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import octopus_usage as ou  # noqa: E402
from octopus_energy_japan.api.tariff import (  # noqa: E402
    SupplyPointTariff,
    TariffAdder,
    TariffBand,
    TariffUnpriceable,
    parse_supply_point_tariffs,
)
from octopus_energy_japan.api.tou import JST  # noqa: E402
from octopus_energy_japan.tariff_history import (  # noqa: E402
    AdderKind,
    AdderSchedule,
    ArchivedAdder,
)


def _sample_happy_hour(*, enabled: bool = True) -> ou.HappyHourConfig:
    return ou.HappyHourConfig(
        enabled=enabled,
        from_date=date(2026, 12, 15),
        to_date=date(2027, 2, 15),
        start_minutes=11 * 60,
        end_minutes=13 * 60,
        yen_per_kwh=Decimal("2.0"),
    )


def _sample_gov_subsidy(*, enabled: bool = True) -> ou.GovernmentSubsidyConfig:
    return ou.GovernmentSubsidyConfig(
        enabled=enabled,
        periods=(
            ou.GovernmentSubsidyPeriod(date(2026, 12, 18), date(2027, 1, 17), Decimal("1.0")),
            ou.GovernmentSubsidyPeriod(date(2027, 1, 18), date(2027, 2, 17), Decimal("4.5")),
            ou.GovernmentSubsidyPeriod(date(2027, 2, 18), date(2027, 3, 17), Decimal("4.5")),
        ),
    )


def _sample_ev_tariff(*, unknown_scheme: bool = False) -> SupplyPointTariff:
    return SupplyPointTariff(
        account_number="A-TEST0000",
        supply_point_id="SP-TEST-01",
        product_code="EV_TEST_03",
        product_name="EV Test",
        steps=(),
        standing_charge_per_day=Decimal("48.00"),  # Exactly 1.00 yen per 30-min slot
        fuel_cost_adjustment=TariffAdder(
            price_inc_tax=Decimal("-2.00"),
            valid_from=datetime(2026, 12, 1, 0, 0, tzinfo=JST).astimezone(UTC),
            valid_to=datetime(2027, 1, 1, 0, 0, tzinfo=JST).astimezone(UTC),
        ),
        renewable_energy_levy=TariffAdder(
            price_inc_tax=Decimal("4.00"),
            valid_from=datetime(2026, 5, 1, 0, 0, tzinfo=JST).astimezone(UTC),
            valid_to=datetime(2027, 5, 1, 0, 0, tzinfo=JST).astimezone(UTC),
        ),
        bands=(
            TariffBand("DAY", "CONSUMPTION_03_DAY", Decimal("28.00")),
            TariffBand("NIGHT", "CONSUMPTION_03_NIGHT", Decimal("24.00")),
            TariffBand("STANDARD", "CONSUMPTION_03_STANDARD", Decimal("34.00")),
        ),
        tou_scheme="unknown_ev_scheme" if unknown_scheme else "tgoe_ev_tou_jan_25_scheme",
        grid_operator_code="03",
        unpriceable_reason=(
            TariffUnpriceable.TIME_OF_USE_SCHEME_UNKNOWN if unknown_scheme else None
        ),
    )


def _sample_adders() -> AdderSchedule:
    observed_at = datetime(2026, 12, 31, 0, 0, tzinfo=UTC)
    return AdderSchedule(
        (
            ArchivedAdder(
                kind=AdderKind.FUEL_COST_ADJUSTMENT,
                valid_from=datetime(2026, 12, 1, 0, 0, tzinfo=JST).astimezone(UTC),
                valid_to=datetime(2027, 1, 1, 0, 0, tzinfo=JST).astimezone(UTC),
                price_inc_tax=Decimal("-2.00"),
                first_observed_at=observed_at,
            ),
            ArchivedAdder(
                kind=AdderKind.RENEWABLE_ENERGY_LEVY,
                valid_from=datetime(2026, 5, 1, 0, 0, tzinfo=JST).astimezone(UTC),
                valid_to=datetime(2027, 5, 1, 0, 0, tzinfo=JST).astimezone(UTC),
                price_inc_tax=Decimal("4.00"),
                first_observed_at=observed_at,
            ),
        )
    )


def _make_config(
    tmp_dir: Path,
    *,
    cycle_start_day: int = 18,
    hh_enabled: bool = True,
    gov_subsidy: ou.GovernmentSubsidyConfig | None = None,
) -> ou.AppConfig:
    return ou.AppConfig(
        cycle_start_day=cycle_start_day,
        happy_hour=_sample_happy_hour(enabled=hh_enabled),
        output_path=tmp_dir / "out.json",
        db_path=tmp_dir / "usage.sqlite3",
        tariff_history_path=tmp_dir / "tariff_history.json",
        government_subsidy=(
            gov_subsidy if gov_subsidy is not None else ou.GovernmentSubsidyConfig(enabled=False)
        ),
    )


class TestTimeBandClassification(unittest.TestCase):
    def test_all_48_slots_in_jst(self) -> None:
        base = datetime(2026, 12, 31, 0, 0, tzinfo=JST)
        for idx in range(48):
            dt = base + timedelta(minutes=30 * idx)
            band = ou.classify_ev_band(dt)
            if 1 <= dt.hour < 5:
                self.assertEqual(band, "night", f"slot {dt.strftime('%H:%M')} should be night")
            elif 11 <= dt.hour < 13:
                self.assertEqual(band, "day", f"slot {dt.strftime('%H:%M')} should be day")
            else:
                self.assertEqual(band, "standard", f"slot {dt.strftime('%H:%M')} should be standard")

    def test_utc_to_jst_boundaries(self) -> None:
        # 02:00 UTC == 11:00 JST -> day
        self.assertEqual(ou.classify_ev_band(datetime(2026, 12, 31, 2, 0, tzinfo=UTC)), "day")
        # 04:00 UTC == 13:00 JST -> standard
        self.assertEqual(ou.classify_ev_band(datetime(2026, 12, 31, 4, 0, tzinfo=UTC)), "standard")
        # 16:00 UTC == 01:00 JST next day -> night
        self.assertEqual(ou.classify_ev_band(datetime(2026, 12, 30, 16, 0, tzinfo=UTC)), "night")
        # 20:00 UTC == 05:00 JST -> standard
        self.assertEqual(ou.classify_ev_band(datetime(2026, 12, 30, 20, 0, tzinfo=UTC)), "standard")

    def test_current_band_info_includes_adders_and_happy_hour(self) -> None:
        tariff = _sample_ev_tariff()
        adders = _sample_adders()  # net +2.00 yen/kWh
        hh = _sample_happy_hour(enabled=True)

        # 11:30 JST inside Happy Hour: day 28.00 + adders 2.00 - hh 2.00 = 28.00
        during_hh = ou.current_band_info(
            datetime(2026, 12, 31, 11, 30, tzinfo=JST),
            tariff=tariff,
            adders=adders,
            happy_hour=hh,
            cycle_kwh_so_far=Decimal(0),
        )
        self.assertEqual(during_hh, {"name": "day", "yen_per_kwh": 28.0})

        # 02:00 JST night: 24.00 + 2.00 = 26.00
        night = ou.current_band_info(
            datetime(2026, 12, 31, 2, 0, tzinfo=JST),
            tariff=tariff,
            adders=adders,
            happy_hour=hh,
            cycle_kwh_so_far=Decimal(0),
        )
        self.assertEqual(night, {"name": "night", "yen_per_kwh": 26.0})

        # Without tariff -> yen_per_kwh is None
        no_tariff = ou.current_band_info(
            datetime(2026, 12, 31, 12, 0, tzinfo=JST),
            tariff=None,
            adders=adders,
            happy_hour=hh,
            cycle_kwh_so_far=Decimal(0),
        )
        self.assertEqual(no_tariff, {"name": "day", "yen_per_kwh": None})


class TestHappyHourDiscount(unittest.TestCase):
    def test_discount_only_in_target_period_and_window(self) -> None:
        hh = _sample_happy_hour(enabled=True)
        kwh = Decimal("1.500")

        # Start date boundary inclusive, 11:00..12:30 slots covered
        for hh_time in ((11, 0), (11, 30), (12, 0), (12, 30)):
            dt = datetime(2026, 12, 15, hh_time[0], hh_time[1], tzinfo=JST)
            self.assertEqual(ou.compute_happy_hour_discount(dt, kwh, hh), Decimal("3.000"))

        # End date boundary inclusive
        dt_end = datetime(2027, 2, 15, 12, 30, tzinfo=JST)
        self.assertEqual(ou.compute_happy_hour_discount(dt_end, kwh, hh), Decimal("3.000"))

        # Just outside time window
        self.assertEqual(
            ou.compute_happy_hour_discount(datetime(2026, 12, 15, 10, 30, tzinfo=JST), kwh, hh),
            Decimal(0),
        )
        self.assertEqual(
            ou.compute_happy_hour_discount(datetime(2026, 12, 15, 13, 0, tzinfo=JST), kwh, hh),
            Decimal(0),
        )

        # Just outside date range
        self.assertEqual(
            ou.compute_happy_hour_discount(datetime(2026, 12, 14, 11, 0, tzinfo=JST), kwh, hh),
            Decimal(0),
        )
        self.assertEqual(
            ou.compute_happy_hour_discount(datetime(2027, 2, 16, 11, 0, tzinfo=JST), kwh, hh),
            Decimal(0),
        )

    def test_disabled_happy_hour_gives_zero(self) -> None:
        hh = _sample_happy_hour(enabled=False)
        dt = datetime(2026, 12, 31, 11, 30, tzinfo=JST)
        self.assertEqual(ou.compute_happy_hour_discount(dt, Decimal("2.0"), hh), Decimal(0))


class TestGovernmentSubsidy(unittest.TestCase):
    def test_in_out_periods_and_boundary_dates(self) -> None:
        gs = _sample_gov_subsidy(enabled=True)
        kwh = Decimal("2.000")

        # Just before first period (2026-12-17 23:30 JST) -> 0
        self.assertEqual(
            ou.government_subsidy_rate_at(datetime(2026, 12, 17, 23, 30, tzinfo=JST), gs),
            Decimal(0),
        )
        self.assertEqual(
            ou.compute_government_subsidy_discount(
                datetime(2026, 12, 17, 23, 30, tzinfo=JST), kwh, gs
            ),
            Decimal(0),
        )

        # Period 1 start boundary in UTC (2026-12-17 15:00 UTC == 2026-12-18 00:00 JST) -> 1.0
        p1_start_utc = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)
        self.assertEqual(ou.government_subsidy_rate_at(p1_start_utc, gs), Decimal("1.0"))
        self.assertEqual(
            ou.compute_government_subsidy_discount(p1_start_utc, kwh, gs), Decimal("2.0000")
        )

        # Period 1 end boundary (2027-01-17 23:30 JST) -> 1.0
        p1_end = datetime(2027, 1, 17, 23, 30, tzinfo=JST)
        self.assertEqual(ou.government_subsidy_rate_at(p1_end, gs), Decimal("1.0"))

        # Period 2 start boundary in UTC (2027-01-17 15:00 UTC == 2027-01-18 00:00 JST) -> 4.5
        p2_start_utc = datetime(2027, 1, 17, 15, 0, tzinfo=UTC)
        self.assertEqual(ou.government_subsidy_rate_at(p2_start_utc, gs), Decimal("4.5"))
        self.assertEqual(
            ou.compute_government_subsidy_discount(p2_start_utc, kwh, gs), Decimal("9.0000")
        )

        # Period 2 end boundary (2027-02-17 23:30 JST) -> 4.5
        self.assertEqual(
            ou.government_subsidy_rate_at(datetime(2027, 2, 17, 23, 30, tzinfo=JST), gs),
            Decimal("4.5"),
        )

        # Period 3 start & end boundaries -> 4.5
        self.assertEqual(
            ou.government_subsidy_rate_at(datetime(2027, 2, 18, 0, 0, tzinfo=JST), gs),
            Decimal("4.5"),
        )
        self.assertEqual(
            ou.government_subsidy_rate_at(datetime(2027, 3, 17, 23, 30, tzinfo=JST), gs),
            Decimal("4.5"),
        )

        # Just after last period (2027-03-18 00:00 JST) -> 0
        self.assertEqual(
            ou.government_subsidy_rate_at(datetime(2027, 3, 18, 0, 0, tzinfo=JST), gs),
            Decimal(0),
        )
        self.assertEqual(
            ou.compute_government_subsidy_discount(
                datetime(2027, 3, 18, 0, 0, tzinfo=JST), kwh, gs
            ),
            Decimal(0),
        )

    def test_disabled_or_absent_config_backwards_compatible(self) -> None:
        dt = datetime(2026, 12, 31, 15, 0, tzinfo=JST)
        gs_disabled = _sample_gov_subsidy(enabled=False)
        self.assertEqual(ou.government_subsidy_rate_at(dt, gs_disabled), Decimal(0))
        self.assertEqual(ou.government_subsidy_rate_at(dt, None), Decimal(0))
        self.assertEqual(
            ou.compute_government_subsidy_discount(dt, Decimal("3.0"), gs_disabled), Decimal(0)
        )

        # Legacy config.json without government_subsidy key loads cleanly as disabled.
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            legacy = {
                "cycle_start_day": 18,
                "happy_hour": {
                    "enabled": True,
                    "from": "2026-12-15",
                    "to": "2027-02-15",
                    "start": "11:00",
                    "end": "13:00",
                    "yen_per_kwh": 2.0,
                },
                "output": str(Path(tmp) / "out.json"),
            }
            cfg_path.write_text(json.dumps(legacy), encoding="utf-8")
            loaded, created = ou.load_or_create_config(cfg_path)
            self.assertFalse(created)
            self.assertFalse(loaded.government_subsidy.enabled)
            self.assertEqual(loaded.government_subsidy.periods, ())

            # Explicit enabled=False without periods also loads cleanly.
            legacy["government_subsidy"] = {"enabled": False}
            cfg_path.write_text(json.dumps(legacy), encoding="utf-8")
            loaded_disabled, _ = ou.load_or_create_config(cfg_path)
            self.assertFalse(loaded_disabled.government_subsidy.enabled)

            # Invalid period range raises UsageError.
            legacy["government_subsidy"] = {
                "enabled": True,
                "periods": [{"from": "2027-02-01", "to": "2027-01-01", "yen_per_kwh": 1.0}],
            }
            cfg_path.write_text(json.dumps(legacy), encoding="utf-8")
            with self.assertRaises(ou.UsageError):
                ou.load_or_create_config(cfg_path)

    def test_aggregation_and_slot_pricing_reflect_gov_subsidy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tariff = _sample_ev_tariff()
            adders = _sample_adders()
            cfg_without = _make_config(Path(tmp), gov_subsidy=_sample_gov_subsidy(enabled=False))
            cfg_with = _make_config(Path(tmp), gov_subsidy=_sample_gov_subsidy(enabled=True))

            # Readings: Dec 20 (cycle only), Dec 30 (yesterday), Dec 31 (today, incl. Happy Hour)
            readings = [
                ou.StoredReading(
                    datetime(2026, 12, 20, 10, 0, tzinfo=JST).astimezone(UTC),
                    datetime(2026, 12, 20, 10, 30, tzinfo=JST).astimezone(UTC),
                    Decimal("3.000"),
                ),
                ou.StoredReading(
                    datetime(2026, 12, 30, 14, 0, tzinfo=JST).astimezone(UTC),
                    datetime(2026, 12, 30, 14, 30, tzinfo=JST).astimezone(UTC),
                    Decimal("2.500"),
                ),
                ou.StoredReading(
                    datetime(2026, 12, 31, 11, 30, tzinfo=JST).astimezone(UTC),
                    datetime(2026, 12, 31, 12, 0, tzinfo=JST).astimezone(UTC),
                    Decimal("1.500"),
                ),
                ou.StoredReading(
                    datetime(2026, 12, 31, 15, 0, tzinfo=JST).astimezone(UTC),
                    datetime(2026, 12, 31, 15, 30, tzinfo=JST).astimezone(UTC),
                    Decimal("0.500"),
                ),
            ]
            now = datetime(2026, 12, 31, 16, 0, tzinfo=JST)
            base = ou.build_output_payload(
                now=now,
                readings=readings,
                latest_reading_end=None,
                tariff=tariff,
                adders=adders,
                config=cfg_without,
            )
            subsidized = ou.build_output_payload(
                now=now,
                readings=readings,
                latest_reading_end=None,
                tariff=tariff,
                adders=adders,
                config=cfg_with,
            )

            # Disabled config produces 0.0 gov_subsidy_discount_yen everywhere.
            self.assertEqual(base["today"]["gov_subsidy_discount_yen"], 0.0)
            self.assertEqual(base["yesterday"]["gov_subsidy_discount_yen"], 0.0)
            self.assertEqual(base["cycle"]["gov_subsidy_discount_yen"], 0.0)

            # Enabled config deducts kwh * 1.0 yen from today, yesterday, cycle, and individual slots.
            self.assertEqual(subsidized["today"]["gov_subsidy_discount_yen"], 2.0)
            self.assertEqual(subsidized["yesterday"]["gov_subsidy_discount_yen"], 2.5)
            self.assertEqual(subsidized["cycle"]["gov_subsidy_discount_yen"], 7.5)
            self.assertEqual(subsidized["today"]["happy_hour_discount_yen"], 3.0)

            self.assertAlmostEqual(base["today"]["yen"] - subsidized["today"]["yen"], 2.0, places=2)
            self.assertAlmostEqual(
                base["yesterday"]["yen"] - subsidized["yesterday"]["yen"], 2.5, places=2
            )
            self.assertAlmostEqual(base["cycle"]["yen"] - subsidized["cycle"]["yen"], 7.5, places=2)
            # Check slot-level deduction on 11:30 (slot idx 23) and 15:00 (slot idx 30)
            self.assertAlmostEqual(
                base["slots"][23]["yen"] - subsidized["slots"][23]["yen"], 1.5, places=2
            )
            self.assertAlmostEqual(
                base["slots"][30]["yen"] - subsidized["slots"][30]["yen"], 0.5, places=2
            )

    def test_aggregation_across_period_rate_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tariff = _sample_ev_tariff()
            adders = _sample_adders()
            cfg = _make_config(
                Path(tmp), hh_enabled=False, gov_subsidy=_sample_gov_subsidy(enabled=True)
            )

            # Yesterday = 2027-01-17 (1.0 yen/kWh), Today = 2027-01-18 (4.5 yen/kWh & cycle start)
            readings = [
                ou.StoredReading(
                    datetime(2027, 1, 17, 14, 0, tzinfo=JST).astimezone(UTC),
                    datetime(2027, 1, 17, 14, 30, tzinfo=JST).astimezone(UTC),
                    Decimal("2.000"),
                ),
                ou.StoredReading(
                    datetime(2027, 1, 18, 14, 0, tzinfo=JST).astimezone(UTC),
                    datetime(2027, 1, 18, 14, 30, tzinfo=JST).astimezone(UTC),
                    Decimal("2.000"),
                ),
            ]
            payload = ou.build_output_payload(
                now=datetime(2027, 1, 18, 15, 0, tzinfo=JST),
                readings=readings,
                latest_reading_end=None,
                tariff=tariff,
                adders=adders,
                config=cfg,
            )
            self.assertEqual(payload["yesterday"]["gov_subsidy_discount_yen"], 2.0)
            self.assertEqual(payload["today"]["gov_subsidy_discount_yen"], 9.0)
            self.assertEqual(payload["cycle"]["from"], "2027-01-18")
            self.assertEqual(payload["cycle"]["gov_subsidy_discount_yen"], 9.0)

    def test_current_band_reflects_government_subsidy(self) -> None:
        tariff = _sample_ev_tariff()
        adders = _sample_adders()  # net +2.00 yen/kWh
        hh = _sample_happy_hour(enabled=True)
        gs = _sample_gov_subsidy(enabled=True)

        # Period 1 standard (Dec 31 15:00 JST): 34.00 + 2.00 - 1.00 = 35.00
        self.assertEqual(
            ou.current_band_info(
                datetime(2026, 12, 31, 15, 0, tzinfo=JST),
                tariff=tariff,
                adders=adders,
                happy_hour=hh,
                cycle_kwh_so_far=Decimal(0),
                government_subsidy=gs,
            ),
            {"name": "standard", "yen_per_kwh": 35.0},
        )

        # Period 1 during Happy Hour (Dec 31 11:30 JST): 28.00 + 2.00 - 2.00 - 1.00 = 27.00
        self.assertEqual(
            ou.current_band_info(
                datetime(2026, 12, 31, 11, 30, tzinfo=JST),
                tariff=tariff,
                adders=adders,
                happy_hour=hh,
                cycle_kwh_so_far=Decimal(0),
                government_subsidy=gs,
            ),
            {"name": "day", "yen_per_kwh": 27.0},
        )

        # Period 2 standard (Jan 18 15:00 JST): 34.00 + 2.00 - 4.50 = 31.50
        # (AdderSchedule extrapolates latest fuel_cost_adjustment -2.00 forward -> net +2.00)
        self.assertEqual(
            ou.current_band_info(
                datetime(2027, 1, 18, 15, 0, tzinfo=JST),
                tariff=tariff,
                adders=adders,
                happy_hour=hh,
                cycle_kwh_so_far=Decimal(0),
                government_subsidy=gs,
            ),
            {"name": "standard", "yen_per_kwh": 31.5},
        )

        # Outside all periods (Mar 18 15:00 JST): 34.00 + 2.00 - 0.00 = 36.00
        self.assertEqual(
            ou.current_band_info(
                datetime(2027, 3, 18, 15, 0, tzinfo=JST),
                tariff=tariff,
                adders=adders,
                happy_hour=hh,
                cycle_kwh_so_far=Decimal(0),
                government_subsidy=gs,
            ),
            {"name": "standard", "yen_per_kwh": 36.0},
        )

        # Disabled -> no subsidy deduction on Dec 31 15:00 JST: 34.00 + 2.00 = 36.00
        self.assertEqual(
            ou.current_band_info(
                datetime(2026, 12, 31, 15, 0, tzinfo=JST),
                tariff=tariff,
                adders=adders,
                happy_hour=hh,
                cycle_kwh_so_far=Decimal(0),
                government_subsidy=_sample_gov_subsidy(enabled=False),
            ),
            {"name": "standard", "yen_per_kwh": 36.0},
        )

        # Without tariff -> yen_per_kwh remains None
        self.assertEqual(
            ou.current_band_info(
                datetime(2026, 12, 31, 15, 0, tzinfo=JST),
                tariff=None,
                adders=adders,
                happy_hour=hh,
                cycle_kwh_so_far=Decimal(0),
                government_subsidy=gs,
            ),
            {"name": "standard", "yen_per_kwh": None},
        )


class TestBillingCycleStart(unittest.TestCase):
    def test_cycle_start_day_18(self) -> None:
        self.assertEqual(
            ou.cycle_start_for(datetime(2026, 12, 31, 21, 0, tzinfo=JST), 18),
            datetime(2026, 12, 18, 0, 0, tzinfo=JST),
        )
        self.assertEqual(
            ou.cycle_start_for(datetime(2026, 12, 18, 0, 0, tzinfo=JST), 18),
            datetime(2026, 12, 18, 0, 0, tzinfo=JST),
        )
        self.assertEqual(
            ou.cycle_start_for(datetime(2026, 12, 17, 23, 30, tzinfo=JST), 18),
            datetime(2026, 11, 18, 0, 0, tzinfo=JST),
        )
        # Year boundary
        self.assertEqual(
            ou.cycle_start_for(datetime(2027, 1, 5, 9, 0, tzinfo=JST), 18),
            datetime(2026, 12, 18, 0, 0, tzinfo=JST),
        )

    def test_cycle_start_short_month_clamping(self) -> None:
        self.assertEqual(
            ou.cycle_start_for(datetime(2026, 3, 10, 12, 0, tzinfo=JST), 31),
            datetime(2026, 2, 28, 0, 0, tzinfo=JST),
        )
        self.assertEqual(
            ou.cycle_start_for(datetime(2024, 3, 10, 12, 0, tzinfo=JST), 31),
            datetime(2024, 2, 29, 0, 0, tzinfo=JST),
        )

    def test_fetch_windows_skips_cached_older_slots(self) -> None:
        now_utc = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        cycle_start_utc = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # Dec 18 00:00 JST
        recent_start = ou.floor_to_30min(now_utc - timedelta(hours=72))

        # Populate every slot before recent_start
        existing = set()
        cursor = cycle_start_utc
        while cursor < recent_start:
            existing.add(cursor)
            cursor += ou.SLOT_DURATION

        windows = ou.compute_fetch_windows(now_utc, cycle_start_utc, existing)
        # Only the trailing 72h window should be fetched
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0][0], recent_start)

        # Remove one slot from Dec 20 -> should trigger one missing window + recent 72h
        missing_slot = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
        existing.remove(missing_slot)
        windows_with_gap = ou.compute_fetch_windows(now_utc, cycle_start_utc, existing)
        self.assertEqual(len(windows_with_gap), 2)
        self.assertEqual(windows_with_gap[0], (missing_slot, missing_slot + ou.SLOT_DURATION))


class TestAggregationPricingAndStorage(unittest.TestCase):
    def test_partial_day_and_complete_day_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp))
            tariff = _sample_ev_tariff()
            adders = _sample_adders()

            # Build 48 slots for yesterday (Dec 30) and 26 slots for today (Dec 31, 00:00..12:30)
            readings: list[ou.StoredReading] = []
            y_start = datetime(2026, 12, 30, 0, 0, tzinfo=JST)
            for idx in range(48):
                s = (y_start + timedelta(minutes=30 * idx)).astimezone(UTC)
                readings.append(ou.StoredReading(s, s + ou.SLOT_DURATION, Decimal("1.000")))

            t_start = datetime(2026, 12, 31, 0, 0, tzinfo=JST)
            for idx in range(26):  # 00:00 .. 12:30 (includes 4 Happy Hour slots)
                s = (t_start + timedelta(minutes=30 * idx)).astimezone(UTC)
                readings.append(ou.StoredReading(s, s + ou.SLOT_DURATION, Decimal("1.000")))

            payload = ou.build_output_payload(
                now=datetime(2026, 12, 31, 14, 0, tzinfo=JST),
                readings=readings,
                latest_reading_end=None,
                tariff=tariff,
                adders=adders,
                config=config,
            )

            self.assertTrue(payload["estimate"])
            self.assertEqual(payload["today"]["date"], "2026-12-31")
            self.assertEqual(payload["today"]["kwh"], 26.0)
            self.assertFalse(payload["today"]["complete"])
            # 4 slots in 11:00..12:30 * 1.0 kWh * 2.0 yen/kWh = 8.0 yen
            self.assertEqual(payload["today"]["happy_hour_discount_yen"], 8.0)

            # Check unpublished slots are null, not 0
            self.assertEqual(len(payload["slots"]), 48)
            self.assertIsNotNone(payload["slots"][25]["kwh"])
            self.assertIsNone(payload["slots"][26]["kwh"])
            self.assertIsNone(payload["slots"][26]["yen"])

            # Verify exact math for today:
            # 8 night slots (01:00..04:30) @ (24+2) + 1 standing = 27.00 * 8 = 216
            # 4 day slots (11:00..12:30) @ (28+2-2) + 1 standing = 29.00 * 4 = 116
            # 14 standard slots (00:00,00:30, 05:00..10:30) @ (34+2) + 1 standing = 37.00 * 14 = 518
            # Total = 216 + 116 + 518 = 850.00 yen
            self.assertEqual(payload["today"]["yen"], 850.0)

            # Yesterday (48 slots):
            # 8 night * 27 + 4 day * 29 + 36 standard * 37 = 216 + 116 + 1332 = 1664.00
            self.assertEqual(payload["yesterday"]["kwh"], 48.0)
            self.assertEqual(payload["yesterday"]["yen"], 1664.0)

            # Cycle = yesterday + today = 74 kWh, 2514.00 yen
            self.assertEqual(payload["cycle"]["from"], "2026-12-18")
            self.assertEqual(payload["cycle"]["kwh"], 74.0)
            self.assertEqual(payload["cycle"]["yen"], 2514.0)

            # Complete all 48 slots for today -> today.complete becomes True
            for idx in range(26, 48):
                s = (t_start + timedelta(minutes=30 * idx)).astimezone(UTC)
                readings.append(ou.StoredReading(s, s + ou.SLOT_DURATION, Decimal("1.000")))

            full_payload = ou.build_output_payload(
                now=datetime(2026, 12, 31, 23, 55, tzinfo=JST),
                readings=readings,
                latest_reading_end=None,
                tariff=tariff,
                adders=adders,
                config=config,
            )
            self.assertTrue(full_payload["today"]["complete"])
            self.assertEqual(full_payload["today"]["yen"], 1664.0)

    def test_cycle_boundary_excludes_yesterday_on_start_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp), cycle_start_day=18, hh_enabled=False)
            tariff = _sample_ev_tariff()
            adders = _sample_adders()

            y_slot = datetime(2027, 1, 17, 12, 0, tzinfo=JST).astimezone(UTC)
            t_slot = datetime(2027, 1, 18, 12, 0, tzinfo=JST).astimezone(UTC)
            readings = [
                ou.StoredReading(y_slot, y_slot + ou.SLOT_DURATION, Decimal("2.0")),
                ou.StoredReading(t_slot, t_slot + ou.SLOT_DURATION, Decimal("1.0")),
            ]

            payload = ou.build_output_payload(
                now=datetime(2027, 1, 18, 13, 0, tzinfo=JST),
                readings=readings,
                latest_reading_end=None,
                tariff=tariff,
                adders=adders,
                config=config,
            )
            self.assertEqual(payload["yesterday"]["kwh"], 2.0)
            self.assertEqual(payload["today"]["kwh"], 1.0)
            self.assertEqual(payload["cycle"]["from"], "2027-01-18")
            self.assertEqual(payload["cycle"]["kwh"], 1.0)

    def test_ev_band_fallback_matches_upstream_pricing(self) -> None:
        tariff_upstream = _sample_ev_tariff(unknown_scheme=False)
        tariff_fallback = _sample_ev_tariff(unknown_scheme=True)
        adders = _sample_adders()
        hh = _sample_happy_hour(enabled=True)

        slot_times = [
            datetime(2026, 12, 31, 2, 0, tzinfo=JST).astimezone(UTC),
            datetime(2026, 12, 31, 11, 30, tzinfo=JST).astimezone(UTC),
            datetime(2026, 12, 31, 18, 0, tzinfo=JST).astimezone(UTC),
        ]
        readings = [ou.StoredReading(s, s + ou.SLOT_DURATION, Decimal("1.25")) for s in slot_times]

        priced_up, mode_up = ou.price_readings(
            readings, tariff=tariff_upstream, adders=adders, cycle_start_day=18, happy_hour=hh
        )
        priced_fb, mode_fb = ou.price_readings(
            readings, tariff=tariff_fallback, adders=adders, cycle_start_day=18, happy_hour=hh
        )
        self.assertEqual(mode_up, "upstream_tariff_cost")
        self.assertEqual(mode_fb, "ev_band_fallback")
        for s in slot_times:
            self.assertEqual(priced_up[s].net_yen, priced_fb[s].net_yen)

    def test_empty_readings_produces_null_slots_and_no_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp))
            payload = ou.build_output_payload(
                now=datetime(2026, 12, 31, 0, 10, tzinfo=JST),
                readings=[],
                latest_reading_end=None,
                tariff=_sample_ev_tariff(),
                adders=_sample_adders(),
                config=config,
            )
            self.assertIsNone(payload["latest_reading_end"])
            self.assertFalse(payload["today"]["complete"])
            self.assertEqual(payload["today"]["kwh"], 0.0)
            self.assertEqual(payload["today"]["yen"], 0.0)
            self.assertEqual(len(payload["slots"]), 48)
            self.assertTrue(all(slot["kwh"] is None and slot["yen"] is None for slot in payload["slots"]))

    def test_sqlite_store_overwrites_corrected_values(self) -> None:
        s = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)
        e = s + ou.SLOT_DURATION
        with ou.UsageStore(":memory:") as store:
            store.upsert_readings(
                "hash1",
                [ou.StoredReading(s, e, Decimal("0.500"), version="1")],
                updated_at=datetime(2026, 12, 31, 3, 0, tzinfo=UTC),
            )
            store.upsert_readings(
                "hash1",
                [ou.StoredReading(s, e, Decimal("0.750"), version="2")],
                updated_at=datetime(2026, 12, 31, 4, 0, tzinfo=UTC),
            )
            loaded = store.load_readings("hash1", s, e)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].kwh, Decimal("0.750"))
            self.assertEqual(loaded[0].version, "2")


class TestCliAndSecurity(unittest.TestCase):
    def test_missing_credentials_fails_cleanly_without_overwriting_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_path = tmp_path / "octopus.json"
            out_path.write_text('{"sentinel": true}\n', encoding="utf-8")
            cfg_path = tmp_path / "config.json"
            missing_cred = tmp_path / "no_such_credentials.json"

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = ou.main(
                    [
                        "--once",
                        "--config",
                        str(cfg_path),
                        "--credentials",
                        str(missing_cred),
                        "--output",
                        str(out_path),
                    ]
                )
            self.assertNotEqual(rc, 0)
            stderr_lines = [line for line in err_buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(stderr_lines), 1)
            self.assertIn("Credentials file not found", stderr_lines[0])
            # Existing output must remain untouched!
            self.assertEqual(out_path.read_text(encoding="utf-8"), '{"sentinel": true}\n')

    def test_loose_credentials_permissions_warn_without_leaking_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = Path(tmp) / "credentials.json"
            cred_path.write_text(
                json.dumps({"email": "secret-user@example.test", "password": "super-secret-pw"}),
                encoding="utf-8",
            )
            os.chmod(cred_path, 0o644)
            creds, warning = ou.load_credentials(cred_path)
            self.assertEqual(creds.email, "secret-user@example.test")
            self.assertIsNotNone(warning)
            assert warning is not None
            self.assertIn("0644", warning)
            self.assertNotIn("super-secret-pw", warning)
            self.assertNotIn("secret-user@example.test", warning)

            os.chmod(cred_path, 0o600)
            _, ok_warning = ou.load_credentials(cred_path)
            self.assertIsNone(ok_warning)

    def test_dry_run_schema_and_no_pii(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            out_path = tmp_path / "octopus.sample.json"
            rc = ou.main(["--dry-run", "--config", str(cfg_path), "--output", str(out_path)])
            self.assertEqual(rc, 0)

            raw_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn("A-FIXTURE00", raw_text)
            self.assertNotIn("SP-FIXTURE-0001", raw_text)
            self.assertNotIn("0300000000000000000000", raw_text)

            data = json.loads(raw_text)
            expected_top = {
                "updated",
                "latest_reading_end",
                "estimate",
                "today",
                "yesterday",
                "cycle",
                "slots",
                "current_band",
            }
            self.assertEqual(set(data.keys()), expected_top)
            self.assertTrue(data["updated"].endswith("+09:00"))
            self.assertTrue(data["latest_reading_end"].endswith("+09:00"))
            self.assertIs(data["estimate"], True)
            self.assertEqual(
                set(data["today"].keys()),
                {
                    "date",
                    "kwh",
                    "yen",
                    "complete",
                    "happy_hour_discount_yen",
                    "gov_subsidy_discount_yen",
                },
            )
            self.assertEqual(
                set(data["yesterday"].keys()),
                {"date", "kwh", "yen", "gov_subsidy_discount_yen"},
            )
            self.assertEqual(
                set(data["cycle"].keys()),
                {"from", "kwh", "yen", "gov_subsidy_discount_yen"},
            )
            # Default config enables government_subsidy (1.0 yen/kWh on 2026-12-18..2027-01-17)
            self.assertEqual(data["today"]["gov_subsidy_discount_yen"], data["today"]["kwh"])
            self.assertEqual(
                data["yesterday"]["gov_subsidy_discount_yen"], data["yesterday"]["kwh"]
            )
            self.assertEqual(data["cycle"]["gov_subsidy_discount_yen"], data["cycle"]["kwh"])

            # Verify --dry-run with government_subsidy disabled increases yen by exact subsidy
            cfg_no_gs_path = tmp_path / "config_no_gs.json"
            raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw_cfg["government_subsidy"]["enabled"] = False
            cfg_no_gs_path.write_text(json.dumps(raw_cfg), encoding="utf-8")
            out_no_gs = tmp_path / "octopus_no_gs.sample.json"
            rc_no_gs = ou.main(
                ["--dry-run", "--config", str(cfg_no_gs_path), "--output", str(out_no_gs)]
            )
            self.assertEqual(rc_no_gs, 0)
            data_no_gs = json.loads(out_no_gs.read_text(encoding="utf-8"))
            self.assertEqual(data_no_gs["today"]["gov_subsidy_discount_yen"], 0.0)
            self.assertAlmostEqual(
                data_no_gs["today"]["yen"] - data["today"]["yen"],
                data["today"]["gov_subsidy_discount_yen"],
                places=2,
            )
            self.assertAlmostEqual(
                data_no_gs["current_band"]["yen_per_kwh"] - data["current_band"]["yen_per_kwh"],
                1.0,
                places=2,
            )
            self.assertEqual(len(data["slots"]), 48)
            self.assertEqual(data["slots"][0]["start"], "00:00")
            self.assertEqual(data["slots"][-1]["start"], "23:30")
            for slot in data["slots"]:
                self.assertEqual(set(slot.keys()), {"start", "kwh", "yen", "band"})
                self.assertIn(slot["band"], {"day", "night", "standard"})
            self.assertEqual(set(data["current_band"].keys()), {"name", "yen_per_kwh"})
            self.assertIn(data["current_band"]["name"], {"day", "night", "standard"})
            self.assertIsInstance(data["current_band"]["yen_per_kwh"], (int, float))


if __name__ == "__main__":
    unittest.main()
