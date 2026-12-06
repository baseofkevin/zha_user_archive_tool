#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""迁移层：把旧的「md 目录树 + _raw 缓存」项目一次性灌进 archive.db。

旧项目结构（5 个历史归档都是这个形状）：
    zhihu-<token>/
      answers/0001-<标题>.md + 0001-<标题>.assets/
      posts/  pins/  index.md  index.html
      _raw/ids_{answers,articles,pins}.json     ({id: item} 的 dict，不是 list)
      _raw/content_answers|content_articles|content_pins/{id}.json
      .secrets/cookie.txt

迁移原则：
  - **不删除、不移动**旧文件（用户数据，只读）
  - md 正文直接作为 content_md（比重新渲染快，且保留历史排版）
  - md 引用的本地图片按 sha1 入 BLOB，引用改写为 zhimg:<sha1>.<ext>
  - _raw 里的原始 JSON 作为 content_raw，供以后重新渲染
  - 迁完自动跑一遍 verify
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from zha_core import (DB_PATH, KINDS, LEGACY_DIR, OUT_DIR, TOOL_VERSION, Project,
                      guess_token_from_dir, log, meta_set, norm_item, now, pin_payload,
                      update_item_meta, upsert_item)

RE_FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
RE_REF = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
EXT_OK = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")


def load_items(path):
    """旧 ids_*.json 的 items 是 dict；兼容 list。"""
    with open(path, encoding="utf-8") as f:
        j = json.load(f)
    items = j.get("items") if isinstance(j, dict) else j
    if isinstance(items, dict):
        return list(items.values())
    return list(items or [])


def parse_md(path):
    """拆 front-matter 与正文。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    fm = {}
    m = RE_FM.match(text)
    if not m:
        return {}, text
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if v.startswith('"'):
            try:
                v = json.loads(v)
            except Exception:
                v = v.strip('"')
        else:
            v = v.strip("'")
        fm[k.strip()] = v
    return fm, text[m.end():]


def import_images(md_dir, asset_dir):
    """把 .assets/ 下的图片入 BLOB，返回 {文件名: (sha1, ext)}。"""
    mapping = {}
    if not os.path.isdir(asset_dir):
        return mapping
    for fn in os.listdir(asset_dir):
        p = os.path.join(asset_dir, fn)
        if not os.path.isfile(p):
            continue
        ext = os.path.splitext(fn)[1].lower()
        if ext not in EXT_OK:
            continue
        try:
            data = open(p, "rb").read()
        except OSError:
            continue
        sha1 = hashlib.sha1(data).hexdigest()
        mapping[fn] = (sha1, ext, data)
    return mapping


def rewrite_refs(body, md_dir, mapping):
    """把 md 里的本地图片路径改写为 zhimg:<sha1>.<ext>，返回 (新正文, [(idx, sha1, url)])。"""
    ordered = []
    idx = 0

    def sub(m):
        nonlocal idx
        alt, ref = m.group(1), m.group(2).strip()
        if ref.startswith("http") or ref.startswith("zhimg:"):
            if ref.startswith("zhimg:"):
                mm = re.match(r"^zhimg:([0-9a-f]{40})(.*)$", ref)
                if mm:
                    idx += 1
                    ordered.append((idx, mm.group(1), ""))
            return m.group(0)
        fn = os.path.basename(ref.split("?")[0])
        got = mapping.get(fn)
        if not got:
            return m.group(0)
        sha1, ext, _ = got
        idx += 1
        ordered.append((idx, sha1, ref))
        return f"![{alt}](zhimg:{sha1}{ext})"

    return RE_REF.sub(sub, body), ordered


def run(proj, legacy_root, dry_run=False, quiet=False):
    con = proj.db
    raw = os.path.join(legacy_root, "_raw")
    counts = {"meta": 0, "content": 0, "md": 0, "images": 0, "skipped_md": 0}
    all_images = {}          # sha1 -> (ext, data, url)
    missing = {k: [] for k in KINDS}

    # 1) 元数据（_raw/ids_*.json）
    for kind in KINDS:
        p = os.path.join(raw, f"ids_{LEGACY_DIR[kind]}.json")
        if not os.path.exists(p):
            if not quiet:
                log(f"[import] 缺 {os.path.relpath(p, legacy_root)}，跳过该 kind")
            continue
        items = load_items(p)
        for d in items:
            row = norm_item(kind, d)
            if not row["id"] or row["id"] == "None":
                continue
            row["meta_json"] = json.dumps(d, ensure_ascii=False)
            if not dry_run:
                upsert_item(con, proj.token, kind, row, None)
            counts["meta"] += 1
        con.commit()
        if not quiet:
            log(f"[import] {LEGACY_DIR[kind]}: 元数据 {len(items)} 条")

    # 2) 原始正文（_raw/content_*）
    for kind in KINDS:
        cdir = os.path.join(raw, f"content_{LEGACY_DIR[kind]}")
        if not os.path.isdir(cdir):
            continue
        n_kind = 0
        for fn in os.listdir(cdir):
            if not fn.endswith(".json"):
                continue
            iid = fn[:-5]
            p = os.path.join(cdir, fn)
            try:
                d = json.load(open(p, encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            row = norm_item(kind, d)
            row["id"] = row["id"] if row["id"] != "None" else iid
            row["meta_json"] = json.dumps(d, ensure_ascii=False)
            if kind == "pin":
                ck, craw = "pin_json", pin_payload(d)
            else:
                craw = d.get("content")
                if not craw:
                    missing[kind].append(iid)
                    continue
                ck = "html"
            if dry_run:
                counts["content"] += 1
                n_kind += 1
                continue
            if con.execute("SELECT 1 FROM items WHERE owner=? AND kind=? AND id=?",
                           (proj.token, kind, iid)).fetchone():
                update_item_meta(con, kind, row)
            else:
                upsert_item(con, proj.token, kind, row, None,
                            content_kind=ck, content_raw=craw)
                update_item_meta(con, kind, row)
            con.execute("UPDATE items SET content_kind=?, content_raw=?, fetched_at=? "
                        "WHERE kind=? AND id=?", (ck, craw, now(), kind, iid))
            counts["content"] += 1
            n_kind += 1
        con.commit()
        if not quiet:
            log(f"[import] content_{LEGACY_DIR[kind]}: 原始正文 {n_kind} 条")

    # 3) md 目录树 → content_md + 图片 BLOB
    for kind in KINDS:
        mdir = os.path.join(legacy_root, OUT_DIR[kind])
        if not os.path.isdir(mdir):
            continue
        n = 0
        for fn in sorted(os.listdir(mdir)):
            if not fn.endswith(".md"):
                continue
            p = os.path.join(mdir, fn)
            fm, body = parse_md(p)
            iid = str(fm.get("id") or "").strip()
            if not iid:
                counts["skipped_md"] += 1
                continue
            base = fn[:-3]
            mapping = import_images(mdir, os.path.join(mdir, base + ".assets"))
            for fn2, (sha1, ext, data) in mapping.items():
                all_images[sha1] = (ext, data)
            new_body, refs = rewrite_refs(body, mdir, mapping)
            # 旧 md 的正文明细：front-matter 之后先有一行 `# 标题`，与 items.title 重复 → 去掉
            title = (fm.get("title") or "").strip()
            lines = new_body.lstrip("\n").split("\n", 1)
            if title and lines and lines[0].strip() == f"# {title}":
                new_body = lines[1] if len(lines) > 1 else ""
            if dry_run:
                counts["md"] += 1
                counts["images"] += len(mapping)
                n += 1
                continue
            ex = con.execute("SELECT 1 FROM items WHERE owner=? AND kind=? AND id=?",
                             (proj.token, kind, iid)).fetchone()
            if not ex:
                upsert_item(con, proj.token, kind, {
                    "id": iid, "title": fm.get("title") or "", "url": fm.get("url") or "",
                    "question_id": "", "author": "",
                    "created": _int(fm.get("created")), "updated": _int(fm.get("updated")),
                    "voteup": _int(fm.get("voteup_count")), "comments": _int(fm.get("comment_count")),
                    "excerpt": "", "meta_json": None,
                }, None)
            body_clean = new_body.strip()
            con.execute("UPDATE items SET content_md=?, md_chars=?, rendered_at=?, "
                        "title=CASE WHEN COALESCE(title,'')='' THEN ? ELSE title END, "
                        "url=CASE WHEN COALESCE(url,'')='' THEN ? ELSE url END "
                        "WHERE kind=? AND id=?",
                        (body_clean, len(body_clean), now(),
                         fm.get("title") or "", fm.get("url") or "", kind, iid))
            con.execute("DELETE FROM item_images WHERE kind=? AND id=?", (kind, iid))
            for idx, sha1, ref in refs:
                con.execute("INSERT OR REPLACE INTO item_images(kind,id,idx,sha1,url) "
                            "VALUES(?,?,?,?,?)", (kind, iid, idx, sha1, ref))
            counts["md"] += 1
            counts["images"] += len(mapping)
            n += 1
            if n % 40 == 0:
                con.commit()
                if not quiet:
                    log(f"  [{kind}] 已迁移 {n} 个 md")
        con.commit()
        if not quiet:
            log(f"[import] {OUT_DIR[kind]}: {n} 个 md")

    # 4) 图片 BLOB
    if not dry_run and all_images:
        for i, (sha1, (ext, data)) in enumerate(all_images.items(), 1):
            con.execute("INSERT OR IGNORE INTO images(sha1,ext,mime,size,url,data,added_at) "
                        "VALUES(?,?,?,?,?,?,?)", (sha1, ext, "", len(data), "", data, now()))
            if i % 50 == 0:
                con.commit()
                if not quiet:
                    log(f"  图片入库 {i}/{len(all_images)}")
        con.commit()

    if not dry_run:
        _fill_member(con, proj, legacy_root)
        meta_set(con, "token", proj.token)
        meta_set(con, "imported_from", legacy_root)
        meta_set(con, "imported_at", now())
        meta_set(con, "schema_version", TOOL_VERSION)
        con.commit()

    if not quiet:
        log(f"[import] 完成：元数据 {counts['meta']} / 原始正文 {counts['content']} / "
            f"md {counts['md']} / 图片 {len(all_images)}"
            + (f" / 跳过无 id 的 md {counts['skipped_md']}" if counts["skipped_md"] else ""))
        for kind, lst in missing.items():
            if lst:
                log(f"  [注意] {kind} 有 {len(lst)} 条缺原始正文，可稍后 crawl+fetch 补齐")
    return counts


RE_TITLE = re.compile(r"^#\s+(.*?)（([A-Za-z0-9_\-]+)）")


def _fill_member(con, proj, legacy_root):
    """从旧 index.md 的一级标题（`# 老隐蔽（31-...）知乎内容归档`）补昵称。"""
    name = ""
    p = os.path.join(legacy_root, "index.md")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            m = RE_TITLE.match(f.readline().strip())
            if m:
                name = m.group(1).strip()
    cnt = {k: con.execute("SELECT COUNT(*) c FROM items "
                          "WHERE owner=? AND kind=? AND status='ok'",
                          (proj.token, k)).fetchone()["c"] for k in KINDS}
    con.execute("""
        INSERT INTO members(token,name,headline,url,answer_count,articles_count,
                            pins_count,follower_count,checked_at)
        VALUES(?,?,?,?,?,?,?,NULL,?)
        ON CONFLICT(token) DO UPDATE SET
          name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE members.name END,
          answer_count=excluded.answer_count, articles_count=excluded.articles_count,
          pins_count=excluded.pins_count
    """, (proj.token, name, "", f"https://www.zhihu.com/people/{proj.token}",
          cnt["answer"], cnt["article"], cnt["pin"], now()))


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def build_project(legacy_root, token=None, db_path=None):
    legacy_root = os.path.abspath(legacy_root)
    tok = (token or guess_token_from_dir(legacy_root)
           or open(os.path.join(legacy_root, ".secrets", "token.txt"),
                   encoding="utf-8").read().strip()
           if os.path.exists(os.path.join(legacy_root, ".secrets", "token.txt")) else token)
    tok = token or guess_token_from_dir(legacy_root) or tok
    if not tok:
        raise SystemExit(f"!! 无法从目录名推断 token，请用 -t 指定：{legacy_root}")
    db = db_path or DB_PATH          # 统一进工具自带的 data/archive.db
    p = Project(legacy_root, tok, "", db_path=db)
    p.create_db = True
    return p
