"""在仓库中直接启动可选的 MCP 标准输入输出服务。"""
from pathlib import Path
import sys


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'app'))
    from incident_mcp.server import main
    raise SystemExit(main())
