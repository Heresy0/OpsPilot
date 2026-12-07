"""计算当前应用源码的指纹，范围限定在 app 下的 Python 文件。"""
import hashlib
from pathlib import Path


def implementation_version():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*.py')):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]
