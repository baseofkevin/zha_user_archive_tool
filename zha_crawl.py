#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集层：探测 / 枚举 ID / 抓正文。全部状态在库里，`_raw/` 不再参与新流程。

三个关键结论（实证得来，别改成"更合理"的样子）：
  - 回答列表接口 limit=50 时单页实际返回 > 步长 → 相邻窗口必然重叠，去重后无缺口
  - 文章列表硬上限 20：limit=50 也只返回 20，**offset 步长必须同步改成 20**，否则漏抓一半
  - 正文只能走列表接口 `include=data[*].content`；`/answers/{id}`、`/articles/{id}`
    详情接口已被风控（40362 / 10003）
"""
from __future__ import annotations

import html as htmlmod
import json
import random
import re
import time
from urllib.parse import parse_qsl, urlparse

from zha_core import (AuthError, KIND_CN, KINDS, Zhihu, counts, deleted_ids, log,
                     norm_item, now, pin_payload, ts, upsert_item, update_item_meta)

# 每种内容的枚举规格；limit 同时是 offset 步长（文章必须 20）
SPEC = {
    "answer": {
        "path": "answers", "limit": 50,
        "inc": "data[*].id,created_time,updated_time,question.id,question.title,"
               "url,voteup_count,comment_count,excerpt,author.name",
    },
    "article": {
        "path": "articles", "limit": 20,
        "inc": "data[*].id,created,updated,title,url,voteup_count,comment_count,excerpt,author.name",
    },
    "pin": {"path": "pins", "limit": 50, "inc": ""},
}

ANS_CONTENT_INC = ("data[*].content,voteup_count,comment_count,created_time,updated_time,"
                   "excerpt,url,question.title,question.id,author.name,author.url_token")
ART_CONTENT_INC = ("data[*].content,title,created,updated,voteup_count,comment_count,url,id,"
                   "image_url,excerpt")


# ---------------------------------------------------------------- 探测

def probe(proj, zh=None, quiet=False):
    """匿名可用的成员接口：确认 token、昵称、账面内容量。"""
    zh = zh or Zhihu(proj.token, proj.cookie)
    j = zh.api(f"members/{proj.token}",
               {"include": "answer_count,articles_count,pins_count,name,headline,"
                           "follower_count,url_token"}, quiet=quiet)
    if not j:
        return None
    row = {
        "token": proj.token,
        "name": j.get("name") or "",
        "headline": j.get("headline") or "",
        "url": f"https://www.zhihu.com/people/{proj.token}",
        "answer_count": j.get("answer_count"),
        "articles_count": j.get("articles_count"),
        "pins_count": j.get("pins_count"),
        "follower_count": j.get("follower_count"),
        "raw": json.dumps(j, ensure_ascii=False),
        "checked_at": now(),
    }
    proj.db.execute("""
        INSERT INTO members(token,name,headline,url,answer_count,articles_count,
                            pins_count,follower_count,raw,checked_at)
        VALUES(:token,:name,:headline,:url,:answer_count,:articles_count,
               :pins_count,:follower_count,:raw,:checked_at)
        ON CONFLICT(token) DO UPDATE SET
          name=excluded.name, headline=excluded.headline, url=excluded.url,
          answer_count=excluded.answer_count, articles_count=excluded.articles_count,
          pins_count=excluded.pins_count, follower_count=excluded.follower_count,
          raw=excluded.raw, checked_at=excluded.checked_at
    """, row)
    proj.db.commit()
    if not quiet:
        log(f"[probe] {row['name']}（{proj.token}）"
            f" 回答 {row['answer_count']} / 文章 {row['articles_count']}"
            f" / 想法 {row['pins_count']} / 粉丝 {row['follower_count']}")
        log(f"        {row['headline'] or '（无签名）'}")
    return row


# ---------------------------------------------------------------- 枚举

def _state_get(con, owner, kind):
    r = con.execute("SELECT * FROM harvest_state WHERE owner=? AND kind=?",
                    (owner, kind)).fetchone()
    if r:
        return dict(r)
    return {"owner": owner, "kind": kind, "run_id": None, "offset": 0, "totals": None,
            "dry": 0, "done": 0}


def _state_put(con, st):
    con.execute("""
        INSERT INTO harvest_state(owner,kind,run_id,offset,totals,dry,done,updated_at)
        VALUES(:owner,:kind,:run_id,:offset,:totals,:dry,:done,:updated_at)
        ON CONFLICT(owner,kind) DO UPDATE SET run_id=excluded.run_id,
          offset=excluded.offset, totals=excluded.totals, dry=excluded.dry,
          done=excluded.done, updated_at=excluded.updated_at
    """, dict(st, updated_at=now()))
    con.commit()


def crawl(proj, kinds=None, force=False, run_id=None, max_pages=200, quiet=False):
    """枚举条目 ID 与元数据入库，可断点续传。

    force=True 时重置该 kind 的枚举进度，从头重拉（增量前必经）。
    返回 {kind: {"seen": n, "totals": t, "done": bool}}。
    """
    kinds = kinds or KINDS
    zh = Zhihu(proj.token, proj.cookie)
    con = proj.db
    out = {}
    for kind in kinds:
        spec = SPEC[kind]
        st = _state_get(con, proj.token, kind)
        if force:
            st.update(offset=0, dry=0, done=0, totals=None)
        if st["done"] and not force:
            n = con.execute("SELECT COUNT(*) c FROM items "
                            "WHERE owner=? AND kind=? AND seen_run=?",
                            (proj.token, kind, st["run_id"])).fetchone()["c"]
            if not quiet:
                log(f"[{kind}] 已枚举完成（{n} 条），跳过。要重拉用 --force")
            out[kind] = {"seen": n, "totals": st["totals"], "done": True, "skipped": 0}
            continue
        if not st["run_id"] or st["run_id"] != run_id:
            if st["done"] or force or run_id is None:
                st["run_id"] = run_id
        if st["run_id"] is None:
            st["run_id"] = run_id

        pages = 0
        tomb = deleted_ids(con, proj.token, kind)    # 用户在网页上删掉的，不抓回来
        skipped = 0
        while not st["done"] and pages < max_pages:
            pages += 1
            params = {"limit": spec["limit"], "offset": st["offset"]}
            if spec["inc"]:
                params["include"] = spec["inc"]
            j = zh.api(f"members/{proj.token}/{spec['path']}", params, pace=True)
            if j is None:
                _state_put(con, st)
                raise AuthError(f"[{kind}] offset={st['offset']} 多次失败，进度已保存；"
                                f"网络恢复后重跑本命令即可续传")

            data = j.get("data") or []
            pg = j.get("paging") or {}
            if st["totals"] is None:
                st["totals"] = pg.get("totals")

            new, page_skip = 0, 0
            for d in data:
                row = norm_item(kind, d)
                if not row["id"] or row["id"] == "None":
                    continue
                if row["id"] in tomb:
                    page_skip += 1
                    continue
                ck, craw = None, None
                if kind == "pin" and (d.get("content") is not None
                                      or d.get("origin_pin")):
                    ck, craw = "pin_json", pin_payload(d)
                row["meta_json"] = json.dumps(d, ensure_ascii=False)
                is_new = upsert_item(con, proj.token, kind, row, st["run_id"],
                                     content_kind=ck, content_raw=craw)
                if is_new:
                    new += 1
            skipped += page_skip
            con.commit()

            # 整页都是已删内容时不算「空转」，否则连删几页会把枚举提前判成结束
            st["dry"] = st["dry"] + 1 if (new == 0 and page_skip == 0) else 0
            st["offset"] += spec["limit"]
            seen = con.execute("SELECT COUNT(*) c FROM items "
                               "WHERE owner=? AND kind=? AND seen_run=?",
                               (proj.token, kind, st["run_id"])).fetchone()["c"]
            reached = bool(st["totals"]) and (seen + skipped) >= st["totals"] * 0.985
            st["done"] = bool(st["dry"] >= 4 or reached or not data
                              or (pg.get("is_end") and new == 0))
            _state_put(con, st)
            if not quiet:
                log(f"[{kind}] offset={st['offset']:5d} 返回{len(data):3d} "
                    f"新增{new:3d} 累计{seen:4d}/{st['totals']} dry={st['dry']}")
            if not st["done"]:
                time.sleep(random.uniform(0.6, 1.4))

        seen = con.execute("SELECT COUNT(*) c FROM items "
                           "WHERE owner=? AND kind=? AND seen_run=?",
                           (proj.token, kind, st["run_id"])).fetchone()["c"]
        if not quiet:
            log(f"[{kind}] 枚举完成：唯一 {seen} / 账面 {st['totals']}"
                + (f"（其中 {skipped} 条你已删除，跳过不抓）" if skipped else "")
                + ("（账面数含缓存延迟与已删/私有内容，差几条属正常）"
                   if st["totals"] and seen + skipped < st["totals"] else ""))
        out[kind] = {"seen": seen, "totals": st["totals"],
                     "done": bool(st["done"]), "skipped": skipped}
    return out


# ---------------------------------------------------------------- 抓正文

def _todo(con, owner, kind):
    rows = con.execute("SELECT id FROM items WHERE owner=? AND kind=? AND status='ok' "
                       "AND (content_raw IS NULL OR content_raw='')",
                       (owner, kind)).fetchall()
    return [r["id"] for r in rows]


def fetch_answers(proj, zh=None, quiet=False):
    """/members/{token}/answers?include=data[*].content 列表通道，翻页补正文。"""
    zh = zh or Zhihu(proj.token, proj.cookie)
    con = proj.db
    todo = set(_todo(con, proj.token, "answer"))
    if not todo:
        if not quiet:
            log("[answer] 正文齐备，跳过")
        return {"fetched": 0, "missing": 0}

    total = con.execute("SELECT COUNT(*) c FROM items "
                        "WHERE owner=? AND kind='answer' AND status='ok'",
                        (proj.token,)).fetchone()["c"]
    off, got, empty, page = 0, 0, 0, 0
    limit = 20
    while todo and page < 300:
        page += 1
        j = zh.api(f"members/{proj.token}/answers",
                   {"limit": limit, "offset": off, "include": ANS_CONTENT_INC}, pace=True)
        if j is None:
            con.commit()
            raise AuthError(f"[answer] offset={off} 多次失败；已入库 {got} 条，重跑可续传")
        data = j.get("data") or []
        if not data:
            empty += 1
            if empty >= 2:
                break
            off += limit
            continue
        empty = 0
        for d in data:
            iid = str(d.get("id"))
            if iid not in todo:
                continue
            content = d.get("content")
            if not content:
                continue
            row = norm_item("answer", d)
            row["meta_json"] = json.dumps(d, ensure_ascii=False)
            update_item_meta(con, "answer", row)
            con.execute("UPDATE items SET content_kind='html', content_raw=?, fetched_at=?, "
                        "content_md=NULL, rendered_at=NULL "
                        "WHERE owner=? AND kind='answer' AND id=?",
                        (content, now(), proj.token, iid))
            todo.discard(iid)
            got += 1
        con.commit()
        if not quiet:
            log(f"[answer] off={off:4d} 返回{len(data):3d} 本次{got:3d} "
                f"待补 {len(todo)}/{total}")
        off += limit
        if (j.get("paging") or {}).get("is_end") and not todo:
            break

    if not quiet:
        log(f"[answer] 完成：本次入库 {got}，仍缺 {len(todo)}")
    return {"fetched": got, "missing": len(todo)}


def fetch_articles(proj, zh=None, quiet=False):
    """文章正文同样走列表接口（详情接口被封）。"""
    zh = zh or Zhihu(proj.token, proj.cookie)
    con = proj.db
    todo = set(_todo(con, proj.token, "article"))
    if not todo:
        if not quiet:
            log("[article] 正文齐备，跳过")
        return {"fetched": 0, "missing": 0}

    off, got, page = 0, 0, 0
    limit = 20
    while todo and page < 100:
        page += 1
        j = zh.api(f"members/{proj.token}/articles",
                   {"limit": limit, "offset": off, "include": ART_CONTENT_INC}, pace=True)
        if j is None:
            con.commit()
            raise AuthError(f"[article] offset={off} 多次失败；已入库 {got} 条，重跑可续传")
        data = j.get("data") or []
        if not data:
            break
        for d in data:
            iid = str(d.get("id"))
            if iid not in todo or not d.get("content"):
                continue
            row = norm_item("article", d)
            row["meta_json"] = json.dumps(d, ensure_ascii=False)
            update_item_meta(con, "article", row)
            con.execute("UPDATE items SET content_kind='html', content_raw=?, fetched_at=?, "
                        "content_md=NULL, rendered_at=NULL "
                        "WHERE owner=? AND kind='article' AND id=?",
                        (d["content"], now(), proj.token, iid))
            todo.discard(iid)
            got += 1
        con.commit()
        off += limit
        if not quiet:
            log(f"[article] off={off:4d} 返回{len(data):3d} 本次{got:3d} 待补 {len(todo)}")
        if (j.get("paging") or {}).get("is_end"):
            break

    if not quiet:
        log(f"[article] 完成：本次入库 {got}，仍缺 {len(todo)}")
    return {"fetched": got, "missing": len(todo)}


def fetch_pins(proj, zh=None, quiet=False):
    """想法正文随列表下发；缺失的用详情接口补（失败不致命，下次 crawl 会再带回来）。"""
    zh = zh or Zhihu(proj.token, proj.cookie)
    con = proj.db
    todo = _todo(con, proj.token, "pin")
    if not todo:
        if not quiet:
            log("[pin] 正文齐备，跳过")
        return {"fetched": 0, "missing": 0}
    got, fails = 0, []
    for iid in todo:
        j = zh.api(f"pins/{iid}", quiet=True, pace=True)
        if not j or j.get("content") is None:
            fails.append(iid)
            continue
        con.execute("UPDATE items SET content_kind='pin_json', content_raw=?, fetched_at=?, "
                    "content_md=NULL, rendered_at=NULL, meta_json=? "
                    "WHERE owner=? AND kind='pin' AND id=?",
                    (pin_payload(j), now(),
                     json.dumps(j, ensure_ascii=False), proj.token, iid))
        con.commit()
        got += 1
        if got % 20 == 0 and not quiet:
            log(f"[pin] 已补 {got}/{len(todo)}")
    if not quiet:
        log(f"[pin] 完成：本次入库 {got}，仍缺 {len(fails)}")
    return {"fetched": got, "missing": len(fails)}


def fetch(proj, kinds=None, quiet=False):
    kinds = kinds or KINDS
    zh = Zhihu(proj.token, proj.cookie)
    res = {}
    if "answer" in kinds:
        res["answer"] = fetch_answers(proj, zh, quiet)
    if "article" in kinds:
        res["article"] = fetch_articles(proj, zh, quiet)
    if "pin" in kinds:
        res["pin"] = fetch_pins(proj, zh, quiet)
    return res


# ---------------------------------------------------------------- 抓评论

# 评论接口四个坑（2026-12 实测，别按常识改）：
#   1. 根评论每页固定 10 条：limit 传 20/30 也只回 10，翻页只能顺 paging.next 的游标
#   2. 首屏必须传 offset=""（空串）。传 0 会返回空 data 但 totals 照给，看起来像「没评论」
#   3. is_author 字段不可信：作者本人的评论也返回 False。作者身份只能拿 author.url_token
#      与条目 owner 比对（昵称兜底，兼容按昵称导入的老数据）
#   4. 楼中楼只在根评论里内联前 2 条，想要更多得逐层调 child_comment
COMMENT_RES = {"answer": "answers", "article": "articles", "pin": "pins"}
COMMENT_KINDS = ("answer", "article")     # 想法评论区默认不抓，-k pin 才抓
C_LIMIT = 10                              # 根评论每页条数（服务端固定）
C_CHILD_LIMIT = 20                        # 楼中楼每页条数

C_IMG_RE = re.compile(r"<img[^>]*>", re.I)
C_BRK_RE = re.compile(r"<br\s*/?>|</p\s*>|</div\s*>|</li\s*>", re.I)
C_TAG_RE = re.compile(r"<[^>]+>")

C_UPSERT = """
INSERT INTO comments(owner,kind,item_id,cid,parent_cid,root_cid,is_author,is_context,
                     author_name,author_token,content_html,content_text,created,
                     like_count,child_count,meta_json,fetched_at)
VALUES(:owner,:kind,:item_id,:cid,:parent_cid,:root_cid,:is_author,:is_context,
       :author_name,:author_token,:content_html,:content_text,:created,
       :like_count,:child_count,:meta_json,:fetched_at)
ON CONFLICT(item_id,cid) DO UPDATE SET
  owner=excluded.owner, kind=excluded.kind,
  parent_cid=COALESCE(excluded.parent_cid, comments.parent_cid),
  root_cid=COALESCE(excluded.root_cid, comments.root_cid),
  is_author=MAX(comments.is_author, excluded.is_author),
  is_context=MIN(comments.is_context, excluded.is_context),
  author_name=excluded.author_name, author_token=excluded.author_token,
  content_html=excluded.content_html, content_text=excluded.content_text,
  created=COALESCE(excluded.created, comments.created),
  like_count=excluded.like_count, child_count=excluded.child_count,
  meta_json=excluded.meta_json, fetched_at=excluded.fetched_at
"""


def comment_text(html):
    """评论 HTML → 纯文本：图片记成 [图片]，段落/换行保留成空行。"""
    s = C_IMG_RE.sub("[图片]", html or "")
    s = C_BRK_RE.sub("\n", s)
    s = C_TAG_RE.sub("", s)
    s = htmlmod.unescape(s)
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def _next_target(next_url):
    """把 paging.next 的完整 URL 拆成 (path, params)，保住双通道轮换与退避重试。"""
    u = urlparse(next_url)
    path = u.path.lstrip("/")
    if path.startswith("api/v4/"):
        path = path[len("api/v4/"):]
    return path, dict(parse_qsl(u.query))


def _is_author(d, owner, item_author):
    """这条评论是不是内容作者本人写的：owner 的 url_token 命中，或昵称兜底。"""
    au = d.get("author") or {}
    tok = (au.get("url_token") or "").strip()
    if tok and owner and tok == owner:
        return True
    name = (au.get("name") or "").strip()
    return bool(name and item_author and name == item_author)


def _c_row(d, owner, kind, iid, parent_cid, root_cid, is_author, is_context):
    au = d.get("author") or {}
    html = d.get("content") or ""
    return {
        "owner": owner, "kind": kind, "item_id": iid, "cid": str(d.get("id")),
        "parent_cid": str(parent_cid) if parent_cid else None, "root_cid": root_cid,
        "is_author": is_author, "is_context": is_context,
        "author_name": au.get("name") or "", "author_token": au.get("url_token") or "",
        "content_html": html, "content_text": comment_text(html),
        "created": ts(d.get("created_time")),
        "like_count": d.get("like_count") or 0,
        "child_count": d.get("child_comment_count") or 0,
        "meta_json": json.dumps(d, ensure_ascii=False), "fetched_at": now(),
    }


def _scan_child(zh, cid, child_pages):
    """翻一个楼层（楼中楼）。child_pages=None 不限页，0 表示根本不进来。

    楼中楼失败不致命：作者回复可能漏几条，但不该让整条内容算失败。
    """
    path = f"comment_v5/comment/{cid}/child_comment"
    params = {"limit": C_CHILD_LIMIT, "offset": ""}
    out, pages, seen = [], 0, set()
    while True:
        j = zh.api(path, params, pace=True, quiet=True)
        if j is None:
            return out
        data = j.get("data") or []
        out += data
        pages += 1
        pg = j.get("paging") or {}
        nxt = pg.get("next")
        if not data or pg.get("is_end") or not nxt:
            return out
        if child_pages and pages >= child_pages:
            return out
        np, nq = _next_target(nxt)
        if nq.get("offset") in seen:
            return out
        seen.add(nq.get("offset"))
        path, params = np, nq


def _floor_rows(c, owner, kind, iid, item_author, zh, child_pages):
    """一条根评论 → 要入库的行（只留作者本人的评论，外加读得懂所需的上下文）。"""
    cid = str(c.get("id") or "")
    if not cid or c.get("is_delete"):
        return []
    kids = list(c.get("child_comments") or [])
    if (c.get("child_comment_count") or 0) > len(kids) and child_pages != 0:
        kids += _scan_child(zh, cid, child_pages)
    a_root = _is_author(c, owner, item_author)
    a_kids = [k for k in kids if k.get("id") and _is_author(k, owner, item_author)]
    if not a_root and not a_kids:
        return []

    rows = []
    if a_root:
        rows.append(_c_row(c, owner, kind, iid, None, cid, 1, 0))
    elif a_kids:
        # 作者在这层回复过 → 根评论留作上下文（is_context=1），否则回复读不懂
        rows.append(_c_row(c, owner, kind, iid, None, cid, 0, 1))
    kid_ids = {str(k.get("id")) for k in a_kids if k.get("id")}
    for k in a_kids:
        # 作者常回在别人的子评论下面；那条父评论没入库时挂回根评论，
        # 否则页面上会因为「父节点不存在」被当成一条独立评论
        rep = str(k.get("reply_comment_id") or "")
        parent = rep if rep and (rep == cid or rep in kid_ids) else cid
        rows.append(_c_row(k, owner, kind, iid, parent, cid, 1, 0))
    return rows


def _scan_comments(zh, owner, kind, iid, item_author, max_pages, child_pages):
    """翻完一条内容的评论流。返回 (待入库行, 页数, 是否翻到底)。

    先在内存里收集、翻完再写库：中途断网不会留下「删了一半」的评论区。
    """
    path = f"comment_v5/{COMMENT_RES[kind]}/{iid}/root_comment"
    params = {"order_by": "score", "limit": C_LIMIT, "offset": ""}
    rows, pages, seen = {}, 0, set()
    while True:
        j = zh.api(path, params, pace=True, quiet=True)
        if j is None:
            raise AuthError(f"[{kind}] {iid} 评论接口多次失败；已完成 {pages} 页，"
                            f"重跑本命令会续传")
        data = j.get("data") or []
        for c in data:
            # 内联的前 2 条子评论会和深翻结果重叠，按 cid 去重，别把同一条算两次
            for row in _floor_rows(c, owner, kind, iid, item_author, zh, child_pages):
                rows[row["cid"]] = row
        pages += 1
        pg = j.get("paging") or {}
        nxt = pg.get("next")
        if not data or pg.get("is_end") or not nxt:
            return list(rows.values()), pages, True
        if max_pages and pages >= max_pages:
            return list(rows.values()), pages, False
        np, nq = _next_target(nxt)
        if nq.get("offset") in seen:
            return list(rows.values()), pages, True
        seen.add(nq.get("offset"))
        path, params = np, nq


def _todo_comments(con, owner, kind, force=False):
    """待抓评论的条目：有评论、且没抓过 / 上次断了 / 评论数变了（可能新增回复）。

    comment_seen 是迁移期加的列（TEXT 亲和），跟 INTEGER 的 comments 直接比会因为
    类型不同恒不相等 —— 必须 CAST，否则每次 update 都把评论区全重扫一遍。
    """
    sql = ("SELECT id, title, author, comments FROM items "
           "WHERE owner=? AND kind=? AND status='ok' AND COALESCE(comments,0)>0")
    if not force:
        sql += (" AND (comment_state IS NULL OR comment_state<>'done' "
                "OR CAST(COALESCE(comment_seen,-1) AS INTEGER)"
                "   <> CAST(COALESCE(comments,0) AS INTEGER))")
    sql += " ORDER BY COALESCE(created,0) DESC"
    return con.execute(sql, (owner, kind)).fetchall()


def fetch_comments(proj, kinds=None, zh=None, max_pages=0, child_pages=None,
                   force=False, limit_items=None, quiet=False):
    """把每条内容的「作者在评论区的讨论」抓进 comments 表。

    max_pages: 每条内容最多翻几页根评论（0 = 不限）
    child_pages: 每层楼中楼最多翻几页（None = 不限，0 = 只吃内联的前 2 条）
    断点续传：comment_state/comment_seen 记在 items 上，重跑只补没抓完的。
    """
    kinds = [k for k in (kinds or COMMENT_KINDS) if k in COMMENT_RES]
    zh = zh or Zhihu(proj.token, proj.cookie, referer_path="answers")
    return {k: _fetch_kind_comments(proj, zh, k, max_pages, child_pages,
                                    force, limit_items, quiet)
            for k in kinds}


def _fetch_kind_comments(proj, zh, kind, max_pages, child_pages, force,
                         limit_items, quiet):
    con = proj.db
    # 评论数为 0 的直接记账走人：这类条目占了近一半，逐条去问白等 1~2 秒不值得
    marked = con.execute(
        "UPDATE items SET comment_state='none', comment_seen=COALESCE(comments,0), "
        "comment_saved=0, comment_scan_at=? "
        "WHERE owner=? AND kind=? AND status='ok' AND COALESCE(comments,0)=0 "
        "AND COALESCE(comment_state,'')<>'none'",
        (now(), proj.token, kind)).rowcount
    con.commit()
    if marked and not quiet:
        log(f"[{kind}] {marked} 条本来就没有评论，记为 none")

    todo = _todo_comments(con, proj.token, kind, force)
    if limit_items:
        todo = todo[:limit_items]
    if not todo:
        if not quiet:
            log(f"[{kind}] 评论已齐备，跳过")
        return {"items": 0, "saved": 0, "pages": 0, "missing": 0}

    saved_total, pages_total, missing = 0, 0, 0
    for i, r in enumerate(todo, 1):
        iid = r["id"]
        try:
            rows, pages, done = _scan_comments(zh, proj.token, kind, iid,
                                               r["author"] or "", max_pages, child_pages)
        except KeyboardInterrupt:
            con.execute("UPDATE items SET comment_state='partial', comment_scan_at=? "
                        "WHERE owner=? AND kind=? AND id=?",
                        (now(), proj.token, kind, iid))
            con.commit()
            raise

        for row in rows:
            con.execute(C_UPSERT, row)
        if done:
            keep = [(x["cid"]) for x in rows]
            if keep:
                ph = ",".join("?" * len(keep))
                con.execute(f"DELETE FROM comments WHERE kind=? AND item_id=? "
                            f"AND cid NOT IN ({ph})", [kind, iid, *keep])
            else:
                # 作者把自己所有评论都删了 → 这条内容的评论区清空
                con.execute("DELETE FROM comments WHERE kind=? AND item_id=?", (kind, iid))
        auth_n = sum(1 for x in rows if x["is_author"])
        con.execute("UPDATE items SET comment_state=?, comment_seen=?, comment_saved=?, "
                    "comment_scan_at=? WHERE owner=? AND kind=? AND id=?",
                    ("done" if done else "partial", r["comments"], auth_n, now(),
                     proj.token, kind, iid))
        con.commit()
        saved_total += auth_n
        pages_total += pages
        if not done:
            missing += 1
        if not quiet:
            log(f"[{kind}] {i:>4}/{len(todo)}  {iid}  {pages:>3} 页 · "
                f"作者评论 {auth_n:>2} 条  {(r['title'] or '')[:34]}")

    if not quiet:
        log(f"[{kind}] 评论完成：{len(todo)} 条内容 / {pages_total} 页请求 / "
            f"入库作者评论 {saved_total} 条"
            + (f"（{missing} 条未翻到底，重跑会续）" if missing else ""))
    return {"items": len(todo), "saved": saved_total, "pages": pages_total,
            "missing": missing}


# ---------------------------------------------------------------- 增量 diff

def diff(proj, quiet=False):
    """拿 items_snapshot（上一次枚举前的状态）与当前 items 比对。

    依据 `seen_run` 区分「本次枚举到」与「消失」，依据 `updated` 发现静默编辑。
    """
    con = proj.db
    snap = {r["kind"] + ":" + r["id"]: dict(r)
            for r in con.execute("SELECT * FROM items_snapshot WHERE owner=?",
                                 (proj.token,))}
    cur = {r["kind"] + ":" + r["id"]: dict(r)
           for r in con.execute("SELECT * FROM items WHERE owner=?", (proj.token,))}

    added = [k for k in cur if k not in snap and cur[k]["seen_run"] is not None]
    gone = [k for k in snap if k not in cur and snap[k]["status"] == "ok"]
    changed = [k for k in snap
               if k in cur and snap[k]["updated"] != cur[k]["updated"]
               and cur[k]["seen_run"] is not None]
    # 只更新了元数据但正文还没抓的，也算待抓
    changed = changed or []
    res = {}
    for kind in KINDS:
        a = sorted([k for k in added if k.startswith(kind + ":")],
                   key=lambda k: -(cur[k]["updated"] or 0))
        g = sorted([k for k in gone if k.startswith(kind + ":")])
        c = sorted([k for k in changed if k.startswith(kind + ":")])
        res[kind] = {"added": [k.split(":", 1)[1] for k in a],
                     "gone": [k.split(":", 1)[1] for k in g],
                     "changed": [k.split(":", 1)[1] for k in c],
                     "old_total": sum(1 for k in snap if k.startswith(kind + ":")),
                     "new_total": sum(1 for k in cur if k.startswith(kind + ":"))}
        if not quiet:
            log(f"== {KIND_CN[kind]}: 旧 {res[kind]['old_total']} → 新 "
                f"{res[kind]['new_total']} | 新增 {len(a)} 消失 {len(g)} 有编辑 {len(c)}")
            for k in a[:20]:
                log(f"   + {k.split(':')[1]}  {(cur[k]['title'] or '')[:45]}")
            if len(a) > 20:
                log(f"   + ... 其余 {len(a)-20} 条")
            for k in g:
                log(f"   - {k.split(':')[1]}  {(snap[k]['title'] or '')[:45]}")
            for k in c:
                log(f"   ~ {k.split(':')[1]}  {snap[k]['updated']} -> {cur[k]['updated']}")
    return res


def mark_gone(proj, res):
    """本次枚举未出现、且上次是 ok 的条目，标记为 gone（保留正文，不删）。"""
    n = 0
    for kind in KINDS:
        for iid in res[kind]["gone"]:
            proj.db.execute("UPDATE items SET status='gone' "
                            "WHERE owner=? AND kind=? AND id=?",
                            (proj.token, kind, iid))
            n += 1
    proj.db.commit()
    return n


def invalidate_changed(proj, res):
    """被编辑过的条目清空正文，让 fetch 重新拉。"""
    n = 0
    for kind in KINDS:
        for iid in res[kind]["changed"]:
            proj.db.execute(
                "UPDATE items SET content_raw=NULL, content_md=NULL, rendered_at=NULL "
                "WHERE owner=? AND kind=? AND id=?", (proj.token, kind, iid))
            n += 1
    proj.db.commit()
    return n


def summary(proj):
    c = counts(proj.db, proj.token)
    return {k: c[k] for k in KINDS}
