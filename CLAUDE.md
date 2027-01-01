# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Python library of shared CDK Terrain (cdktn) helper classes for Grafana alert rules, dashboards, and monitoring. Consumed by site-specific cdktn projects via pip from git. Requires Python >= 3.10.

## Commands

```bash
# Install for development with test dependencies
pip install -e ".[test]"

# Run all tests
pytest

# Run a single test file or test
pytest tests/test_utils.py
pytest tests/test_imports.py::test_alert_rule_classes -v
```

No linter or formatter is configured.

## Architecture

### Core Inheritance Hierarchy

`MetricThresholdRule` (in `alert_rule_helpers.py`, ~350 lines) is the central abstraction. It builds Grafana alert rules with two strategies:
- **Modern alert rules**: 3-stage pipeline (Query → Reduce → Threshold) using `RuleGroupRuleData` expressions
- **Classic conditions**: Multi-query evaluation using `condition` blocks with combined conditions

Specialized subclasses: `MetricMeanThresholdRule`, `MetricMinThresholdRule`, `MetricMaxThresholdRule`, `MetricLastThresholdRule`, `BooleanDisappearingSeriesRule`, `IsHealthySeriesRule`, `InfoLabelValueRule`, `MetricChangeRule`, `SystemdInactiveUnitRule`.

**A min or max rule holds one bad sample for its expression's range window plus `from_`.** The query is a range query over `from_` seconds reduced with min/max, so with `min_over_time(x[1m])`, `from_=600` and `for_='1m'` one low sample fires an 11-minute alert. That is why `MetricMinThresholdRule` and `MetricMaxThresholdRule` default to `from_=60` (other classes keep 600: a 60s mean would be ten times more sensitive to one sample), and why their constructors emit `SingleSampleAlertWarning` when window + `from_` >= `for_`. A rule where one sample *is* the alert (an event counter, a restart detector) passes `allow_single_sample_alert=True`. `tests/test_rule_windows.py` checks every min/max rule the helper classes build.

### High-Level Monitoring Classes

These compose multiple rule groups and dashboards into full monitoring configurations:
- **`Hosts`** — host-level monitoring (systemd, filesystem, memory, swap, MySQL)
- **`MetaMonitoring`** — Prometheus/Alertmanager self-monitoring
- **`NutUps`** — NUT UPS device monitoring
- **`BaseStack`** — base cdktn stack initializing Grafana provider and Prometheus data source

### Runtime Dependency on Generated Code

Source files import from `imports.grafana.*` — these are cdktn-generated provider bindings created per-project by `cdktn get`. They only exist on `sys.path` when running from a consuming project. Tests mock these via `tests/conftest.py` using `sys.modules` patching.

### Dashboard Builder

`dashboard_builder.py` provides a Pythonic, type-safe way to build Grafana dashboards programmatically using dataclasses instead of raw JSON. Key classes: `Dashboard` (container with `datasource_uid`/`datasource_type`, configurable `dashboard_id`/`version`/`schema_version`), the panel types `TimeseriesPanel`, `HeatmapPanel`, `XYChartPanel` and `LogsPanel`, `Row` (collapsible sections), `Target` and `LokiTarget` (queries), `FieldConfig` (time series visualization settings), `GridPosition`, `ThresholdStep`, `Override`, `Annotation`. Factory functions `temperature_panel()`, `humidity_panel()`, `radon_panel()` create common Home Assistant sensor panels. The `Dashboard` propagates both its `datasource_uid` and its `datasource_type` to panels that don't specify one, filling only unset values. `Target.datasource_type` likewise defaults to `None` rather than `"prometheus"`, so a target deliberately set to `"prometheus"` stays Prometheus on a Loki panel while one that said nothing inherits the panel's type.

Three details are load-bearing and easy to undo by accident:

- **`Target.format` and `Panel.transformations` are omitted from the JSON when unset.** Emitting `"transformations": []` on every panel would change the JSON of every dashboard a consuming project builds, which buries the real diff when someone checks a library upgrade and forces the Terraform provider to re-send every dashboard — the operation that drops panel ids. Same reasoning for `format`.
- **`HeatmapPanel` sets `calculate: False`.** Its data arrives already bucketed from a histogram; re-bucketing it would be wrong. The value matches Grafana's own default but is stated anyway so it survives a UI round-trip.
- **`XYChartPanel` sets `mapping: "manual"`, and its point size lives in `fieldConfig`, not `options`.** Under Grafana's `"auto"` default the panel picks fields itself and the explicit x/y matchers are never consulted; a `pointSize` placed in `options` is silently ignored.

### Dashboard Bundling

`grafana_cdktf_helpers/dashboards/` contains 17 static JSON dashboard files loaded at runtime by `utils.load_dashboard()` with optional placeholder substitution.

## Releasing

Bump `version` in `pyproject.toml` and push/merge to `main`. The `.github/workflows/release.yml` workflow auto-creates a git tag and GitHub Release.
