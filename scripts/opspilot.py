"""Single-host OpsPilot supervisor. Run from the project virtual environment."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4
import sys
import time

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[1]
if __package__:
    from .opspilot_state import publish_state, read_state
else:
    sys.path.insert(0, str(ROOT / 'scripts'))
    from opspilot_state import publish_state, read_state

WEB = ROOT / 'front/agent_front'
MODE = os.getenv('OPSPILOT_MODE', 'standalone')
if MODE not in ('standalone', 'workbench'):
    raise ValueError('未知启动模式')
REMOTE = MODE == 'workbench'
DEFAULT = ROOT / ('tmp/opspilot-docpilot' if REMOTE else 'tmp/opspilot-v1')
HOME = Path(os.environ.get('OPSPILOT_HOME', DEFAULT)).resolve()
if REMOTE:
    if (ROOT/'tmp/opspilot-v1').resolve() in (HOME, *HOME.parents):
        raise ValueError('独立工作台不能使用常驻站点目录')
    if __package__:
        from . import opspilot_tunnel
    else:
        import opspilot_tunnel
    PROM = int(os.getenv('OPSPILOT_PROM_PORT', '19094'))
MANIFEST = HOME/'release.json'


def release():
    if not MANIFEST.exists():
        return HOME
    import re
    name=json.loads(MANIFEST.read_text())['active']
    if not re.fullmatch('[0-9a-f]{32}',name):
        raise ValueError('invalid release')
    return HOME/'releases'/name


# 有发布清单时，后端、前端和本机接收器使用同一份制品，工作区改动不会直接替换它们。
ACTIVE = release()
sys.path.insert(0,str(ACTIVE/'app' if MANIFEST.exists() else ROOT/'app'))
DIST = ACTIVE/'dist' if MANIFEST.exists() else WEB/'dist'
STATE = HOME / 'status.json'
STOP = HOME / 'stop'
PORT = int(os.environ.get('OPSPILOT_PORT',15175))
ADDR = os.environ.get('OPSPILOT_CONTROL_ADDR','127.0.0.1:18092')
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def write_state(**fields):
    publish_state(STATE, dict(pid=os.getpid(), web=PORT, control=ADDR, heartbeat=time.time(), **fields))


def state():
    try:
        data = read_state(STATE)
        return data if time.time()-data['heartbeat'] < 20 else {}
    except (FileNotFoundError,ValueError,KeyError):
        return {}


def serve():
    from fastapi.staticfiles import StaticFiles
    from config import AppSettings
    from config.incident import IncidentConfig
    from workflow.dependencies import get_workflow_service
    from workflow.service import WorkflowService
    import uvicorn
    AppSettings.model_config['env_file']=None
    import app_main
    config = IncidentConfig.from_file()
    factory = None
    if os.getenv('OPSPILOT_DRILL') == 'offline':
        from agents.simulation import ScriptedModel
        factory = lambda *_: ScriptedModel(None, deployments=REMOTE)
    elif os.getenv('OPSPILOT_DRILL') == 'live':
        from agents.models import build_roles
        from runtime.context import current
        def factory(key, model):
            ctx=current()
            if ctx is None or ctx.limits.model_calls>8 or ctx.limits.tool_calls>12:
                raise RuntimeError('missing rehearsal limits')
            # No second admission, even if the supervisor restarts the API.
            with (HOME/'live-admitted').open('x',encoding='ascii') as handle:
                handle.write(ctx.run_id)
            return build_roles(key,model,base_url=config.base_url,extra_body=config.extra_body)
    backend = WorkflowService('unused', config=config, incident_model_factory=factory)
    app_main.get_workflow_service = lambda: backend
    app = app_main.create_app(AppSettings(cors_allow_origins=f'http://127.0.0.1:{PORT}'))
    app.dependency_overrides[get_workflow_service] = lambda: backend

    @app.get('/readyz')
    def ready():
        from fastapi import HTTPException
        if not backend.queue or not backend.queue.thread.is_alive():
            raise HTTPException(503,'queue unavailable')
        with backend._store.pool.connection() as conn:
            conn.execute('SELECT 1')
        return {'status':'ready'}

    app.mount('/',StaticFiles(directory=DIST,html=True))
    server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=PORT,access_log=False))
    def watch_stop():
        while not STOP.exists():
            time.sleep(.25)
        server.should_exit=True
    Thread(target=watch_stop,daemon=True).start()
    server.run()


def child(name, command):
    log = HOME / (name+'.log')
    if log.exists() and log.stat().st_size > 2_000_000:
        os.replace(log, log.with_suffix('.previous.log'))
    # 每个子进程单独裁剪环境变量，避免把数据库或模型凭据传给 SSH 隧道和同步进程。
    env = os.environ.copy()
    if name != 'control':
        env.pop('OPSPILOT_REDIS_URL', None)
    if name == 'tunnel':
        keep = {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'USERPROFILE', 'HOME', 'USERNAME',
                'PROGRAMDATA', 'LOCALAPPDATA', 'APPDATA', 'HOMEDRIVE', 'HOMEPATH', 'COMSPEC'}
        env = {k:v for k,v in env.items() if k.upper() in keep}
    if name == 'relay':
        # 已发布的东京同步器只接受一条路由，不能向它暴露其他服务的登记和凭据。
        if env.get('OPSPILOT_TOKYO_ROUTES_FILE'):
            env['OPSPILOT_ROUTES_FILE'] = env['OPSPILOT_TOKYO_ROUTES_FILE']
        keep = {'OPSPILOT_HOME', 'OPSPILOT_ROUTES_FILE', 'OPSPILOT_CONTROL_ADDR',
                'OPSPILOT_TOKYO_SSH_CONFIG', 'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP',
                'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'USERNAME', 'LOCALAPPDATA', 'APPDATA',
                'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PYTHONUTF8', 'COMSPEC'}
        route, = json.loads(Path(env['OPSPILOT_ROUTES_FILE']).read_text(encoding='utf-8'))['routes']
        keep.add(route['prefix'] + 'ALERT_TOKEN')
        env = {k:v for k,v in env.items() if k.upper() in keep}
    if name == 'control':
        for key in ('POSTGRES_DSN','DASHSCOPE_API_KEY','MODEL_API_KEY','BOCHA_API_KEY'):
            env.pop(key, None)
    with log.open('ab') as out:
        return subprocess.Popen(command, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
            creationflags=FLAGS, env=env)


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def activate_release(active,previous):
    if state().get('status') in ('ready','degraded','starting'):
        raise RuntimeError('stop the current instance before changing release')
    tmp=HOME/'release.new'
    tmp.write_text(json.dumps(dict(active=active,previous=previous)),encoding='utf-8')
    os.replace(tmp,MANIFEST)


def package(exe):
    target=HOME/'releases'/uuid4().hex
    target.mkdir(parents=True)
    if not REMOTE:
        shutil.copy2(exe,target/'control.exe')
        shutil.copy2(ROOT/'scripts/sopilot_relay.py',target/'sopilot_relay.py')
        shutil.copy2(ROOT/'scripts/opspilot_state.py',target/'opspilot_state.py')
    shutil.copytree(WEB/'dist',target/'dist')
    shutil.copytree(ROOT/'fixtures/incident',target/'fixtures/incident')
    shutil.copytree(ROOT/'app',target/'app',ignore=shutil.ignore_patterns('__pycache__','*.pyc','data','.env*'))
    activate_release(target.name,ACTIVE.name if MANIFEST.exists() else None)


def build():
    HOME.mkdir(parents=True,exist_ok=True)
    subprocess.run(['npm.cmd' if os.name=='nt' else 'npm','run','build'],cwd=WEB,check=True)
    exe=HOME/'control.exe'
    if not REMOTE:
        subprocess.run(['go','-C','control','build','-o',str(exe),'.'],cwd=ROOT,check=True)
    package(exe)


def check_config():
    from dotenv import load_dotenv
    from providers.registry import ServiceRegistry
    from providers.operations import bridge_routes
    from workflow import queueing
    if not REMOTE:
        load_dotenv(ROOT/'.env',override=False)
    # The launcher stays in the checkout when a release is rolled back. V1.0
    # validates its own limits at startup and has no per-service queue cap.
    if hasattr(queueing, 'queue_limits'):
        queueing.queue_limits(queueing.configured_capacity())
    elif int(os.getenv('OPSPILOT_SERVICE_MAX_AUTO_PENDING', '0')):
        raise ValueError('active release does not support OPSPILOT_SERVICE_MAX_AUTO_PENDING')
    registry=ServiceRegistry.from_environment()
    routes=bridge_routes(registry)
    policies=queueing.load_policies(os.getenv('OPSPILOT_AUTOMATION_FILE'),registry)
    auth=json.loads(Path(os.environ['INCIDENT_AUTH_FILE']).read_text(encoding='utf-8'))
    operators={(p['tenant_id'],p['user_id']) for p in auth['principals'] if p.get('role')=='operator'}
    for _,row in routes:
        if (row['tenant_id'],row['owner']) not in operators:
            raise ValueError('route owner requires operator identity')
    if REMOTE:
        opspilot_tunnel.validate(registry, routes, ADDR, PROM)
        opspilot_tunnel.command(HOME, PORT, ADDR, PROM)
    else:
        subprocess.run([str(ACTIVE/'control.exe'),'--check-config'],timeout=8,check=True)
    print('Validated routes:',len(routes),'automation rules:',len(policies))


def supervise():
    import socket
    from dotenv import load_dotenv
    if not REMOTE:
        load_dotenv(ROOT/'.env',override=False)
    HOME.mkdir(parents=True,exist_ok=True)
    if state().get('status') in ('ready','starting','degraded'):
        print('already running',STATE)
        return
    host, control_port = ADDR.rsplit(':',1)
    if host != '127.0.0.1':
        raise ValueError('supervised listeners must use loopback')
    ports = [PORT, int(control_port)]
    if REMOTE:
        ports.append(PROM)
    for port in ports:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',port))
    databases = ['POSTGRES_DSN'] if REMOTE else ['POSTGRES_DSN','OPSPILOT_CONTROL_DSN']
    for name in [*databases,'INCIDENT_AUTH_FILE','INCIDENT_SERVICES_FILE']:
        if not os.getenv(name):
            raise ValueError('missing '+name)
    if not REMOTE and os.environ['OPSPILOT_BRIDGE_URL'] != f'http://127.0.0.1:{PORT}':
        raise ValueError('bridge must target the supervised workbench')
    check_config()
    if os.getenv('OPSPILOT_DB_CONTAINER'):
        subprocess.run(['docker','start',os.environ['OPSPILOT_DB_CONTAINER']],check=True)
    for name in databases:
        for attempt in range(20):
            try:
                with psycopg.connect(os.environ[name],connect_timeout=2) as db:
                    db.execute('SELECT 1')
                break
            except psycopg.OperationalError:
                if attempt == 19:
                    raise RuntimeError(name+' unavailable') from None
                time.sleep(1)
    os.environ.update(OPSPILOT_QUEUE='1',OPSPILOT_CONTROL_ADDR=ADDR,INCIDENT_LOG_DIR=str(HOME/'logs'))
    os.environ.setdefault('INCIDENT_CHECKPOINT_MODE','postgres_v1')
    exe = ACTIVE / 'control.exe'
    os.environ.setdefault('CONFIG_PATH',str((HOME if REMOTE else ROOT)/'config.json'))
    os.environ['PYTHONPATH']=os.pathsep.join([str(ROOT),os.getenv('PYTHONPATH','')])
    from runtime.version import implementation_version
    version = dict(go='remote' if REMOTE else hashlib.sha256(exe.read_bytes()).hexdigest()[:12],python=implementation_version()[:12],
                   web=hashlib.sha256((DIST/'index.html').read_bytes()).hexdigest()[:12])
    processes = {}
    # 两种部署都在本机运行工作台。独立工作台通过隧道访问云端 Go，无需再启动本机接收器。
    commands = {'web':[sys.executable,str(Path(__file__).resolve()),'serve']}
    if REMOTE:
        commands['tunnel'] = opspilot_tunnel.command(HOME, PORT, ADDR, PROM)
    else:
        commands['control'] = [str(exe)]
    retry_at = 0
    if os.getenv('OPSPILOT_TOKYO_SSH_CONFIG') and not os.getenv('OPSPILOT_DRILL'):
        commands['relay'] = [sys.executable, str(ACTIVE/'sopilot_relay.py')]
    restarts = dict.fromkeys(commands,0)
    relay_started = 0
    STOP.unlink(missing_ok=True)
    try:
        with httpx.Client(trust_env=False,timeout=2) as client:
            while not STOP.exists():
                missing = []
                for name, command in commands.items():
                    if os.getenv('OPSPILOT_DRILL')=='offline' and (HOME/('interrupt-'+name)).exists():
                        if name in processes:
                            stop_process(processes[name])
                        missing.append(name)
                        continue
                    if name not in processes or processes[name].poll() is not None:
                        if name == 'tunnel':
                            missing.append(name)
                            if time.monotonic() < retry_at:
                                continue
                            retry_at = time.monotonic() + 10
                        if name in processes:
                            restarts[name] += 1
                            if name != 'tunnel' and restarts[name] > 5:
                                raise RuntimeError(name+' restart limit reached')
                        if name == 'relay':
                            relay_started = time.time()
                        processes[name]=child(name,command)
                    if name == 'tunnel':
                        for label, url in [('control', 'http://'+ADDR+'/readyz'),
                                           ('prometheus', f'http://127.0.0.1:{PROM}/-/ready')]:
                            try:
                                if not client.get(url).is_success:
                                    missing.append(label)
                            except httpx.HTTPError:
                                missing.append(label)
                        continue
                    if name == 'relay':
                        try:
                            relay = read_state(HOME/'relay.json')
                            # Windows 虚拟环境启动器与解释器的 PID 可能不同。
                            # 用启动时间排除上一个同步进程留下的心跳。
                            if (relay['timestamp'] < relay_started or relay['state'] != 'ready'
                                    or not 0 <= time.time()-relay['timestamp'] <= 55):
                                missing.append(name)
                        except (ValueError, KeyError, OSError):
                            missing.append(name)
                        continue
                    url = f'http://127.0.0.1:{PORT}' if name=='web' else 'http://'+ADDR
                    try:
                        if not client.get(url+'/readyz').is_success:
                            missing.append(name)
                    except httpx.HTTPError:
                        missing.append(name)
                write_state(status='degraded' if missing else 'ready', unavailable=missing,versions=version,
                            processes={k:v.pid for k,v in processes.items()},restarts=restarts)
                time.sleep(1)
    finally:
        STOP.touch()
        for name,proc in reversed(list(processes.items())):
            if name in ('web','relay'):
                try:
                    proc.wait(timeout=25 if name=='web' else 40)
                except subprocess.TimeoutExpired:
                    pass
            stop_process(proc)
        write_state(status='stopped',versions=version)


def start_or_check(action, profile):
    run = supervise if action == 'up' else check_config
    os.environ.pop('OPSPILOT_TOKYO_ROUTES_FILE', None)
    # 已安装站点可就地启用。普通环境变量启动和演练目录保持原来的读取方式。
    if os.getenv('OPSPILOT_ROUTES_FILE'):
        base = Path(os.environ['OPSPILOT_ROUTES_FILE']).absolute().parent
        if base.parent == ROOT/'config':
            if profile is not None and profile.resolve() != base.resolve():
                raise ValueError('已安装站点不能使用其他目录的服务配置')
            if (base/'platform.json').exists():
                profile = base
    if profile is None:
        return run()
    if __package__:
        from . import opspilot_profiles
    else:
        import opspilot_profiles
    # 每次预检或启动使用独立目录。工作台重启子进程时仍读同一批文件。
    with TemporaryDirectory(prefix='opspilot-profile-', dir=HOME if HOME.is_dir() else None) as tmp:
        opspilot_profiles.configure(profile, Path(tmp), os.environ, MODE, ADDR, PROM if REMOTE else None)
        return run()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['up','down','status','build','serve','rollback','package','check'])
    parser.add_argument('--profile', type=Path, help='包含 platform.json 的本机站点目录')
    args=parser.parse_args()
    if args.profile and args.action not in ('check','up'):
        parser.error('--profile 仅适用于 check 和 up')
    if args.action=='serve':
        serve()
    elif args.action in ('check','up'):
        start_or_check(args.action, args.profile)
    elif args.action=='down':
        if state().get('status') in ('ready','degraded','starting'):
            STOP.touch()
            for _ in range(35):
                if state().get('status')=='stopped':
                    return
                time.sleep(1)
            raise SystemExit('shutdown not confirmed')
    elif args.action=='build':
        build()
    elif args.action=='package':
        package(HOME/'control.exe')
    elif args.action=='rollback':
        old=json.loads(MANIFEST.read_text()).get('previous')
        if not old or not (HOME/'releases'/old/('dist/index.html' if REMOTE else 'control.exe')).is_file():
            raise SystemExit('no previous release')
        activate_release(old,ACTIVE.name)
    else:
        print(json.dumps(state() or {'status':'not running'}))


if __name__=='__main__':
    main()
