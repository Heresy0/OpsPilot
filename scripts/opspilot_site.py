"""Start a provisioned, loopback-only Windows installation without secrets on command lines."""
import json
import os
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / 'tmp' / 'opspilot-v1'


def environment():
    site = json.loads((HOME/'site.json').read_text(encoding='utf-8'))
    if not all(isinstance(site[k], str) and site[k] for k in ('workbench_dsn', 'control_dsn', 'ssh_config')):
        raise ValueError('incomplete local deployment')
    keys = {'ALERT_TOKEN', 'BRIDGE_TOKEN', 'ALERT_READ_TOKEN', 'DEPLOYMENT_READ_TOKEN',
            'DEPLOYMENT_TOKEN', 'RETRY_TOKEN'}
    if set(site['tokens']) != keys:
        raise ValueError('missing route credentials')
    for key in list(os.environ):
        if key.startswith(('OPSPILOT_', 'PGSERVICE', 'PGHOST', 'PGPORT', 'PGUSER')):
            os.environ.pop(key)
    os.environ.update({'SOPILOT_'+k: v for k,v in site['tokens'].items()})
    os.environ.update(
        POSTGRES_DSN=site['workbench_dsn'], OPSPILOT_CONTROL_DSN=site['control_dsn'],
        INCIDENT_SERVICES_FILE=str(HOME/'services.json'), INCIDENT_AUTH_FILE=str(ROOT/'.auth.local.json'),
        OPSPILOT_ROUTES_FILE=str(HOME/'routes.json'), OPSPILOT_AUTOMATION_FILE='', OPSPILOT_DRILL='',
        OPSPILOT_HOME=str(HOME), OPSPILOT_PORT='5174', OPSPILOT_CONTROL_ADDR='127.0.0.1:8091',
        OPSPILOT_BRIDGE_URL='http://127.0.0.1:5174', OPSPILOT_DB_CONTAINER='it-incident-local-postgres-1',
        OPSPILOT_TOKYO_SSH_CONFIG=site['ssh_config'], INCIDENT_WORKER_RULE='',
        INCIDENT_CHECKPOINT_MODE='postgres_v1', INCIDENT_MAX_CONCURRENCY='2',
        OPSPILOT_SERVICE_CONCURRENCY='1', OPSPILOT_MAX_PENDING='100', PYTHONUTF8='1')


if __name__ == '__main__':
    environment()
    if sys.argv[1:] == ['status']:
        for file in ('status.json', 'relay.json'):
            path = HOME / file
            if path.exists():
                import time
                state = json.loads(path.read_text(encoding='utf-8'))
                age = time.time() - state.get('timestamp', state.get('heartbeat', 0))
                print(file, 'stale' if age > (55 if file == 'relay.json' else 20) else 'current', state)
            else:
                print(file, 'not started')
    else:
        runpy.run_path(str(ROOT/'scripts'/'opspilot.py'), run_name='__main__')
