"""OpsPilot V1.2 隔离演练。只用随机回环端口、独立临时数据库和离线模型。"""
import argparse
from contextlib import ExitStack
from datetime import datetime
import os
from pathlib import Path
import secrets
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.rehearse_v1 import save
from benchmarks.events.lab import Suite, manifest, stamp
from benchmarks.events.performance import performance

MATRIX = tuple(f'T{n:02}' for n in range(1, 13))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=['smoke', 'functional', 'performance', 'all', *MATRIX], default='smoke')
    parser.add_argument('--seed', type=int, choices=[42], default=42)
    parser.add_argument('--pg-bin', type=Path, help='本机 PostgreSQL 工具目录，仅用于新建一次性数据库集群')
    parser.add_argument('--redis-server', type=Path, help='配合 --pg-bin 为 T09 启动一次性 redis-server')
    parser.add_argument('--profile', choices=['all', 'burst', 'steady', 'fair'], default='all')
    parser.add_argument('--rounds', type=int, choices=[1, 2, 3], default=3, help='性能对照轮数，正式验收固定 3 轮')
    return parser.parse_args(argv)


def main():
    args = parse_args()
    os.environ.update(GOMAXPROCS='4', PYTHONDONTWRITEBYTECODE='1')
    scenarios = MATRIX if args.scenario in ('all', 'functional') else (
        () if args.scenario == 'performance' else (args.scenario,))
    measure = args.scenario in ('performance', 'all')
    out = ROOT/'output'/('opspilot-v12-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3))
    out.mkdir(parents=True)
    print(out, flush=True)
    source = manifest()
    save(out/'manifest.json', source)
    summary = dict(started=stamp(), scenario=args.scenario, seed=args.seed, head=source['head'],
                   baseline=source['baseline'], source_sha256=source['source_sha256'], checks={}, outcome='incomplete')
    save(out/'summary.json', summary)
    try:
        with ExitStack() as stack:
            suite = Suite(stack, out, args, measure or any(k in scenarios for k in ('T01', 'T03', 'T12')))
            if scenarios:
                from benchmarks.events.scenarios import run
                for key in scenarios:
                    print(stamp(), 'start', key, flush=True)
                    with suite.server(cache=key == 'T09'):
                        report = run(suite, key)
                    summary['checks'][key] = report
                    save(out/'summary.json', summary)
                    print(key, report.get('outcome'), flush=True)
            if measure:
                with suite.server():
                    summary['performance'] = performance(suite)
        summary['outcome'] = summary.get('performance', {}).get('outcome', 'passed')
        if any(row.get('outcome') != 'passed' for row in summary['checks'].values()):
            summary['outcome'] = 'failed'
    except Exception as exc:
        summary.update(outcome='failed', error=type(exc).__name__)
        raise
    finally:
        summary['finished'] = stamp()
        save(out/'summary.json', summary)
    print(summary['outcome'], flush=True)
    return 0 if summary['outcome'] == 'passed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
