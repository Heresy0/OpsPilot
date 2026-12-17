"""Read Tokyo Alertmanager over loopback SSH forwards. Only send to the local receiver."""
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess as sp
import time

import httpx

PROM = 'http://127.0.0.1:19090'
AM = 'http://127.0.0.1:19093'
LOKI = 'http://127.0.0.1:13100'
JOBS = {'tokyo-api', 'tokyo-index-worker', 'tokyo-vector-worker', 'tokyo-alertmanager', 'tokyo-alert-webhook'}
NETWORKS = (('tokyo-alert-evaluator-prometheus-1', 'enterprise-cloud-lab_default'),
            ('tokyo-alerting-alertmanager-1', 'tokyo-alerting_alerting'))
FLAGS = getattr(sp, 'CREATE_NO_WINDOW', 0)


def save(path, value):
    new = path.with_suffix('.new')
    new.write_text(json.dumps(value, indent=2), encoding='utf-8')
    os.replace(new, path)


def timestamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError('timezone missing')
    return dt.timestamp()


def tunnel(config):
    ssh = ['ssh.exe', '-F', config, '-T', '-n', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'UpdateHostKeys=no', '-o', 'AddKeysToAgent=no', '-o', 'PermitLocalCommand=no',
           '-o', 'RemoteCommand=none', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=15',
           '-o', 'ServerAliveCountMax=3', '-o', 'ExitOnForwardFailure=yes']
    host = 'migration-tokyo'
    def read(args):
        return sp.check_output(ssh + args, timeout=20, text=True, creationflags=FLAGS).splitlines()
    if any(line.startswith(('localforward ', 'remoteforward ', 'dynamicforward ')) for line in read(['-G', host])):
        raise ValueError('unexpected SSH forward')
    command = 'docker inspect --type container --format "{{json .NetworkSettings.Networks}}" ' + ' '.join(
        name for name, _ in NETWORKS)
    rows = read([host, command])
    addresses = [ipaddress.IPv4Address(json.loads(row)[net]['IPAddress'])
                 for row, (_, net) in zip(rows, NETWORKS, strict=True)]
    if not all(ip in ipaddress.IPv4Network('172.16.0.0/12') for ip in addresses):
        raise ValueError('unexpected Docker addresses')
    return sp.Popen(ssh + ['-N', '-L', f'127.0.0.1:19090:{addresses[0]}:9090',
                           '-L', f'127.0.0.1:19093:{addresses[1]}:9093',
                           '-L', '127.0.0.1:13100:127.0.0.1:3100', host], creationflags=FLAGS)


def selected(alerts, route):
    """Preserve the original AM fingerprint and start timestamp. Never copy arbitrary annotations."""
    if not isinstance(alerts, list):
        raise ValueError('invalid Alertmanager snapshot')
    seen, firing = set(), {}
    for raw in alerts:
        labels = raw['labels']
        name = labels.get('alertname')
        if name not in route['rules'] or labels.get('environment') != 'tokyo':
            continue
        if labels.get('job') and labels['job'] not in JOBS:
            continue
        if labels.get('service') and labels['service'] not in {'sopilot-tokyo', 'routed-index-worker'}:
            continue
        fingerprint, start = raw['fingerprint'], raw['startsAt']
        if not re.fullmatch('[0-9a-fA-F]{16}', fingerprint) or timestamp(start) > time.time() + 60:
            raise ValueError('invalid alert identity')
        key = fingerprint + '/' + start
        seen.add(key)
        if raw['status']['state'] == 'active':
            firing[key] = dict(status='firing', fingerprint=fingerprint, startsAt=start,
                               labels=dict(alertname=name, environment='tokyo', service=route['label_service'],
                                           severity=labels.get('severity', 'unknown')))
    return seen, firing


def sync(path, alerts, rules, route, deliver, now):
    rows = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    seen, active = selected(alerts, route)
    for key, alert in active.items():
        rows.setdefault(key, {'alert': alert, 'sent': False})
    save(path, rows)  # Replay pending sends with the same identity after any local interruption.
    for key, row in list(rows.items()):
        alert = row['alert']
        if not row['sent']:
            deliver(alert)
            row['sent'] = True
            save(path, rows)
        rule = rules.get(alert['labels']['alertname'])
        if key in seen or not rule or rule.get('health') != 'ok' or rule.get('state') != 'inactive':
            row.pop('clear_since', None)
            continue
        evaluated = timestamp(rule['lastEvaluation'])
        if not (0 <= now - evaluated <= 120 and evaluated > timestamp(alert['startsAt'])):
            row.pop('clear_since', None)
            continue
        # AM's active list alone cannot establish recovery. Require two fresh, distinct
        # healthy rule evaluations and use the observation time, never the expiry estimate.
        if evaluated <= row.setdefault('clear_since', now):
            continue
        deliver(dict(alert, status='resolved', endsAt=datetime.fromtimestamp(now, timezone.utc).isoformat()))
        del rows[key]
        save(path, rows)
    save(path, rows)
    return {'active': len(active), 'tracked': len(rows), 'received': len(alerts)}


def main():
    home = Path(os.environ['OPSPILOT_HOME'])
    stop = home / 'stop'
    status = home / 'relay.json'
    route, = json.loads(Path(os.environ['OPSPILOT_ROUTES_FILE']).read_text(encoding='utf-8'))['routes']
    if (route['service'], route['environment'], route['label_environment']) != ('sopilot-tokyo', 'production', 'tokyo'):
        raise ValueError('wrong relay scope')
    receiver = 'http://' + os.environ['OPSPILOT_CONTROL_ADDR'] + '/api/v1/webhooks/alertmanager'
    token = os.environ[route['prefix'] + 'ALERT_TOKEN']
    process, errors, last_success = None, 0, None

    def heartbeat(**state):
        save(status, dict(pid=os.getpid(), timestamp=time.time(), last_success=last_success, **state))

    def wait(seconds):
        for _ in range(seconds * 2):
            if stop.exists():
                break
            time.sleep(.5)

    def close_tunnel():
        if process and process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    with httpx.Client(trust_env=False, timeout=6, follow_redirects=False) as client:
        def deliver(alert):
            result = client.post(receiver, headers={'Authorization': 'Bearer ' + token},
                                 json={'alerts': [alert]}).raise_for_status().json()
            if result.get('accepted') != 1:
                raise ValueError('alert was not accepted')

        try:
            while not stop.exists():
                stage = 'ssh'
                try:
                    if process is None or process.poll() is not None:
                        heartbeat(state='connecting')
                        process = tunnel(os.environ['OPSPILOT_TOKYO_SSH_CONFIG'])
                        wait(3)
                    if stop.exists():
                        break
                    if process.poll() is not None:
                        raise ConnectionError('tunnel stopped')
                    stage = 'alertmanager'
                    alerts = client.get(AM + '/api/v2/alerts').raise_for_status().json()
                    stage = 'prometheus'
                    response = client.get(PROM + '/api/v1/rules', params={'type': 'alert'}).raise_for_status().json()
                    if response.get('status') != 'success':
                        raise ValueError('rule query failed')
                    rules = {r['name']: r for group in response['data']['groups'] for r in group['rules']
                             if r['name'] in route['rules']}
                    stage = 'delivery'
                    result = sync(home/'relay-pending.json', alerts, rules, route, deliver, time.time())
                    last_success = time.time()
                    stage = 'loki'
                    loki = client.get(LOKI + '/ready').is_success
                    ok = sum(r['health'] == 'ok' for r in rules.values())
                    heartbeat(state='ready' if loki and ok == len(route['rules']) else 'degraded',
                              ssh_pid=process.pid, healthy_rules=ok, configured=len(route['rules']), loki=loki, **result)
                    errors = 0
                except (OSError, sp.SubprocessError, httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                    errors += 1
                    heartbeat(state='degraded', failed_stage=stage, error=type(exc).__name__, failures=errors)
                    if stage != 'delivery' and errors % 3 == 0:
                        close_tunnel()
                wait(15 if errors < 4 else 30)
        finally:
            close_tunnel()
            heartbeat(state='stopped')


if __name__ == '__main__':
    main()
