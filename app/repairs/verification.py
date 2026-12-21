"""使用当前数据核验已登记的故障症状指标，核验范围独立于原工单时间窗口。"""
from datetime import datetime, timezone
import math
import time
from providers.errors import ProviderError
from providers.http_client import request_json


def validate_checks(binding, target):
    checks = target.get('symptom_checks', [])
    if not isinstance(checks, list) or len(checks) > 4:
        raise ProviderError('SYMPTOM_CHECK_CONFIG_INVALID')
    definitions = binding.observations.get('metrics', {})
    seen = set()
    for check in checks:
        if not isinstance(check, dict) or set(check) - {'metric', 'operator', 'threshold', 'max_age_seconds'}:
            raise ProviderError('SYMPTOM_CHECK_CONFIG_INVALID')
        metric = check.get('metric')
        threshold, age = check.get('threshold'), check.get('max_age_seconds', 60)
        if (not isinstance(metric, str) or metric not in definitions or metric in seen
                or check.get('operator') not in {'lte', 'gte', 'eq'}
                or type(threshold) not in {int, float} or (type(threshold) is float and not math.isfinite(threshold))
                or type(age) is not int or not 5 <= age <= 300):
            raise ProviderError('SYMPTOM_CHECK_CONFIG_INVALID')
        seen.add(metric)
        if not isinstance(definitions[metric].get('freshness_query'), str) or not definitions[metric]['freshness_query']:
            raise ProviderError('SYMPTOM_FRESHNESS_QUERY_REQUIRED')
    if checks and not binding.observations.get('prometheus'):
        raise ProviderError('SYMPTOM_SOURCE_NOT_CONFIGURED')
    return [{**check, 'unit': definitions[check['metric']]['unit'],
             'max_age_seconds': check.get('max_age_seconds', 60)} for check in checks]


def _vector(response, error_code):
    data = response.get('data') if isinstance(response, dict) else None
    if (not isinstance(data, dict) or response.get('status') != 'success'
            or data.get('resultType') != 'vector' or not isinstance(data.get('result'), list)):
        raise ProviderError(error_code)
    return data['result']


def _point(row, error_code):
    # Never unpack arbitrary iterable values. A JSON object with two numeric
    # keys would otherwise be read as a timestamp and a metric.
    pair = row.get('value') if isinstance(row, dict) else None
    if (not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) not in (int, float)
            or type(pair[1]) not in (str, int, float)):
        raise ProviderError(error_code)
    try:
        stamp, value = map(float, pair)
    except (ValueError, OverflowError):
        raise ProviderError(error_code) from None
    if not math.isfinite(stamp) or not math.isfinite(value):
        raise ProviderError(error_code)
    return stamp, value


def stale_reason(item, timestamp):
    limit = item['max_age_seconds']
    if not -5 <= timestamp - datetime.fromisoformat(item['observed_at']).timestamp() <= limit:
        return 'SYMPTOM_SAMPLE_STALE'
    elapsed = timestamp - item['source_evaluated_at']
    if elapsed < -5 or item['source_age_seconds'] + max(0, elapsed) > limit:
        return 'SYMPTOM_SOURCE_STALE'
    return None


class SymptomVerifier:
    def __init__(self, *, transport=None):
        self.transport = transport

    def verify(self, binding, target, *, deadline=None):
        checks = validate_checks(binding, target)
        if not checks:
            return {'state': 'unknown', 'passed': False, 'checks': [], 'code': 'SYMPTOM_CHECK_REQUIRED'}
        source = binding.observations['prometheus']
        now = datetime.now(timezone.utc)
        observations = []
        for check in checks:
            if deadline is not None and time.monotonic() >= deadline:
                raise ProviderError('REPAIR_TIME_BUDGET_EXCEEDED')
            data = request_json(source['url'], 'GET', '/api/v1/query', params={
                'query': binding.observations['metrics'][check['metric']]['query'], 'time': now.timestamp()},
                authorization_env=source.get('authorization_env'), transport=self.transport)
            samples = _vector(data, 'SYMPTOM_RESPONSE_INVALID')
            observation = {**check, 'passed': False, 'evaluated_at': now.isoformat()}
            if len(samples) != 1:
                observation['code'] = 'SYMPTOM_SAMPLE_MISSING' if not samples else 'SYMPTOM_NOT_AGGREGATED'
            else:
                timestamp, value = _point(samples[0], 'SYMPTOM_RESPONSE_INVALID')
                try:
                    observed = datetime.fromtimestamp(timestamp, timezone.utc)
                except (ValueError, OverflowError, OSError):
                    raise ProviderError('SYMPTOM_RESPONSE_INVALID') from None
                observation.update(value=value, observed_at=observed.isoformat())
                if not now.timestamp() - check['max_age_seconds'] <= timestamp <= now.timestamp() + 5:
                    observation['code'] = 'SYMPTOM_SAMPLE_STALE'
                else:
                    observation['passed'] = {'lte': value <= check['threshold'], 'gte': value >= check['threshold'],
                                              'eq': value == check['threshold']}[check['operator']]
                    if deadline is not None and time.monotonic() >= deadline:
                        raise ProviderError('REPAIR_TIME_BUDGET_EXCEEDED')
                    freshness = request_json(source['url'], 'GET', '/api/v1/query', params={
                        'query': binding.observations['metrics'][check['metric']]['freshness_query'],
                        'time': now.timestamp()}, authorization_env=source.get('authorization_env'), transport=self.transport)
                    fresh_rows = _vector(freshness, 'SYMPTOM_FRESHNESS_INVALID')
                    if len(fresh_rows) != 1:
                        raise ProviderError('SYMPTOM_FRESHNESS_INVALID')
                    evaluated, age = _point(fresh_rows[0], 'SYMPTOM_FRESHNESS_INVALID')
                    observation['source_age_seconds'] = age
                    observation['source_evaluated_at'] = evaluated
                    if (not 0 <= age <= check['max_age_seconds']
                            or not now.timestamp() - check['max_age_seconds'] <= evaluated <= now.timestamp() + 5):
                        observation.update(passed=False, code='SYMPTOM_SOURCE_STALE')
            observations.append(observation)
        # Recheck the earliest samples after all queries. A slow later check
        # can consume the original sample's remaining freshness budget.
        finished = datetime.now(timezone.utc).timestamp()
        for item in observations:
            if 'code' in item:
                continue
            if reason := stale_reason(item, finished):
                item.update(passed=False, code=reason)
        # A failed recovery check can mean missing evidence. Only an observed
        # out-of-range value with all sources fresh can authorize a write.
        unknown = next((item['code'] for item in observations if 'code' in item), None)
        if unknown:
            return {'state': 'unknown', 'passed': False, 'checks': observations, 'code': unknown}
        passed = all(item['passed'] for item in observations)
        return {'state': 'healthy' if passed else 'abnormal', 'passed': passed, 'checks': observations}
