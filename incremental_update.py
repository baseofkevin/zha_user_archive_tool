#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容壳（v1 → v2）：`--diff` → `diff`，`--check` → `verify`，其余 → `update`。

保留原因：旧的定时任务 / 笔记里可能有这种调用。新流程直接用 `zhihu_archive.py`。

用法（在归档项目目录下）：
    python incremental_update.py            # = zhihu_archive.py update
    python incremental_update.py --diff     # = zhihu_archive.py diff（不动库）
    python incremental_update.py --check    # = zhihu_archive.py verify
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
    argv = sys.argv[1:]
    flags = set(argv)
    # 映射用的开关不往下传，其余参数（-t / -p / -k / --dry-run）原样透传
    rest = [a for a in argv if a not in ("--diff", "--check", "--verify")]
    if "--check" in flags or "--verify" in flags:
        cmd = [PY, ENTRY, "verify"] + rest
    elif "--diff" in flags:
        cmd = [PY, ENTRY, "diff"] + rest
    else:
        cmd = [PY, ENTRY, "update"] + rest
    if "-p" not in rest and "--project" not in rest:
        cmd += ["-p", os.getcwd()]
    print(f"[incremental_update] 转发到 CLI：{' '.join(cmd[2:])}", flush=True)
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
