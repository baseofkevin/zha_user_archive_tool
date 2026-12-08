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

import json
import random
import time

from zha_core import (AuthError, KIND_CN, KINDS, Zhihu, counts, deleted_ids, log,
                     norm_item, now, pin_payload, upsert_item, update_item_meta)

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
