"""兼容旧版运行手册，推荐使用 python -m benchmarks.events.upgrade。"""
from pathlib import Path
import runpy
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    runpy.run_module('benchmarks.events.upgrade', run_name='__main__')
