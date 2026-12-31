# Vendored Upstream Code

- **Repository**: https://github.com/SteveShin323/ha-octopus-energy-japan
- **Version**: v1.4.4
- **Commit**: `35f8ead5f93868d5ef782044edc767758c1d9375` (`35f8ead`)
- **License**: MIT (see [LICENSE](LICENSE))

## Included Modules (Home Assistant-free subset)

Copied unmodified from `custom_components/octopus_energy_japan/`:

- `api/` (GraphQL client, auth boundary, discovery, operations, readings, tariff, TOU schedules, errors, models, commercial, device_auth, rate_limit)
- `tariff_cost.py` (tariff cost projection engine)
- `billing_period.py` (billing cycle boundary calendar)
- `tariff_history.py` (fuel cost adjustment and renewable levy schedule archive)
- `adder_baseline.py` (public baseline loader for adders)
- `data/adder_baseline.json` (shipped public baseline data for fuel cost adjustment and renewable levy)

`vendor/octopus_energy_japan/__init__.py` is a minimal package marker replacing the Home Assistant integration entrypoint.

## Local Compatibility Patches (Python 3.13)

Upstream v1.4.4 targets Python 3.14 (PEP 758 unparenthesized `except A, B:`). Two lines were parenthesized for Python 3.13 compatibility:

- `vendor/octopus_energy_japan/api/client.py`: `except (TypeError, ValueError, OverflowError):`
- `vendor/octopus_energy_japan/api/tariff.py`: `except (InvalidOperation, ValueError):`
