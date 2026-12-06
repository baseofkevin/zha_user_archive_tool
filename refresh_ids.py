#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容壳（v1 → v2）：等价于 `zhihu_archive.py crawl --force`。

保留原因：旧的定时任务 / 笔记里可能有 `python refresh_ids.py` 这种调用。
新流程不再需要单独的「强制重枚举」步骤，`update` 内部已经这么做。

用法（在归档项目目录下）：
    python refresh_ids.py [--keep]      # --keep 已废弃，保留只是为了不报错
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENTRY = os.path.join(HERE, "zhihu_archive.py")
PY = os.path.join(HERE, ".venv", "bin", "python")
if not os.path.exists(PY):
    PY = sys.executable   # 没建 .venv 时退回当前解释器


def main():
    rest = [a for a in sys.argv[1:] if a != "--keep"]
    # 用 -p 显式传当前目录，避免 cwd 变化时找不到项目
    cmd = [PY, ENTRY, "crawl", "--force", "-p", os.getcwd(), *rest]
    print("[refresh_ids] 已并入 v2 CLI：crawl --force", flush=True)
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
