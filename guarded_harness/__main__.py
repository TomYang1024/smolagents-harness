"""让 python -m guarded_harness 与 harness 命令使用同一入口和退出码。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
