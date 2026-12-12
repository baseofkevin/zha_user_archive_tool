#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验与统计：全部基于库内数据，不依赖磁盘 md 目录。

八项检查（任何一项 FAIL 都返回退出码 3，便于 CI / 定时任务判断）：
  1. 正文缺失        content_raw 有值但 content_md 为空
  2. 正文截断嫌疑    回答正文去标签后长度 < excerpt 长度
  3. 图片引用兑现    每个 zhimg: 引用都能在 item_images 找到对应行
  4. 图片 BLOB 完整  item_images.sha1 都能在 images 找到且 data 非空
  5. 远端图链        content_md 里不允许 http(s):// 直链图片
  6. 公式残留        content_md 里不允许 equation 图片
  7. 编号/ID 完整    每条 items 都有 kind/id/title（pins 允许标题为空）
  8. 悬空图片        引用了 images 里不存在的 sha1
"""
from __future__ import annotations

import re

from zha_core import KIND_CN, KINDS, log

TAG_RE = re.compile(r"<[^>]+>")
REF_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
ZHIMG_RE = re.compile(r"^zhimg:([0-9a-f]{40})(\.[a-z0-9]+)?$")


NOISE_RE = re.compile(r"\[图片\]|\[视频\]|\[动图\]|\[截图\]|…+|\.\.\.")


def _strip_tags(s):
    """去标签 + 去空格 + 去「[图片]」「……」这类摘要占位噪声，用于长度对照。"""
    s = TAG_RE.sub(" ", s or "")
    s = NOISE_RE.sub("", s)
    return re.sub(r"\s+", "", s)


def verify(proj, quiet=False, fix=False):
    con = proj.db
    issues = {"missing_md": [], "truncated": [], "bad_ref": [], "bad_blob": [],
              "remote_ref": [], "equation": [], "bad_row": [], "orphan_ref": []}
    stats = {"items": {}, "refs": 0, "images_used": set(), "chars": 0}

    valid_sha = {r["sha1"] for r in con.execute("SELECT sha1 FROM images")}
    with_data = {r["sha1"] for r in con.execute(
        "SELECT sha1 FROM images WHERE data IS NOT NULL AND size>0")}

    for kind in KINDS:
        rows = con.execute(
            "SELECT id,title,url,content_kind,content_raw,content_md,excerpt,status "
            "FROM items WHERE owner=? AND kind=? ORDER BY id",
            (proj.token, kind)).fetchall()
        stats["items"][kind] = len(rows)
        item_sha = {r["sha1"] for r in con.execute(
            "SELECT ii.sha1 FROM item_images ii JOIN items i "
            "ON i.kind=ii.kind AND i.id=ii.id WHERE i.owner=? AND ii.kind=?",
            (proj.token, kind))}
        for r in rows:
            iid = r["id"]
            if not iid or (kind in ("answer", "article") and not (r["title"] or "").strip()):
                issues["bad_row"].append(f"{kind}/{iid} 标题或 ID 缺失")
            raw_has = bool(r["content_raw"])
            if raw_has and not (r["content_md"] or "").strip():
                issues["missing_md"].append(f"{kind}/{iid}")
            if kind == "answer" and raw_has and r["excerpt"]:
                # 列表接口的 excerpt 带「[图片]」「……」等占位噪声，长度不可能严格相等；
                # 只有正文显著短于摘要（<70% 且差 >30 字）才算截断嫌疑。
                clean, exc = _strip_tags(r["content_raw"]), _strip_tags(r["excerpt"])
                if len(exc) > 30 and len(clean) < len(exc) * 0.7:
                    issues["truncated"].append(
                        f"{kind}/{iid} 正文{len(clean)} < 摘要{len(exc)}")
            md = r["content_md"] or ""
            stats["chars"] += len(md)
            for ref in REF_RE.findall(md):
                stats["refs"] += 1
                if ref.startswith("http"):
                    issues["remote_ref"].append(f"{kind}/{iid} {ref[:60]}")
                    continue
                if "equation" in ref:
                    issues["equation"].append(f"{kind}/{iid} {ref[:60]}")
                    continue
                m = ZHIMG_RE.match(ref)
                if not m:
                    issues["bad_ref"].append(f"{kind}/{iid} {ref[:60]}")
                    continue
                sha = m.group(1)
                stats["images_used"].add(sha)
                if sha not in item_sha:
                    issues["bad_ref"].append(f"{kind}/{iid} 引用未登记 {sha[:10]}")
                if sha not in valid_sha:
                    issues["orphan_ref"].append(f"{kind}/{iid} {sha[:10]}")
                elif sha not in with_data:
                    issues["bad_blob"].append(f"{kind}/{iid} {sha[:10]} BLOB 空")

    # 账面数对照（只做提示，不计失败）
    mem = con.execute("SELECT * FROM members WHERE token=?", (proj.token,)).fetchone()
    book = {}
    if mem:
        book = {"answer": mem["answer_count"], "article": mem["articles_count"],
                "pin": mem["pins_count"]}

    img_count, img_bytes = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM images").fetchone()[:2]
    gone = con.execute("SELECT COUNT(*) c FROM items WHERE owner=? AND status='gone'",
                       (proj.token,)).fetchone()["c"]
    used = len(stats["images_used"])

    hard_fail = [k for k in issues if issues[k]]
    ok = not hard_fail

    if not quiet:
        from zha_core import human
        log("=== 校验 ===")
        for kind in KINDS:
            b = book.get(kind)
            n = stats["items"][kind]
            note = ""
            if b is not None:
                note = f"（账面 {b}，差 {b - n}）" if b != n else "（与账面一致）"
            log(f"  {KIND_CN[kind]:<3} {n:>5} 条{note}")
        log(f"  正文合计 {stats['chars']:,} 字 / 图片引用 {stats['refs']} 处")
        log(f"  图片库 {img_count} 张，{human(img_bytes)}，被 {used} 张引用"
            + (f"，已消失条目 {gone} 条（正文保留）" if gone else ""))
        for key, label in (("bad_row", "条目字段缺失"), ("missing_md", "正文未渲染"),
                           ("truncated", "正文截断嫌疑"), ("bad_ref", "图片引用异常"),
                           ("orphan_ref", "悬空图片引用"), ("bad_blob", "图片 BLOB 空"),
                           ("remote_ref", "远端图链"), ("equation", "公式图片残留")):
            lst = issues[key]
            log(f"  {'✓' if not lst else '✗'} {label}: {len(lst)}")
            for x in lst[:5]:
                log(f"      - {x}")
            if len(lst) > 5:
                log(f"      - ... 其余 {len(lst)-5} 条")
        log("=== 校验" + ("通过 ===" if ok else f"未通过：{len(hard_fail)} 类问题 ==="))
    return {"ok": ok, "issues": issues, "stats": stats, "book": book,
            "images": {"count": img_count, "bytes": img_bytes, "used": used},
            "gone": gone}


def stats(proj, quiet=False):
    con = proj.db
    mem = con.execute("SELECT * FROM members WHERE token=?", (proj.token,)).fetchone()
    out = {"token": proj.token, "db": proj.db_path,
           "db_size": __import__("os").path.getsize(proj.db_path), "kinds": {}}
    if mem:
        out["member"] = {"name": mem["name"], "headline": mem["headline"],
                         "answer_count": mem["answer_count"],
                         "articles_count": mem["articles_count"],
                         "pins_count": mem["pins_count"],
                         "follower_count": mem["follower_count"],
                         "checked_at": mem["checked_at"]}
    for kind in KINDS:
        r = con.execute("""
            SELECT COUNT(*) n,
                   SUM(CASE WHEN content_md IS NOT NULL AND content_md<>'' THEN 1 ELSE 0 END) md,
                   SUM(CASE WHEN status='gone' THEN 1 ELSE 0 END) gone,
                   MIN(created) mn, MAX(created) mx, SUM(md_chars) chars
            FROM items WHERE owner=? AND kind=?""", (proj.token, kind)).fetchone()
        out["kinds"][kind] = {"items": r["n"] or 0, "rendered": r["md"] or 0,
                              "gone": r["gone"] or 0, "chars": r["chars"] or 0,
                              "first": r["mn"], "last": r["mx"]}
    img = con.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM images").fetchone()
    out["images"] = {"count": img["n"], "bytes": img["b"]}
    cm = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(is_author),0) a, "
        "COUNT(DISTINCT item_id) its FROM comments WHERE owner=?",
        (proj.token,)).fetchone()
    out["comments"] = {"rows": cm["n"] or 0, "author": cm["a"] or 0,
                       "items": cm["its"] or 0}
    run = con.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if run:
        out["last_run"] = {"cmd": run["cmd"], "started": run["started"],
                           "finished": run["finished"], "status": run["status"]}
    if not quiet:
        import datetime as dt
        from zha_core import human
        m = out.get("member") or {}
        log(f"项目 {proj.root}")
        log(f"用户 {m.get('name','?')}（{proj.token}）"
            f"{'  ' + m['headline'] if m.get('headline') else ''}")
        log(f"数据库 {out['db']}  {human(out['db_size'])}")
        for kind in KINDS:
            k = out["kinds"][kind]
            rng = ""
            if k["first"]:
                rng = (f"  {dt.datetime.fromtimestamp(k['first']).strftime('%Y-%m-%d')}"
                       f" ~ {dt.datetime.fromtimestamp(k['last']).strftime('%Y-%m-%d')}")
            log(f"  {KIND_CN[kind]:<3} {k['items']:>5} 条 已渲染 {k['rendered']:>5}"
                f" {k['chars']:>9,} 字{rng}"
                + (f"  已消失 {k['gone']}" if k["gone"] else ""))
        log(f"  图片 {out['images']['count']} 张 {human(out['images']['bytes'])}")
        c = out["comments"]
        if c["rows"]:
            log(f"  评论 作者本人 {c['author']} 条（共 {c['rows']} 行，"
                f"覆盖 {c['items']} 条内容）")
        if out.get("last_run"):
            lr = out["last_run"]
            log(f"  最近运行 {lr['cmd']} @ {lr['started']} → {lr['status']}")
    return out
