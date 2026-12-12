#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""zhihu-user-archive 核心层。

职责四件事：
  1. 定位归档项目 —— 项目根 / token / cookie / archive.db
  2. SQLite schema 与读写辅助 —— 全部内容落库，不产出 md 目录树
  3. 知乎 API 会话 —— www 与 api 双通道轮换 + 指数退避 + 自适应限速
  4. 统一日志与错误码 —— 供 CLI 直接映射退出码

设计约束（踩坑沉淀，勿改）：
  - token 绝不硬编码，从 -t / .secrets/token.txt / 库内 meta / 目录名 `zhihu-<token>` 依次解析
  - Cookie 是登录态，单独放 .secrets/cookie.txt，不进库（避免库被分享时泄露）
  - `_raw/` 只作为**旧项目导入的输入**，新流程所有中间态都在库里（断点续传靠 content_raw 是否为空）
  - 图片以 BLOB + sha1 去重存库；正文 md 里的图片引用写成 `zhimg:<sha1>.<ext>`，不落磁盘
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import random
import re
import sqlite3
import sys
import time

TOOL_VERSION = "3.6.0"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

HOSTS = ["https://www.zhihu.com/api/v4", "https://api.zhihu.com"]

# 项目根：脚本平铺在仓库根，所以就是本文件所在目录
TOOL_ROOT = os.path.dirname(os.path.abspath(__file__))
# 项目自带虚拟环境（setup.sh 创建）；不依赖任何外部 python 环境
LOCAL_VENV_PY = os.path.join(TOOL_ROOT, ".venv", "bin", "python")

# 三种内容：库里存单数 kind，旧项目目录/文件名用复数
KINDS = ["answer", "article", "pin"]
KIND_CN = {"answer": "回答", "article": "文章", "pin": "想法"}
LEGACY_DIR = {"answer": "answers", "article": "articles", "pin": "pins"}
OUT_DIR = {"answer": "answers", "article": "posts", "pin": "pins"}  # 旧 md 输出目录名

DB_NAME = "archive.db"
DATA_DIR = os.path.join(TOOL_ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, DB_NAME)   # 一个库装所有账号
COOKIE_REL = os.path.join(".secrets", "cookie.txt")
TOKEN_REL = os.path.join(".secrets", "token.txt")

# 兜底 cookie 位置（历史项目共用一份登录态）
COOKIE_FALLBACK = [
    os.path.expanduser("~/MyData/知乎爬取牛人文章/.secrets/cookie.txt"),
]


# ---------------------------------------------------------------- 错误与日志

class ZhaError(Exception):
    """业务错误，code 直接作为进程退出码。"""
    code = 1


class AuthError(ZhaError):
    """登录态失效（602 / 40362），需要用户重新扫码。"""
    code = 2


class VerifyError(ZhaError):
    """校验未通过。"""
    code = 3


class UsageError(ZhaError):
    """参数/环境问题。"""
    code = 4


def log(*a):
    print(*a, flush=True)


def now():
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


# ---------------------------------------------------------------- 运行时自检

def _alt_python():
    """优先项目自带 .venv，其次环境变量 ZHA_PYTHON 指定的解释器。"""
    if os.path.exists(LOCAL_VENV_PY):
        return LOCAL_VENV_PY
    return os.environ.get("ZHA_PYTHON") or None


def ensure_runtime():
    """缺依赖时自动切到项目 .venv 解释器重启自身，避免用户踩 import 错误。"""
    try:
        import requests  # noqa: F401
        import bs4  # noqa: F401
        from markdownify import markdownify  # noqa: F401
        import lxml  # noqa: F401
        return
    except Exception as e:  # pragma: no cover
        alt = _alt_python()
        same = bool(alt) and os.path.realpath(alt) == os.path.realpath(sys.executable)
        if alt and not same and os.environ.get("ZHA_REEXEC") != "1":
            os.environ["ZHA_REEXEC"] = "1"
            os.execv(alt, [alt, os.path.abspath(sys.argv[0]), *sys.argv[1:]])
        raise UsageError(
            f"缺少依赖：{e}\n"
            f"先建运行环境（只需一次）：bash {os.path.join(TOOL_ROOT, 'setup.sh')}\n"
            f"或装进你当前的 python：pip install -r {os.path.join(TOOL_ROOT, 'requirements.txt')}")


# ---------------------------------------------------------------- 项目定位

def guess_token_from_dir(path):
    """从目录名 `zhihu-31-84-60-18-88` / `zhihu-zhip5msyx` 提取 token。"""
    base = os.path.basename(os.path.abspath(path).rstrip("/"))
    m = re.match(r"^zhihu-(.+)$", base)
    return m.group(1) if m else None


def find_root(start=None):
    """从 start（默认 cwd）向上最多 8 层，找含 archive.db / _raw / .secrets 的目录。"""
    d = os.path.abspath(start or os.getcwd())
    for _ in range(8):
        if any(os.path.exists(os.path.join(d, x)) for x in (DB_NAME, "_raw", ".secrets")):
            return d
        nd = os.path.dirname(d)
        if nd == d:
            break
        d = nd
    return None


class Project:
    """归档项目：根目录 + token + cookie + 数据库连接。"""

    def __init__(self, root, token, cookie, db_path=None):
        self.root = os.path.abspath(root)
        self.token = token
        self.cookie = cookie
        self.db_path = db_path or DB_PATH   # 默认工具自带的 data/archive.db
        self.create_db = False   # init / import 时才允许建库，避免路径写错静默建空库
        self._con = None

    # -- 连接
    @property
    def db(self):
        if self._con is None:
            self._con = connect(self.db_path, create=self.create_db)
        return self._con

    def close(self):
        if self._con is not None:
            self._con.close()
            self._con = None

    # -- 便捷
    def rel(self, p):
        return os.path.relpath(p, self.root)

    def cookie_path(self):
        return os.path.join(self.root, COOKIE_REL)

    def save_cookie(self, cookie):
        os.makedirs(os.path.join(self.root, ".secrets"), exist_ok=True)
        p = self.cookie_path()
        with open(p, "w", encoding="utf-8") as f:
            f.write(cookie.strip() + "\n")
        os.chmod(p, 0o600)
        self.cookie = cookie.strip()

    def save_token(self, token):
        os.makedirs(os.path.join(self.root, ".secrets"), exist_ok=True)
        with open(os.path.join(self.root, TOKEN_REL), "w", encoding="utf-8") as f:
            f.write(token.strip() + "\n")

    def member_url(self):
        return f"https://www.zhihu.com/people/{self.token}"

    def __repr__(self):
        return f"<Project {self.root} token={self.token}>"


def read_cookie_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def db_owners(db_path=None):
    """库里已有的账号清单（members ∪ items.owner）。"""
    p = db_path or DB_PATH
    if not os.path.exists(p):
        return []
    try:
        con = connect(p)
        rows = con.execute("SELECT token FROM members "
                           "UNION SELECT owner FROM items WHERE COALESCE(owner,'')<>'' "
                           "ORDER BY 1").fetchall()
        con.close()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def resolve_project(path=None, token=None, cookie=None, need_cookie=True,
                    db_path=None):
    """解析账号上下文。path 只用于取 cookie/token；数据库固定在工具 data/ 下。

    token 回溯顺序：-t → 项目 .secrets/token.txt → 目录名 zhihu-<token>
                    → 库里只有一个账号时自动用它。
    """
    root = os.path.abspath(path) if path else (find_root() or TOOL_ROOT)
    db = db_path or DB_PATH

    tok = (token or "").strip() or None
    if not tok:
        lines = read_cookie_file(os.path.join(root, TOKEN_REL)).splitlines()
        tok = (lines[0].strip() if lines else "") or None
    if not tok:
        tok = guess_token_from_dir(root)
    if not tok:
        owners = db_owners(db)
        if len(owners) == 1:
            tok = owners[0]
            log(f"[info] 库里只有一个账号，自动使用 {tok}")
        elif len(owners) > 1:
            raise UsageError(
                "库里有多个账号，必须用 -t 指定：\n  " + "\n  ".join(owners))
    if not tok:
        raise UsageError("解析不到 token：用 -t <token> 指定，或写入 "
                         f"{TOKEN_REL}，或把项目目录名设为 zhihu-<token>"
                         "（可先用 `accounts` 看库里有哪些账号）")

    # cookie
    ck = (cookie or "").strip() or None
    if not ck:
        ck = read_cookie_file(os.path.join(root, COOKIE_REL)) or None
    if not ck:
        for p in COOKIE_FALLBACK:
            ck = read_cookie_file(p) or None
            if ck:
                log(f"[warn] 项目内无 cookie，改用 {p}")
                break
    if not ck and need_cookie:
        raise UsageError(
            "缺登录 Cookie。回答/文章接口必须登录态。\n"
            "最省事的做法：在浏览器里登录好知乎，然后跑\n"
            "    ./zhihu_archive.py grab-cookie\n"
            "它会把本机浏览器里的 z_c0 自动取出来存好（headless Chrome + CDP）。\n"
            "也可手动指路：z_c0 是 httpOnly，document.cookie 读不到，需从 DevTools 复制整行\n"
            f"`k=v; k=v` 存入 {os.path.join(root, COOKIE_REL)}，或用 --cookie-file <文件> 传入")

    return Project(root, tok, ck or "", db_path=db_path)


# ---------------------------------------------------------------- SQLite

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT
);

CREATE TABLE IF NOT EXISTS members (
  token TEXT PRIMARY KEY,
  name TEXT, headline TEXT, url TEXT,
  answer_count INTEGER, articles_count INTEGER, pins_count INTEGER,
  follower_count INTEGER,
  raw TEXT, checked_at TEXT
);

CREATE TABLE IF NOT EXISTS items (
  owner TEXT NOT NULL DEFAULT '',     -- 账号 token：一个库可装多个账号
  kind TEXT NOT NULL,                 -- answer | article | pin
  id TEXT NOT NULL,
  title TEXT, url TEXT,
  question_id TEXT, author TEXT,
  created INTEGER, updated INTEGER,   -- unix 秒
  voteup INTEGER, comments INTEGER,
  excerpt TEXT,
  content_kind TEXT,                  -- html | pin_json | none
  content_raw TEXT,                   -- 原始 HTML 或想法 content JSON
  content_md TEXT,                    -- 渲染后的 Markdown（图片指向 zhimg:<sha1>.<ext>）
  md_chars INTEGER,
  repin_from TEXT,
  status TEXT NOT NULL DEFAULT 'ok',  -- ok | gone
  seen_run INTEGER,
  first_seen TEXT, last_seen TEXT,
  fetched_at TEXT, rendered_at TEXT,
  meta_json TEXT,
  PRIMARY KEY (kind, id)
);

CREATE INDEX IF NOT EXISTS idx_items_seen ON items(seen_run);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_owner ON items(owner, kind, status);

CREATE TABLE IF NOT EXISTS images (
  sha1 TEXT PRIMARY KEY,
  ext TEXT, mime TEXT, size INTEGER, url TEXT,
  data BLOB, added_at TEXT
);

CREATE TABLE IF NOT EXISTS item_images (
  kind TEXT NOT NULL, id TEXT NOT NULL, idx INTEGER NOT NULL,
  sha1 TEXT NOT NULL, url TEXT,
  PRIMARY KEY (kind, id, idx)
);

CREATE INDEX IF NOT EXISTS idx_item_images_sha ON item_images(sha1);

-- 评论：默认只落「作者本人的评论」+ 被作者回复的那条根评论（作上下文）
-- cid 是知乎评论 id；parent_cid 指向根评论，楼中楼层级靠它还原
-- is_context=1 表示这条不是作者写的，只是为了让作者回复读得懂而留的引用
CREATE TABLE IF NOT EXISTS comments (
  owner TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  item_id TEXT NOT NULL,
  cid TEXT NOT NULL,
  parent_cid TEXT,
  root_cid TEXT,
  is_author INTEGER NOT NULL DEFAULT 0,
  is_context INTEGER NOT NULL DEFAULT 0,
  author_name TEXT, author_token TEXT,
  content_html TEXT,                  -- 评论原始 HTML（含 <p>/<img>）
  content_text TEXT,                  -- 去标签纯文本，供展示与检索
  created INTEGER,                    -- unix 秒
  like_count INTEGER, child_count INTEGER,
  meta_json TEXT,
  fetched_at TEXT,
  PRIMARY KEY (item_id, cid)
);

CREATE INDEX IF NOT EXISTS idx_comments_item ON comments(kind, item_id, created);
CREATE INDEX IF NOT EXISTS idx_comments_author ON comments(owner, is_author);

-- 用户主动删除的墓碑：条目从 items 物理删除后仍留一行，防止下次 update/import
-- 重新枚举到又抓回来。恢复只能手动删这行（有意为之：删除=真的不想再见到它）
CREATE TABLE IF NOT EXISTS deleted_items (
  owner TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  id TEXT NOT NULL,
  title TEXT,
  url TEXT,
  deleted_at TEXT,
  note TEXT,
  PRIMARY KEY (owner, kind, id)
);

CREATE INDEX IF NOT EXISTS idx_deleted_items ON deleted_items(owner, kind);

CREATE TABLE IF NOT EXISTS harvest_state (
  owner TEXT NOT NULL DEFAULT '',     -- 每个账号的枚举进度必须独立
  kind TEXT NOT NULL,
  run_id INTEGER, offset INTEGER DEFAULT 0, totals INTEGER,
  dry INTEGER DEFAULT 0, done INTEGER DEFAULT 0, updated_at TEXT,
  PRIMARY KEY (owner, kind)
);

CREATE TABLE IF NOT EXISTS runs (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner TEXT, cmd TEXT, started TEXT, finished TEXT, status TEXT,
  stats_json TEXT, note TEXT
);

CREATE TABLE IF NOT EXISTS items_snapshot (
  owner TEXT NOT NULL DEFAULT '',
  kind TEXT, id TEXT, updated INTEGER, status TEXT,
  content_kind TEXT, PRIMARY KEY (owner, kind, id)
);
"""

# 未来加列时的自愈迁移（老库直接跑新脚本也能用）
EXPECT_COLS = {
    "items": ["owner", "md_chars", "repin_from", "status", "seen_run", "first_seen",
              "last_seen", "fetched_at", "rendered_at", "meta_json",
              # 评论抓取进度：none（本来就没评论）/ done（翻到底）/ partial（中途断了）
              "comment_state", "comment_seen", "comment_saved", "comment_scan_at"],
    "members": ["follower_count", "raw", "checked_at"],
    "runs": ["owner"],
}


def connect(db_path, create=False):
    """打开（必要时创建）数据库并保证 schema 到位。"""
    if not create and not os.path.exists(db_path):
        raise UsageError(f"数据库不存在：{db_path}\n先跑 `init`，或 `import` 迁移旧项目")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    _migrate(con)
    con.executescript(SCHEMA)   # 重建被 _migrate 丢弃的记账表
    con.commit()
    return con


def _migrate(con):
    for table, cols in EXPECT_COLS.items():
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if not have:
            continue
        for c in cols:
            if c not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {c} TEXT")
                log(f"[migrate] {table} 新增列 {c}")

    # 记账表的主键从「只有 kind」变成「owner+kind」：直接丢弃重建（内容是可再生的进度/快照）
    for t in ("harvest_state", "items_snapshot"):
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({t})")}
        if have and "owner" not in have:
            con.execute(f"DROP TABLE {t}")
            log(f"[migrate] {t} 重建（旧版无 owner 列，进度需重跑）")

    # 老单人库升级：把已有条目都归到 meta.token 名下
    row = con.execute("SELECT v FROM meta WHERE k='token'").fetchone()
    if row and row["v"]:
        n = con.execute("UPDATE items SET owner=? WHERE COALESCE(owner,'')=''",
                        (row["v"],)).rowcount
        if n:
            log(f"[migrate] {n} 条旧数据归入账号 {row['v']}")


def meta_get(con, k, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def meta_set(con, k, v):
    con.execute("INSERT INTO meta(k,v) VALUES(?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def start_run(con, cmd, owner=None):
    cur = con.execute("INSERT INTO runs(owner, cmd, started, status) "
                      "VALUES(?,?,?,'running')", (owner, cmd, now()))
    con.commit()
    return cur.lastrowid


def finish_run(con, run_id, status, stats=None, note=None):
    con.execute("UPDATE runs SET finished=?, status=?, stats_json=?, note=? WHERE run_id=?",
                (now(), status, json.dumps(stats or {}, ensure_ascii=False), note, run_id))
    con.commit()


def snapshot_items(con, owner):
    """把该账号当前 items 状态快照到 items_snapshot —— 增量 diff 的比对基准。

    比旧版 `_raw/ids_old_*` 目录备份更准：含 updated 与 status，且不产生垃圾目录。
    """
    con.execute("DELETE FROM items_snapshot WHERE owner=?", (owner,))
    con.execute("INSERT INTO items_snapshot(owner,kind,id,updated,status,content_kind) "
                "SELECT owner,kind,id,updated,status,content_kind FROM items WHERE owner=?",
                (owner,))
    con.commit()
    return con.execute("SELECT COUNT(*) c FROM items_snapshot WHERE owner=?",
                       (owner,)).fetchone()["c"]


def counts(con, owner=None, include_gone=False):
    conds, params = [], []
    if owner:
        conds.append("owner=?")
        params.append(owner)
    if not include_gone:
        conds.append("status='ok'")
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    rows = con.execute(f"SELECT kind, COUNT(*) c FROM items{where} GROUP BY kind",
                       params).fetchall()
    d = {r["kind"]: r["c"] for r in rows}
    return {k: d.get(k, 0) for k in KINDS}


# ---------------------------------------------------------------- 主动删除（墓碑）

def is_deleted(con, owner, kind, iid):
    """这一条是否被用户主动删掉过（有墓碑）。"""
    return con.execute(
        "SELECT 1 FROM deleted_items WHERE owner=? AND kind=? AND id=?",
        (owner or "", kind, str(iid))).fetchone() is not None


def deleted_ids(con, owner, kind):
    """该账号某类型的全部墓碑 ID，枚举时一次性取出来比对，避免逐条查库。"""
    return {r["id"] for r in con.execute(
        "SELECT id FROM deleted_items WHERE owner=? AND kind=?",
        (owner or "", kind))}


def prune_orphan_images(con):
    """删掉不再被任何条目引用的图片 BLOB，返回释放的字节数。"""
    row = con.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(size), 0) s FROM images "
        "WHERE NOT EXISTS (SELECT 1 FROM item_images ii WHERE ii.sha1 = images.sha1)"
    ).fetchone()
    if row["c"]:
        con.execute("DELETE FROM images WHERE NOT EXISTS "
                    "(SELECT 1 FROM item_images ii WHERE ii.sha1 = images.sha1)")
        con.commit()
    return row["s"] or 0


def delete_item(con, owner, kind, iid, note="web"):
    """用户主动删除一条内容：正文/元数据/图片引用一起清，并留下墓碑。

    墓碑是「更新时不再下载」的唯一依据 —— 条目行已经不存在了，光删行的话
    下次 update 重新枚举会照原样抓回来。owner 以库里这条的实际归属为准。
    返回 {"kind","id","title","owner","images"}（图片为释放字节数），
    条目本就不存在时返回 None。
    """
    iid = str(iid)
    r = con.execute("SELECT owner, title, url FROM items WHERE kind=? AND id=?",
                    (kind, iid)).fetchone()
    if r is None:
        return None
    who = r["owner"] or (owner or "")
    title = r["title"] or ""
    con.execute("DELETE FROM item_images WHERE kind=? AND id=?", (kind, iid))
    con.execute("DELETE FROM comments WHERE kind=? AND item_id=?", (kind, iid))
    con.execute("DELETE FROM items WHERE kind=? AND id=?", (kind, iid))
    # 快照里也清掉，否则下次 diff 会把它当成「在知乎消失了」再报一遍
    con.execute("DELETE FROM items_snapshot WHERE kind=? AND id=?", (kind, iid))
    con.execute("""
        INSERT INTO deleted_items(owner,kind,id,title,url,deleted_at,note)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(owner,kind,id) DO UPDATE SET
          title=excluded.title, url=excluded.url,
          deleted_at=excluded.deleted_at, note=excluded.note
    """, (who, kind, iid, title, r["url"], now(), note))
    con.commit()
    freed = prune_orphan_images(con)
    return {"kind": kind, "id": iid, "title": title, "owner": who, "images": freed}


# ---------------------------------------------------------------- 时间/字段归一

def ts(v):
    """把知乎各接口的时间字段统一成 unix 秒。"""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(v)
    except (TypeError, ValueError):
        pass
    try:  # ISO 兜底
        return int(_dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def first(*vals):
    for v in vals:
        if v:
            return v
    return None


def norm_item(kind, d):
    """把三种列表接口返回的对象归一成 items 行字段。"""
    if kind == "answer":
        q = d.get("question") or {}
        return {
            "id": str(first(d.get("id"))),
            "title": first(q.get("title"), d.get("title"), ""),
            "url": f"https://www.zhihu.com/answer/{d.get('id')}",
            "question_id": str(first(q.get("id"), "")),
            "author": first((d.get("author") or {}).get("name"), ""),
            "created": ts(first(d.get("created_time"), d.get("created"))),
            "updated": ts(first(d.get("updated_time"), d.get("updated"),
                                d.get("created_time"), d.get("created"))),
            "voteup": first(d.get("voteup_count"), d.get("voteup"), 0),
            "comments": first(d.get("comment_count"), 0),
            "excerpt": first(d.get("excerpt"), ""),
        }
    if kind == "article":
        return {
            "id": str(first(d.get("id"))),
            "title": first(d.get("title"), ""),
            "url": first(d.get("url"), f"https://zhuanlan.zhihu.com/p/{d.get('id')}"),
            "question_id": "",
            "author": first((d.get("author") or {}).get("name"), ""),
            "created": ts(first(d.get("created"), d.get("created_time"))),
            "updated": ts(first(d.get("updated"), d.get("updated_time"),
                                d.get("created"), d.get("created_time"))),
            "voteup": first(d.get("voteup_count"), 0),
            "comments": first(d.get("comment_count"), 0),
            "excerpt": first(d.get("excerpt"), ""),
        }
    # pin
    return {
        "id": str(first(d.get("id"))),
        "title": first(d.get("title"), ""),
        "url": f"https://www.zhihu.com/pin/{d.get('id')}",
        "question_id": "",
        "author": first((d.get("author") or {}).get("name"), ""),
        "created": ts(first(d.get("created"), d.get("created_time"))),
        "updated": ts(first(d.get("updated"), d.get("updated_time"),
                            d.get("created"), d.get("created_time"))),
        "voteup": first(d.get("like_count"), d.get("reaction_count"), 0),
        "comments": first(d.get("comment_count"), 0),
        "excerpt": "",
    }


def pin_payload(d):
    """想法的「稳定正文快照」：只留 content 与 origin_pin 并 sort_keys。

    直接存整个对象会导致每次请求字段顺序/冗余字段不同 → 误判「内容变了」
    → 清掉 content_md 逼着重渲染（还会重下图片）。只存这两段即可。
    """
    return json.dumps({"content": d.get("content"),
                       "origin_pin": d.get("origin_pin")},
                      ensure_ascii=False, sort_keys=True)


def upsert_item(con, owner, kind, row, run_id, content_kind=None, content_raw=None):
    """枚举阶段写元数据：记录 seen_run（本次枚举见到过），不覆盖正文。

    正文只在「库里没有」或「内容真的变了」时更新，避免每次枚举把渲染结果冲掉。
    返回 True 表示这是新条目；False 已存在；None 表示用户在网页上删过这条
    （有墓碑），本次直接跳过 —— 调用方不要把它算进「新增」。
    """
    if is_deleted(con, owner, kind, row["id"]):
        return None
    old = con.execute("SELECT content_raw, content_kind FROM items WHERE kind=? AND id=?",
                      (kind, row["id"])).fetchone()
    exists = old is not None
    con.execute("""
        INSERT INTO items(owner,kind,id,title,url,question_id,author,created,updated,
                          voteup,comments,excerpt,status,seen_run,first_seen,last_seen,meta_json)
        VALUES(:owner,:kind,:id,:title,:url,:question_id,:author,:created,:updated,
               :voteup,:comments,:excerpt,'ok',:seen_run,:now,:now,:meta)
        ON CONFLICT(kind,id) DO UPDATE SET
          owner=excluded.owner,
          title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE items.title END,
          url=excluded.url, question_id=excluded.question_id,
          author=CASE WHEN excluded.author<>'' THEN excluded.author ELSE items.author END,
          created=COALESCE(excluded.created, items.created),
          updated=COALESCE(excluded.updated, items.updated),
          voteup=excluded.voteup, comments=excluded.comments,
          excerpt=CASE WHEN excluded.excerpt<>'' THEN excluded.excerpt ELSE items.excerpt END,
          seen_run=excluded.seen_run, last_seen=excluded.last_seen,
          status='ok',
          meta_json=COALESCE(excluded.meta_json, items.meta_json)
    """, dict(row, owner=owner, kind=kind, seen_run=run_id, now=now(),
              meta=json.dumps(row["meta_json"], ensure_ascii=False)
              if row.get("meta_json") is not None else None))

    if content_kind and content_raw is not None:
        if not exists or old["content_raw"] != content_raw:
            con.execute(
                "UPDATE items SET content_kind=?, content_raw=?, fetched_at=?, "
                "content_md=NULL, rendered_at=NULL WHERE kind=? AND id=?",
                (content_kind, content_raw, now(), kind, row["id"]))
    return not exists


def update_item_meta(con, kind, row):
    """抓正文阶段顺手补元数据（不改 seen_run，不动正文外的渲染字段）。"""
    con.execute("""
        UPDATE items SET
          title=CASE WHEN COALESCE(?, '')<>'' THEN ? ELSE title END,
          url=COALESCE(?, url), question_id=COALESCE(?, question_id),
          author=CASE WHEN COALESCE(?, '')<>'' THEN ? ELSE author END,
          created=COALESCE(?, created), updated=COALESCE(?, updated),
          voteup=COALESCE(?, voteup), comments=COALESCE(?, comments),
          excerpt=CASE WHEN COALESCE(?, '')<>'' THEN ? ELSE excerpt END,
          last_seen=?
        WHERE kind=? AND id=?
    """, (row.get("title"), row.get("title"), row.get("url"), row.get("question_id"),
          row.get("author"), row.get("author"), row.get("created"), row.get("updated"),
          row.get("voteup"), row.get("comments"), row.get("excerpt"), row.get("excerpt"),
          now(), kind, row["id"]))


# ---------------------------------------------------------------- HTTP 会话

class Zhihu:
    """知乎 API 客户端：双通道轮换、指数退避、自适应限速。"""

    def __init__(self, token, cookie, referer_path="activities"):
        import requests
        self.token = token
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": f"https://www.zhihu.com/people/{token}/{referer_path}",
        })
        if cookie:
            self.s.headers["Cookie"] = cookie
        self.cooldown = 0.0
        self.auth_dead = False

    # -- 限速
    def pace(self, lo=1.0, hi=2.6):
        t = self.cooldown + random.uniform(lo, hi)
        if t > 0:
            time.sleep(t)
        self.cooldown = max(0.0, self.cooldown * 0.8 - 0.15)

    def bump(self, sec=3.0):
        self.cooldown = min(self.cooldown + sec, 30.0)

    # -- API
    def api(self, path, params=None, retries=7, quiet=False, pace=False):
        """GET {host}/{path}，双通道轮换。返回 dict；彻底失败返回 None。"""
        import requests
        p = dict(params or {})
        for i in range(retries):
            host = HOSTS[i % len(HOSTS)]
            url = f"{host}/{path.lstrip('/')}"
            try:
                r = self.s.get(url, params=p or None, timeout=30)
                if r.status_code == 200:
                    try:
                        j = r.json()
                    except ValueError:
                        j = None
                    if j is None:
                        if not quiet:
                            log(f"    [非 JSON] {host} {path} 重试 ({i+1}/{retries})")
                    elif j.get("error"):
                        err = j["error"]
                        code = err.get("code") if isinstance(err, dict) else err
                        msg = err.get("message") if isinstance(err, dict) else ""
                        if str(code) in ("602", "40362", "10003"):
                            raise AuthError(f"登录态失效（{code} {msg}）："
                                            f"跑 `./zhihu_archive.py grab-cookie` 续期")
                        if not quiet:
                            log(f"    [业务错 {code}] {msg} 重试 ({i+1}/{retries})")
                    else:
                        return j
                elif r.status_code in (403, 429):
                    self.bump()
                    if not quiet:
                        log(f"    [{r.status_code}] 限流，冷却 {self.cooldown:.0f}s "
                            f"({i+1}/{retries})")
                elif r.status_code in (401,):
                    raise AuthError("Cookie 无效（401）")
                elif r.status_code == 404:
                    if not quiet:
                        log(f"    [404] {path} 不存在（token 或接口路径有误），不再重试")
                    return None
                else:
                    if not quiet:
                        log(f"    [{r.status_code}] {host.split('/')[2]} 重试 ({i+1}/{retries})")
            except AuthError:
                raise
            except (requests.RequestException, OSError) as e:
                if not quiet:
                    log(f"    [ERR {type(e).__name__}] 重试 ({i+1}/{retries})")
            time.sleep(min(3 * (2 ** i), 60) + random.uniform(0, 2))
        return None

    # -- 二进制（图片）
    def blob(self, url, retries=3):
        """下载二进制（图片）。返回 (bytes, content_type) 或 (None, None)。"""
        import requests
        if url.startswith("//"):
            url = "https:" + url
        for i in range(retries):
            try:
                r = self.s.get(url, timeout=30)
                if r.status_code == 200 and r.content:
                    return r.content, r.headers.get("content-type", "")
            except (requests.RequestException, OSError):
                pass
            time.sleep(1 + i)
        return None, None
