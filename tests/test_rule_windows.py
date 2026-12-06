"""
Tests for min/max rule windows: one bad sample must not fire a rule unless
the rule says it is meant to.

A min (``lt``) or max (``gt``) rule runs its expression as a range query
over ``from_`` seconds and reduces it with min/max, so one bad sample keeps
the condition true for the expression's own range window plus ``from_``.
When that is at least ``for_``, the rule fires on that one sample.
"""
import warnings
from typing import Any, Dict, Iterator, List
from unittest.mock import MagicMock

import pytest

from grafana_cdktf_helpers import alert_rule_helpers as arh
from grafana_cdktf_helpers.alert_rule_helpers import (
    MetricMaxThresholdRule,
    MetricMeanThresholdRule,
    MetricMinThresholdRule,
    SingleSampleAlertWarning,
    duration_seconds,
    max_range_window_seconds,
    single_sample_hold_seconds,
)
from grafana_cdktf_helpers.hosts import Hosts
from grafana_cdktf_helpers.metamonitoring import MetaMonitoring
from grafana_cdktf_helpers.nut import NutUps
from grafana_cdktf_helpers.unifi_helpers import (
    DeviceSubsystemRule, MissingClientRule,
)
from grafana_cdktf_helpers.zoneminder import ZoneMinder


@pytest.fixture
def stack() -> MagicMock:
    s = MagicMock()
    s.prom.uid = 'prom-uid'
    s.loki.uid = 'loki-uid'
    return s


@pytest.fixture(autouse=True)
def capture_rules() -> Iterator[None]:
    """Make the mocked RuleGroupRuleData / RelativeTimeRange constructors
    return their kwargs, so each RuleGroupRule call carries its queries and
    their ``from_``."""
    mocks = (
        arh.RuleGroupRule, arh.RuleGroupRuleData,
        arh.RuleGroupRuleDataRelativeTimeRange,
    )
    for m in mocks:
        m.reset_mock()
    arh.RuleGroupRuleData.side_effect = lambda **kw: kw
    arh.RuleGroupRuleDataRelativeTimeRange.side_effect = lambda **kw: kw
    yield
    for m in mocks:
        m.side_effect = None
        m.reset_mock()


def _rules() -> Dict[str, Dict[str, Any]]:
    """{rule name: {'for_', 'from_', 'expr', 'reducer', 'threshold', 'type',
    'annotations'}} for every rule built so far."""
    import json
    out: Dict[str, Dict[str, Any]] = {}
    for call in arh.RuleGroupRule.call_args_list:
        kw = call.kwargs
        data = {d['ref_id']: d for d in kw['data']}
        a = json.loads(data['A']['model'])
        b = json.loads(data['B']['model'])
        c = json.loads(data['C']['model'])
        evaluator = c['conditions'][0]['evaluator']
        out[kw['name']] = {
            'for_': kw['for_'],
            'from_': data['A']['relative_time_range']['from_'],
            'expr': a.get('expr'),
            'reducer': b.get('reducer'),
            'threshold': evaluator['params'][0],
            'type': evaluator['type'],
            'annotations': kw['annotations'],
            'no_data_state': kw['no_data_state'],
            'instant': bool(a.get('instant')),
        }
    return out


def _single_sample_warnings(record: List[warnings.WarningMessage]) -> List[str]:
    return [
        str(w.message) for w in record
        if issubclass(w.category, SingleSampleAlertWarning)
    ]


class TestDurationParsing:

    @pytest.mark.parametrize('text, seconds', [
        ('1s', 1), ('90s', 90), ('1m', 60), ('5m', 300), ('1h', 3600),
        ('1h30m', 5400), ('2d', 172800), ('500ms', 0),
    ])
    def test_duration_seconds(self, text: str, seconds: int) -> None:
        assert duration_seconds(text) == seconds

    @pytest.mark.parametrize('text', ['', '5', 'm', '5 m', '5mm', 'x5m'])
    def test_rejects_garbage(self, text: str) -> None:
        with pytest.raises(ValueError):
            duration_seconds(text)

    @pytest.mark.parametrize('expr, seconds', [
        ('up', 0),
        ('min_over_time(x[1m])', 60),
        ('max_over_time(x [5m])', 300),
        ('increase(a[15m]) / increase(b[1m])', 900),
        ('avg_over_time((x unless y)[1m:15s])', 60),
        ('max_over_time(x{a="[b]"}[2m])', 120),
        # Regex character classes made of duration letters/digits used to be
        # parsed as durations and crash the constructor.
        ('max_over_time(x{u=~"[sd].*"}[1m])', 60),
        ('x{id=~"[12]"}', 0),
        ("min_over_time(x{id=~'cam[12]'}[3m])", 180),
        ('max_over_time(x{a=~"[5m]"}[1m])', 60),
        ('rate(x[$__rate_interval])', 0),
        ('x[5]', 0),
        ('max_over_time(x[1h30m])', 5400),
        ('avg_over_time(x[90s:])', 90),
    ])
    def test_max_range_window(self, expr: str, seconds: int) -> None:
        assert max_range_window_seconds(expr) == seconds

    def test_hold_is_window_plus_from(self) -> None:
        assert single_sample_hold_seconds('min_over_time(x[1m])', 600) == 660


class TestMinMaxDefaults:

    def test_min_and_max_default_from_is_60(self, stack: MagicMock) -> None:
        MetricMinThresholdRule(
            stack, name='min', expr='min_over_time(x[1m])', threshold=1,
            annotations={}, for_='3m',
        ).rule
        MetricMaxThresholdRule(
            stack, name='max', expr='max_over_time(x[1m])', threshold=1,
            annotations={}, for_='3m',
        ).rule
        rules = _rules()
        assert rules['min']['from_'] == 60
        assert rules['max']['from_'] == 60

    def test_mean_default_from_is_unchanged(self, stack: MagicMock) -> None:
        # A 60s mean would be 10x more sensitive to one sample; only min and
        # max changed.
        MetricMeanThresholdRule(
            stack, name='mean', expr='avg_over_time(x[1m])', threshold=1,
            threshold_type='gt', annotations={},
        ).rule
        assert _rules()['mean']['from_'] == 600


class TestSingleSampleWarning:

    @pytest.mark.parametrize('cls, fn', [
        (MetricMinThresholdRule, 'min_over_time'),
        (MetricMaxThresholdRule, 'max_over_time'),
    ])
    def test_warns_when_one_sample_outlasts_for(
        self, stack: MagicMock, cls: type, fn: str,
    ) -> None:
        with pytest.warns(SingleSampleAlertWarning, match=r"'r'.*120s"):
            cls(
                stack, name='r', expr=f'{fn}(x[1m])', threshold=1,
                annotations={},
            )

    @pytest.mark.parametrize('cls, fn', [
        (MetricMinThresholdRule, 'min_over_time'),
        (MetricMaxThresholdRule, 'max_over_time'),
    ])
    def test_old_default_from_warns_even_with_longer_for(
        self, stack: MagicMock, cls: type, fn: str,
    ) -> None:
        # The production bug: [1m] + 600s held one sample for 11 minutes.
        with pytest.warns(SingleSampleAlertWarning, match='660s'):
            cls(
                stack, name='r', expr=f'{fn}(x[1m])', threshold=1,
                annotations={}, from_=600, for_='10m',
            )

    def test_hold_equal_to_for_warns(self, stack: MagicMock) -> None:
        with pytest.warns(SingleSampleAlertWarning):
            MetricMinThresholdRule(
                stack, name='r', expr='min_over_time(x[1m])', threshold=1,
                annotations={}, for_='2m',
            )

    def test_raw_gauge_counts_only_from(self, stack: MagicMock) -> None:
        with pytest.warns(SingleSampleAlertWarning):
            MetricMinThresholdRule(
                stack, name='r', expr='x', threshold=1, annotations={},
                skip_expr_checks=True,
            )
        with warnings.catch_warnings():
            warnings.simplefilter('error', SingleSampleAlertWarning)
            MetricMinThresholdRule(
                stack, name='r', expr='x', threshold=1, annotations={},
                skip_expr_checks=True, for_='2m',
            )

    @pytest.mark.parametrize('cls, fn', [
        (MetricMinThresholdRule, 'min_over_time'),
        (MetricMaxThresholdRule, 'max_over_time'),
    ])
    def test_no_warning_when_for_outlasts_hold(
        self, stack: MagicMock, cls: type, fn: str,
    ) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter('error', SingleSampleAlertWarning)
            cls(
                stack, name='r', expr=f'{fn}(x[1m])', threshold=1,
                annotations={}, for_='3m',
            )

    @pytest.mark.parametrize('cls, fn', [
        (MetricMinThresholdRule, 'min_over_time'),
        (MetricMaxThresholdRule, 'max_over_time'),
    ])
    def test_opt_out(self, stack: MagicMock, cls: type, fn: str) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter('error', SingleSampleAlertWarning)
            cls(
                stack, name='r', expr=f'{fn}(x[1m])', threshold=1,
                annotations={}, from_=600, allow_single_sample_alert=True,
            )

    def test_warning_is_not_an_exception_by_default(
        self, stack: MagicMock,
    ) -> None:
        with warnings.catch_warnings(record=True) as record:
            warnings.simplefilter('always')
            rule = MetricMinThresholdRule(
                stack, name='r', expr='min_over_time(x[1m])', threshold=1,
                annotations={},
            ).rule
        assert rule is not None
        assert len(_single_sample_warnings(record)) == 1


def _build_everything(stack: MagicMock) -> List[str]:
    """Build every helper class that makes min/max rules, with the options
    that add more of them, and return any single-sample warnings."""
    unifi = MagicMock()
    unifi.stack = stack
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter('always')
        NutUps(stack, upsname='ups', folder_id='f', folder_uid='fu',
               runtime_minutes=10)
        Hosts(stack, host_mem={'h': 1}, daily_timers={'h': ['t.timer']},
              host_fs_space={'h': {'/opt': 5}})
        MetaMonitoring(stack, monitoring_hostname='mon')
        ZoneMinder(stack, hostname='zm', folder_id='f', folder_uid='fu',
                   dashboard_uid='d', enable_audio_alerts=True,
                   enable_zmes_websocket_alerts=True)
        for subsystem, suffix in [('lan', 'adopted'), ('wan', 'gateways')]:
            DeviceSubsystemRule(unifi, subsystem, suffix, threshold=1).rule
        MissingClientRule(unifi, name='airsensor', mac='AA:BB').rule
    return _single_sample_warnings(record)


class TestHelperRules:

    def test_no_helper_rule_fires_on_an_unintended_single_sample(
        self, stack: MagicMock,
    ) -> None:
        assert _build_everything(stack) == []

    def test_every_min_max_helper_rule_holds_a_sample_for_less_than_for(
        self, stack: MagicMock,
    ) -> None:
        _build_everything(stack)
        deliberate = {
            # Event rules: one occurrence is the alert.
            'Prometheus Failed Reloads [TF]',
            'Prometheus WAL Corruptions [TF]',
            'Alertmanager Failed Notifications [TF]',
            'Alertmanager Invalid Alerts [TF]',
            # Restart detectors: uptime < 360s is itself the event.
            'ZM Monitor ZMC Uptime', 'ZM Monitor Startup Time',
            # Max mode is documented as alerting on one slow response.
            'ZMES Websocket Response Time',
        }
        checked = 0
        for name, r in _rules().items():
            if r['reducer'] not in ('min', 'max') or name in deliberate:
                continue
            if r['instant']:
                # One evaluation of the latest value: from_ holds nothing.
                continue
            hold = single_sample_hold_seconds(r['expr'], r['from_'])
            assert hold < duration_seconds(r['for_']), name
            checked += 1
        assert checked >= 20

    def test_nut_rules(self, stack: MagicMock) -> None:
        NutUps(stack, upsname='ups', folder_id='f', folder_uid='fu',
               runtime_minutes=10)
        rules = _rules()
        names = [
            'Load', 'Battery Voltage Low', 'Battery Voltage High',
            'Input Voltage Low', 'Input Voltage High', 'Output Voltage Low',
            'Output Voltage High',
        ]
        for n in names:
            r = rules[f'ups {n} [TF]']
            assert (r['from_'], r['for_']) == (60, '3m'), n
        # The mean rules are untouched.
        assert rules['ups Battery Charge [TF]']['from_'] == 600
        assert rules['ups Battery Charge [TF]']['for_'] == '1m'

    def test_unifi_site_rules(self, stack: MagicMock) -> None:
        unifi = MagicMock()
        unifi.stack = stack
        DeviceSubsystemRule(unifi, 'wlan', 'aps', threshold=1).rule
        r = _rules()['UniFi Site WLAN aps [TF]']
        assert (r['from_'], r['for_']) == (60, '3m')

    def test_unifi_missing_client_description_matches_window(
        self, stack: MagicMock,
    ) -> None:
        unifi = MagicMock()
        unifi.stack = stack
        MissingClientRule(unifi, name='airsensor', mac='AA:BB').rule
        r = _rules()['UniFi Client airsensor Missing [TF]']
        assert (r['from_'], r['for_']) == (3600, '20m')
        desc = r['annotations']['description']
        assert 'no packets in the last 60 minutes' in desc
        assert '10 minutes' not in desc

    def test_metamonitoring_rules(self, stack: MagicMock) -> None:
        MetaMonitoring(stack, monitoring_hostname='mon')
        rules = _rules()
        r = rules['Prometheus Is Down [TF]']
        assert (r['from_'], r['for_']) == (60, '3m')
        for name in (
            'Prometheus Failed Reloads [TF]', 'Prometheus WAL Corruptions [TF]',
            'Alertmanager Failed Notifications [TF]',
            'Alertmanager Invalid Alerts [TF]',
        ):
            assert rules[name]['from_'] == 600, name

    def test_alertmanager_no_instances_can_fire(self, stack: MagicMock) -> None:
        # It was `count(...) lt 0`, which no count can satisfy.
        MetaMonitoring(stack, monitoring_hostname='mon')
        r = _rules()['Alertmanager No Instances [TF]']
        assert r['expr'] == 'count(alertmanager_build_info) or vector(0)'
        assert (r['reducer'], r['type'], r['threshold']) == ('min', 'lt', 1)
        assert r['no_data_state'] == 'NoData'
        assert single_sample_hold_seconds(r['expr'], r['from_']) < \
            duration_seconds(r['for_'])

    def test_hosts_rules(self, stack: MagicMock) -> None:
        Hosts(stack, host_mem={'h': 1}, host_fs_space={'h': {'/opt': 5}})
        rules = _rules()
        for name in (
            'Filesystem Free Space [TF]', 'Filesystem Free Inodes [TF]',
            'h /opt Filesystem Free Space [TF]',
        ):
            assert (rules[name]['from_'], rules[name]['for_']) == (60, '5m')
        r = rules['MySQL InnoDB Row Lock Current Waits [TF]']
        assert '[1m]' in r['expr']
        assert (r['from_'], r['for_']) == (60, '5m')
        r = rules['MySQL InnoDB Row Lock Time [TF]']
        assert r['expr'] == \
            'increase(mysql_global_status_innodb_row_lock_time [1m])'
        assert r['threshold'] == 60000
        assert (r['from_'], r['for_']) == (60, '5m')


class TestZoneMinderRules:

    def _zm(self, stack: MagicMock, **kwargs: Any) -> Dict[str, Dict[str, Any]]:
        ZoneMinder(stack, hostname='zm', folder_id='f', folder_uid='fu',
                   dashboard_uid='d', **kwargs)
        return _rules()

    def test_restart_rule_names_match_their_metrics(
        self, stack: MagicMock,
    ) -> None:
        rules = self._zm(stack)
        zmc = rules['ZM Monitor ZMC Uptime']
        assert 'zm_monitor_zmc_uptime_seconds' in zmc['expr']
        assert 'ZMC uptime' in zmc['annotations']['description']
        start = rules['ZM Monitor Startup Time']
        assert 'zm_monitor_mmap_startup_time_age_seconds' in start['expr']
        assert 'startup time' in start['annotations']['description']
        # Deliberately sticky: unchanged window and pending time.
        for r in (zmc, start):
            assert (r['from_'], r['for_'], r['threshold']) == (300, '1m', 360)

    def test_min_health_rules(self, stack: MagicMock) -> None:
        rules = self._zm(stack, enable_audio_alerts=True)
        for name in (
            'ZM Monitor Image Size', 'ZM Monitor Audio Channels',
            'ZM Monitor Audio Frequency',
        ):
            assert (rules[name]['from_'], rules[name]['for_']) == (60, '3m')

    @pytest.mark.parametrize('name, metric', [
        ('ZM Monitor Capture FPS', 'zm_monitor_capture_fps'),
        ('ZM Monitor Last Read Time',
         'zm_monitor_mmap_last_read_time_age_seconds'),
        ('ZM Monitor Last Write Time',
         'zm_monitor_mmap_last_write_time_age_seconds'),
    ])
    def test_capture_startup_samples_are_skipped(
        self, stack: MagicMock, name: str, metric: str,
    ) -> None:
        # One epoch-zero read/write time or 0 fps sample right after a
        # capture (re)start used to fire these through the 5-minute mean.
        r = self._zm(stack, ignore_monitor_names=['a'])[name]
        skipped = (
            f'avg_over_time(({metric}{{name!~"a"}} unless on(instance, id)'
            ' (zm_monitor_mmap_startup_time_age_seconds{name!~"a"} < 60))'
            '[1m:15s])'
        )
        assert skipped in r['expr']
        # Still a 5-minute mean, still alerting on a camera that is stalled.
        assert (r['reducer'], r['from_']) == ('mean', 300)

    def test_heartbeat_age_is_not_skipped(self, stack: MagicMock) -> None:
        r = self._zm(stack)['ZM Monitor Heartbeat Age']
        assert 'startup_time' not in r['expr']
