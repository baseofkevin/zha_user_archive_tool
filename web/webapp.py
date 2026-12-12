#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地阅读站点：把 data/archive.db 里的内容用浏览器看。

    ./web/webapp.py                      # http://127.0.0.1:8765 并自动开浏览器
    ./web/webapp.py --port 9000          # 换端口
    ./web/webapp.py --no-open            # 不自动开浏览器
    ./web/webapp.py --db 其它库.db        # 看别的库

阅读全程只读：浏览连接一上来就 `PRAGMA query_only=1`，翻页搜索都不会改库。
唯一的写入口是「删除」—— 用一条独立的短连接（打开→删→关），删完立刻关掉；
删除会在 deleted_items 里留墓碑，之后 update 重新枚举也不会把它抓回来。
图片从 images 表的 BLOB 直接出，不落盘、不依赖原项目目录。
"""
from __future__ import annotations

import argparse
import hmac
import html
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import webbrowser

import markdown
from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)

HERE = os.path.dirname(os.path.abspath(__file__))     # .../web
ROOT = os.path.dirname(HERE)                          # 工具根目录
DB_PATH = os.path.join(ROOT, "data", "archive.db")

if ROOT not in sys.path:                # 复用 CLI 的删除实现（墓碑 + 图片清理）
    sys.path.insert(0, ROOT)
import zha_core                                          # noqa: E402

KINDS = ("answer", "article", "pin")
KIND_CN = {"answer": "回答", "article": "文章", "pin": "想法"}
PAGE_SIZE = 30
SORTS = {"created": "最新发布", "voteup": "最多赞同", "updated": "最近更新",
         "long": "篇幅最长"}
ORDER = {"created": "created DESC", "voteup": "voteup DESC",
         "updated": "updated DESC", "long": "md_chars DESC"}

app = Flask(__name__,
            template_folder=os.path.join(HERE, "templates"),
            static_folder=os.path.join(HERE, "static"))
app.config["JSON_AS_ASCII"] = False
# flash 提示要靠 session。本地单用户站点，启动时随机生成即可，
# 重启后旧提示失效无影响；要用固定值可设 ZHA_WEB_SECRET。
app.secret_key = os.environ.get("ZHA_WEB_SECRET") or secrets.token_hex(32)


# ---------------------------------------------------------------- 数据库

def connect():
    con = sqlite3.connect(DB_PATH, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=1")      # 只读，杜绝误写
    return con


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


def connect_rw():
    """删除专用的写连接：用完即关，阅读连接永远保持只读。

    走 zha_core.connect：顺带把表结构补齐（老库首次删除会自动加 deleted_items）。
    """
    return zha_core.connect(DB_PATH)


@app.teardown_appcontext
def _close(exc=None):
    con = g.pop("db", None)
    if con is not None:
        con.close()


# ---------------------------------------------------------------- 渲染工具

MD_EXT = ["fenced_code", "tables", "sane_lists"]
_MD_NOISE = re.compile(r"!\[[^\]]*\]\([^)]*\)|\[([^\]]*)\]\([^)]*\)|^[#>\-*+ ]+|[*_`~]{1,3}",
                       re.M)


def render_md(md: str) -> str:
    """Markdown → HTML，顺带把 zhimg:<sha1>.<ext> 指到本站图片路由。"""
    if not md:
        return ""
    return markdown.markdown(md.replace("zhimg:", "/img/"),
                             extensions=MD_EXT, output_format="html")


def snippet(md: str, n: int = 130) -> str:
    """列表摘要：剥掉图片语法与 Markdown 记号，压成一行。"""
    s = _MD_NOISE.sub(lambda m: (m.group(1) or " "), md or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n] + ("…" if len(s) > n else "")


def highlight(text: str, kw: str) -> str:
    """先转义再加 <mark>，避免关键词里的尖括号被当标签。"""
    esc = html.escape(text)
    if not kw:
        return esc
    pat = re.escape(html.escape(kw))
    return re.sub(f"({pat})", r"<mark>\1</mark>", esc, flags=re.I)


def fmt_time(ts):
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


app.jinja_env.filters["dt"] = fmt_time
app.jinja_env.filters["num"] = lambda v: "—" if v is None else f"{v:,}"


def human_size(n: int) -> str:
    return f"{n / 1024 / 1024:.0f} MB"


# ---------------------------------------------------------------- 删除表单的防伪

def csrf_token() -> str:
    t = session.get("csrf")
    if not t:
        t = secrets.token_urlsafe(24)
        session["csrf"] = t
    return t


def _csrf_ok() -> bool:
    """删除是破坏性操作，必须带本次会话的令牌，挡住别处页面伪造的 POST。"""
    want = session.get("csrf") or ""
    return bool(want) and hmac.compare_digest(want, request.form.get("csrf") or "")


def _safe_back(v: str) -> str:
    """回跳只认站内相对路径，避免被构造成跳去外站。"""
    v = (v or "").strip()
    if v.startswith("/") and not v.startswith("//") and "\\" not in v \
            and "\n" not in v and "\r" not in v:
        return v
    return url_for("index")


app.jinja_env.globals["csrf_token"] = csrf_token


# ---------------------------------------------------------------- 视图

def _filters():
    q = (request.args.get("q") or "").strip()
    owner = (request.args.get("owner") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    sort = (request.args.get("sort") or "created").strip()
    return {"q": q, "owner": owner,
            "kind": kind if kind in KINDS else "",
            "sort": sort if sort in SORTS else "created"}


def _qs(**kw):
    """在当前筛选条件上覆盖若干参数，生成链接。"""
    f = dict(request.args)
    f.update({k: v for k, v in kw.items() if v not in (None, "")})
    for k in list(f):
        if f[k] in ("", None):
            del f[k]
    return url_for("index", **f)


def _sidebar(f):
    con = db()
    rows = con.execute(
        "SELECT owner, kind, COUNT(*) n FROM items WHERE status='ok' "
        "GROUP BY owner, kind").fetchall()
    names = {r["token"]: (r["name"] or r["token"])
             for r in con.execute("SELECT token, name FROM members")}
    per = {}
    total = 0
    for r in rows:
        per.setdefault(r["owner"], {})[r["kind"]] = r["n"]
        total += r["n"]
    accounts = [{"token": "", "name": "全部账号", "n": total,
                 "href": _qs(owner="", page=""), "active": not f["owner"]}]
    for tok in sorted(per, key=lambda t: -sum(per[t].values())):
        accounts.append({"token": tok, "name": names.get(tok, tok),
                         "n": sum(per[tok].values()),
                         "href": _qs(owner=tok, page=""),
                         "active": f["owner"] == tok})
    kinds = [{"key": "", "label": "全部类型",
              "n": sum(v for d in per.values() for v in d.values()),
              "href": _qs(kind="", page=""), "active": not f["kind"]}]
    for k in KINDS:
        kinds.append({"key": k, "label": KIND_CN[k],
                      "n": sum(d.get(k, 0) for d in per.values()),
                      "href": _qs(kind=k, page=""), "active": f["kind"] == k})
    sorts = [{"key": k, "label": v, "href": _qs(sort=k, page=""),
              "active": f["sort"] == k} for k, v in SORTS.items()]
    return accounts, kinds, sorts, total


@app.route("/")
def index():
    if not os.path.exists(DB_PATH):
        return render_template("empty.html", db_path=DB_PATH), 200
    f = _filters()
    con = db()
    where, params = ["status='ok'"], []
    if f["owner"]:
        where.append("owner=?")
        params.append(f["owner"])
    if f["kind"]:
        where.append("kind=?")
        params.append(f["kind"])
    if f["q"]:
        where.append("(title LIKE ? OR content_md LIKE ?)")
        params += [f"%{f['q']}%"] * 2
    clause = " AND ".join(where)

    total = con.execute(f"SELECT COUNT(*) FROM items WHERE {clause}",
                        params).fetchone()[0]
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)

    rows = con.execute(
        "SELECT kind,id,owner,title,created,voteup,comments,md_chars,status,"
        "substr(COALESCE(content_md,''),1,600) snip "
        f"FROM items WHERE {clause} ORDER BY {ORDER[f['sort']]} "
        "LIMIT ? OFFSET ?", [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()

    names = {r["token"]: (r["name"] or r["token"])
             for r in con.execute("SELECT token, name FROM members")}
    # 详情链接必须带上当前页码：不然从第 N 页点进去，详情页的「返回/回跳」地址
    # 里没有 page，删完就被送回第 1 页
    link_args = {k: v for k, v in f.items() if v and k != "kind"}
    if page > 1:
        link_args["page"] = page
    items = []
    for r in rows:
        items.append({
            "kind": r["kind"], "kind_cn": KIND_CN[r["kind"]],
            # 想法类没有标题，用正文首句兜底，别让卡片顶个「（无标题）」
            "title": r["title"] or snippet(r["snip"], 30) or "（无标题）",
            "owner": names.get(r["owner"], r["owner"] or ""),
            "created": r["created"], "voteup": r["voteup"],
            "comments": r["comments"], "chars": r["md_chars"] or 0,
            "snip": "" if not (r["title"] or "").strip()
                    else highlight(snippet(r["snip"]), f["q"]),
            # kind 是路由参数，筛选条件里同名的要摘掉，否则 url_for 撞参
            "href": url_for("detail", kind=r["kind"], iid=r["id"], **link_args),
            "del": url_for("delete_item", kind=r["kind"], iid=r["id"]),
        })

    accounts, kinds, sorts, all_n = _sidebar(f)
    stats = {"total": all_n, "matched": total,
             "mb": human_size(os.path.getsize(DB_PATH))}
    return render_template("list.html", f=f, items=items, accounts=accounts,
                           kinds=kinds, sorts=sorts, stats=stats,
                           page=page, pages=pages,
                           back_url=request.full_path.rstrip("?"),
                           prev=_qs(page=page - 1) if page > 1 else "",
                           next=_qs(page=page + 1) if page < pages else "")


@app.route("/item/<kind>/<iid>")
def detail(kind, iid):
    if kind not in KINDS:
        abort(404)
    con = db()
    r = con.execute("SELECT * FROM items WHERE kind=? AND id=?",
                    (kind, iid)).fetchone()
    if not r:
        abort(404)
    mem = con.execute("SELECT name, headline FROM members WHERE token=?",
                      (r["owner"],)).fetchone()
    imgs = con.execute("SELECT idx, sha1 FROM item_images WHERE kind=? AND id=? "
                       "ORDER BY idx", (kind, iid)).fetchall()
    only_author = request.args.get("cm") == "author"
    threads, flat, cm_author, cm_ctx = _comment_view(con, kind, iid, only_author)
    f = _filters()
    item = {
        "kind": kind, "kind_cn": KIND_CN[kind], "id": iid,
        "title": r["title"] or "（无标题）", "url": r["url"],
        "owner": r["owner"], "owner_name": (mem["name"] if mem else r["owner"]),
        "headline": (mem["headline"] if mem else "") or "",
        "author": r["author"] or "", "created": r["created"],
        "updated": r["updated"], "voteup": r["voteup"],
        "comments": r["comments"], "chars": r["md_chars"] or 0,
        "status": r["status"], "repin_from": r["repin_from"],
        "body": render_md(r["content_md"] or ""),
        "images": [{"idx": x["idx"], "sha1": x["sha1"]} for x in imgs],
        "del": url_for("delete_item", kind=kind, iid=iid),
        "threads": threads, "flat": flat,
        "cm_author": cm_author, "cm_ctx": cm_ctx, "cm_only": only_author,
        # 切换「只看作者」：带上当前筛选条件，切完还能回到同一个列表位置
        "cm_toggle": url_for("detail", kind=kind, iid=iid,
                             **({} if only_author else {"cm": "author"}),
                             **({k: v for k, v in f.items() if v and k != "kind"})),
    }
    accounts, kinds, sorts, all_n = _sidebar(f)
    stats = {"total": all_n, "matched": all_n,
             "mb": human_size(os.path.getsize(DB_PATH))}
    back = _qs(**{k: v for k, v in f.items() if v})
    return render_template("detail.html", f=f, item=item, accounts=accounts,
                           kinds=kinds, sorts=sorts, stats=stats, back=back)


def _comment_view(con, kind, iid, only_author):
    """评论按楼还原：根评论带子楼层；only_author 时改成平铺的作者评论流。"""
    rows = con.execute(
        "SELECT cid,parent_cid,is_author,is_context,author_name,content_text,"
        "created,like_count FROM comments WHERE kind=? AND item_id=? "
        "ORDER BY COALESCE(created,0), cid", (kind, iid)).fetchall()
    if not rows:
        return [], [], 0, 0
    cm_author = sum(1 for c in rows if c["is_author"])
    cm_ctx = sum(1 for c in rows if not c["is_author"])

    def node(c):
        return {"cid": c["cid"], "author": c["author_name"] or "匿名",
                "text": c["content_text"] or "",
                "created": c["created"], "likes": c["like_count"] or 0,
                "is_author": bool(c["is_author"]),
                "is_context": bool(c["is_context"]), "kids": []}

    nodes = {c["cid"]: node(c) for c in rows}
    if only_author:
        return [], [nodes[c["cid"]] for c in rows if c["is_author"]], cm_author, cm_ctx
    threads = []
    for c in rows:
        p = c["parent_cid"]
        if p and p in nodes and p != c["cid"]:
            nodes[p]["kids"].append(nodes[c["cid"]])
        else:
            threads.append(nodes[c["cid"]])
    return threads, [], cm_author, cm_ctx


@app.post("/item/<kind>/<iid>/delete")
def delete_item(kind, iid):
    """删掉一条：库里不再有它，且以后 update 也不会再下载它。

    写库用独立短连接（阅读连接始终 query_only），删完即关；
    真正的删除逻辑在 zha_core.delete_item —— 与 CLI 共用一份，含图片清理与墓碑。
    """
    if kind not in KINDS:
        abort(404)
    back = _safe_back(request.form.get("back"))
    if not _csrf_ok():
        flash("页面校验令牌已失效，请刷新后重试。本次未删除任何内容。", "warn")
        return redirect(back)
    if not os.path.exists(DB_PATH):
        abort(404)

    con = connect_rw()
    try:
        res = zha_core.delete_item(con, "", kind, iid, note="web")
    finally:
        con.close()

    if res is None:
        flash("这条内容已经不在库里了（可能刚被删过）。", "warn")
    else:
        name = KIND_CN.get(kind, "内容")
        title = (res["title"] or "").strip() or res["id"]
        freed = f"，顺带清掉 {zha_core.human(res['images'])} 无引用图片" if res["images"] else ""
        flash(f"已删除{name}《{title}》{freed}。后续更新不会再下载这一条。", "ok")
    return redirect(back)


@app.route("/img/<path:name>")
def img(name):
    sha1 = name.rsplit(".", 1)[0]
    row = db().execute("SELECT mime, data FROM images WHERE sha1=?",
                       (sha1,)).fetchone()
    if not row or not row["data"]:
        abort(404)
    return Response(row["data"], mimetype=row["mime"] or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


# ---------------------------------------------------------------- 启动

def main(argv=None):
    ap = argparse.ArgumentParser(description="知乎归档本地阅读站点")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="默认只听本机；给 0.0.0.0 才能被局域网访问")
    ap.add_argument("--db", default="", help="指定数据库路径")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)

    global DB_PATH
    if args.db:
        DB_PATH = os.path.abspath(args.db)
    if not os.path.exists(DB_PATH):
        print(f"找不到数据库：{DB_PATH}\n先跑 ./zhihu_archive.py run / import 建库", file=sys.stderr)
        return 4

    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}/"
    print(f"[web] 数据库 {DB_PATH}")
    print(f"[web] 打开 {url}   （Ctrl-C 停止）")
    if not args.no_open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=args.host, port=args.port, debug=False, threaded=True,
            use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
