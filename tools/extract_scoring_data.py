"""命令行入口：从当前游戏归档提取体重与评分范围。"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cotw.fur_data import FurExtractionError
from cotw.scoring_data import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FurExtractionError as exc:
        print(f"提取失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
