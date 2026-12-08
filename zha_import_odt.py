#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 OpenDocument 文本（.odt）导入内容 → archive.db。

适用场景：手里是「一位作者的若干条帖子」的 odt 汇编（WPS / LibreOffice 转存、
从网页或客户端整段粘贴而来），没有 docx 导出包那种「作者 / 日期 / 知乎链接」
元数据，只有逐段正文：

    <文件>.odt
      第 1 段        作者名（当作账号名，不计入内容）
      第 2..N 段     一条内容一段（长帖整段，短帖一行）

设计要点：
  - **纯 stdlib 解析**（zip + ElementTree），不装 odfpy / python-docx
  - 段内图片按 sha1 入 BLOB，正文引用写成 `zhimg:<sha1>.<ext>`（与 docx 导入一致）
  - 文内没有真实 id → 稳定合成 id（`odt-<正文 sha1 前 12 位>`），重跑不会重复
  - **重复内容不入库**：正文指纹一致 / 一段被库内正文包含 / 相似度 ≥0.85，
    三者任一命中即跳过并打印原因；批内同样去重
  - 没有日期：created / updated 留空，标题取首句
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from difflib import SequenceMatcher
from xml.etree import ElementTree as ET

from zha_core import log, now
from zha_import_docx import (MIME, EXT_ALIAS, db_fingerprints, fingerprint,
                            normalize, refresh_member)

T = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
D = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"
OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
XL = "{http://www.w3.org/1999/xlink}href"

ID_PREFIX = "odt-"
SIM_THRESHOLD = 0.85      # 近似重复的相似度阈值
MIN_LEN = 25              # 太短的段落不做「包含」判定（避免误杀）


# ---------------------------------------------------------------- odt 解析

def _segments(p):
    """按文档顺序拆一段 → [('t', 文本) | ('img', href)]。"""
    out = []

    def walk(el):
        tag = el.tag
        if tag == D + "image":
            href = el.get(XL) or ""
            if href:
                out.append(("img", href))
        elif tag == T + "s":                       # 连续空格
            out.append(("t", " " * int(el.get(T + "c") or 1)))
        elif tag == T + "tab":
            out.append(("t", " "))
        elif tag == T + "line-break":
            out.append(("t", "\n"))
        elif el.text:
            out.append(("t", el.text))
        for ch in el:
            walk(ch)
            if ch.tail:
                out.append(("t", ch.tail))

    walk(p)
    return out


def _read_media(z, href):
    """包内图片路径 → (sha1, ext, data)；不认识的格式返回 None。"""
    name = href.lstrip("./")
    try:
        data = z.read(name)
    except KeyError:
        return None
    ext = os.path.splitext(name)[1].lower()
    ext = EXT_ALIAS.get(ext, ext)
    if ext not in MIME:
        return None
    return hashlib.sha1(data).hexdigest(), ext, data


def read_odt(path):
    """odt → (段落列表 [(文本, [(sha1, ext)])], 图片表 {sha1: (ext, data)})。"""
    z = zipfile.ZipFile(path)
    root = ET.fromstring(z.read("content.xml"))
    body = root.find("office:body/office:text",
                     {"office": OFFICE.strip("{}"), "text": T.strip("{}")})
    if body is None:
        z.close()
        return [], {}

    paras, blobs = [], {}
    for p in body.iter(T + "p"):
        text, imgs = [], []
        for kind, val in _segments(p):
            if kind == "t":
                text.append(val)
            else:
                got = _read_media(z, val)
                if got:
                    blobs[got[0]] = (got[1], got[2])
                    imgs.append((got[0], got[1]))
        s = "".join(text).strip()
        s = re.sub(r"[ \t]+\n", "\n", s)
        if s or imgs:
            paras.append((s, imgs))
    z.close()
    return paras, blobs


# ---------------------------------------------------------------- 拆条

def _img_md(sha1, ext):
    return f"![](zhimg:{sha1}{ext})"


def pick_title(text, limit=60):
    """首句作标题：优先句末标点，其次窗口内最后一个逗号，最后才硬截（不切英文词）。"""
    text = (text or "").strip()
    line = text.splitlines()[0].strip() if text else ""
    if not line:
        return ""
    head = line[:limit]
    m = re.search(r"[。！？!?；;]", head)
    if m and m.end() >= 10:
        return head[:m.end()].strip()
    cuts = [c.start() for c in re.finditer(r"[，,、：:]", head) if 14 <= c.start() <= limit - 4]
    if cuts and len(line) > limit:
        return line[:max(cuts)].strip()
    if len(line) > limit:
        if head[-1].isalnum() and line[limit].isalnum():
            sp = head.rfind(" ")
            if sp > limit // 2:
                head = head[:sp]
        return head.strip()
    return line


def _author_of(paras):
    """首段若短且不带标点，视作作者名（文档标题行）。"""
    if not paras:
        return "", paras
    t0 = (paras[0][0] or "").strip()
    if 0 < len(t0) <= 20 and not re.search(r"[。！？，,；;.!?、]", t0) \
            and not paras[0][1]:
        return t0, paras[1:]
    return "", paras


def collect_file(path, kind="article", quiet=False):
    """解析单个 odt → 条目列表（不写库）。"""
    paras, blobs = read_odt(path)
    author, rest = _author_of(paras)
    stem = os.path.splitext(os.path.basename(path))[0]

    # 图片常单独占一段（“先看这张图：”后面跟一张图）：并入相邻的正文段，
    # 否则会多出「只有一张图」的空条目
    merged = []
    for text, imgs in rest:
        if text:
            merged.append([text, list(imgs)])
        elif merged:
            merged[-1][1].extend(imgs)          # 归到上一段
        elif imgs:
            merged.append(["", list(imgs)])     # 首段就是图，保留
    rest = [(t, imgs) for t, imgs in merged]

    docs = []
    for text, imgs in rest:
        lines = [text] if text else []
        for sha1, ext in imgs:
            lines.append(_img_md(sha1, ext))
        body = "\n\n".join(x for x in lines if x).strip()
        if not body:
            continue
        norm_body = normalize(re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body))
        if not norm_body and not imgs:
            continue
        d = {
            "kind": kind,
            "title": pick_title(text),
            "date": "",
            "url": "",
            "author": author,
            "body_md": body,
            "plain": text,
            "images": {s: blobs[s] for s, _ in imgs if s in blobs},
            "source": os.path.basename(path),
            "stem": stem,
            "owner": author or stem,
            "id": ID_PREFIX + hashlib.sha1(norm_body.encode("utf-8")).hexdigest()[:12],
            "real": False,
            "fingerprint": fingerprint(body, list(dict.fromkeys(s for s, _ in imgs))),
            "norm_title": normalize(pick_title(text)),
        }
        d["norm_body"] = norm_body
        docs.append(d)
    if not quiet:
        log(f"[scan] {os.path.basename(path)}" +
            (f"（作者：{author}）" if author else "") + f" → {len(docs)} 条")
    return docs


# ---------------------------------------------------------------- 去重

def _db_texts(con, owner=""):
    """库内已渲染正文 → [(kind, id, title, 归一化正文)]，可按账号收窄。"""
    sql = "SELECT kind,id,title,owner,COALESCE(content_md,'') md FROM items"
    params = ()
    if owner:
        sql += " WHERE owner=?"
        params = (owner,)
    out = []
    for r in con.execute(sql, params):
        n = normalize(re.sub(r"!\[[^\]]*\]\([^)]*\)", "", r["md"]))
        if n:
            out.append((r["kind"], r["id"], r["title"] or "", n, r["owner"]))
    return out


def _contains(outer, inner):
    """inner 是否是 outer 的一段（太短的不判，避免误杀）。"""
    return len(inner) >= MIN_LEN and inner in outer


def dedupe_docs(docs, con, owner="", sim=SIM_THRESHOLD, quiet=False):
    """挑出重复项：同 id / 指纹一致 / 被库内正文包含 / 近似重复。"""
    existing_ids = {(r["kind"], r["id"]) for r in
                    con.execute("SELECT kind,id FROM items")}
    db_fp = db_fingerprints(con)
    db_norm = _db_texts(con)
    db_norm_owner = [x for x in db_norm if owner and x[4] == owner] if owner else db_norm

    kept, skipped = [], []
    batch_fp, batch_norm = {}, []

    for d in docs:
        n = d["norm_body"]
        if (d["kind"], d["id"]) in existing_ids:
            skipped.append((d, "库里已有同 ID"))
            continue
        fp = d["fingerprint"]
        if fp in db_fp:
            k, i, t = db_fp[fp]
            skipped.append((d, f"正文与库里已有内容完全一致（{k}/{i} {t[:20]}）"))
            continue
        if fp in batch_fp:
            skipped.append((d, f"与本批 {batch_fp[fp]['id']} 正文完全一致"))
            continue

        # 1) 与库内正文比对：
        #    n 是某条的片段 → 重复；某条是 n 的片段且 n 明显更长 → n 是更完整的版本，照常入库
        dup, frags = None, []
        for k, i, t, dn, _o in db_norm:
            if _contains(dn, n):
                dup = f"正文是库里 {k}/{i} 的一段（{t[:20]}）"
                break
            if _contains(n, dn):
                frags.append((k, i, t, dn))
        if dup:
            skipped.append((d, dup))
            continue
        if frags and len(n) < 1.3 * max(len(f[3]) for f in frags):
            k, i, t, _dn = frags[0]
            skipped.append((d, f"正文与库里 {k}/{i} 基本一致（{t[:20]}）"))
            continue

        # 2) 与本批已保留的条目比对，规则同上；n 更完整时顶掉旧的短版本
        dup, supers = None, []
        for b in batch_norm:
            if _contains(b[3], n):
                dup = f"正文是本批 {b[1]} {b[2][:20]!r} 的一段"
                break
            if _contains(n, b[3]):
                supers.append(b)
        if dup:
            skipped.append((d, dup))
            continue
        if supers and len(n) < 1.3 * max(len(b[3]) for b in supers):
            skipped.append((d, f"正文与本批 {supers[0][1]} 基本一致"))
            continue
        drops = []
        for b in supers:                     # 旧的短版本被更完整的新版取代
            idx = next((i for i, x in enumerate(kept) if x["id"] == b[1]), -1)
            if idx >= 0:
                old = kept.pop(idx)
                batch_norm.remove(b)
                batch_fp.pop(old["fingerprint"], None)
                drops.append((idx, old))
                skipped.append((old, f"被本批更完整的版本 {d['id']} {d['title'][:20]!r} 取代"))
                if not quiet:
                    log(f"  [替换] {old['id']} → {d['id']}（更完整）")

        twin = _near_twin(d, kept, db_norm_owner, sim)
        if twin:
            skipped.append((d, f"正文近似重复（{twin}）"))
            continue

        batch_fp[fp] = d
        batch_norm.append((d["kind"], d["id"], d["title"], n, owner))
        if drops:
            kept.insert(min(i for i, _ in drops), d)   # 保持文档原始顺序
        else:
            kept.append(d)

    if not quiet:
        log(f"[dedupe] 保留 {len(kept)} 条，跳过重复 {len(skipped)} 条")
    return kept, skipped


def _near_twin(d, kept, db_norm_owner, sim):
    """长度相近且相似度 ≥0.85 的近似重复：同账号库内 + 本批内。"""
    n = d["norm_body"]
    if len(n) < 40:
        return ""
    ln = len(n)
    for k in kept:
        m = k["norm_body"]
        if abs(len(m) - ln) > 0.4 * max(len(m), ln):
            continue
        if SequenceMatcher(None, n, m).ratio() >= sim:
            return f"本批 {k['id']}"
    for k, i, t, dn, _o in db_norm_owner:
        if abs(len(dn) - ln) > 0.4 * max(len(dn), ln):
            continue
        if SequenceMatcher(None, n, dn).ratio() >= sim:
            return f"库里 {i} {t[:20]}"
    return ""


# ---------------------------------------------------------------- 入库

def insert(con, owner, d, run_id=None):
    text = d["body_md"]
    title = (d["title"] or "").strip()
    excerpt = re.sub(r"\s+", " ", d["plain"] or "")[:80]
    meta = {"source_file": d["source"], "source_format": "odt",
            "synthetic_id": True, "note": "odt 逐段拆条，无日期/无原文链接"}
    con.execute("""
        INSERT INTO items(owner,kind,id,title,url,question_id,author,created,updated,
                          voteup,comments,excerpt,content_kind,content_raw,content_md,
                          md_chars,status,seen_run,first_seen,last_seen,fetched_at,rendered_at,meta_json)
        VALUES(?,?,?,?,'','',?,NULL,NULL,0,0,?,'odt',NULL,?,?,'ok',?,?,?,?,?,?)
    """, (owner, d["kind"], d["id"], title, d.get("author") or "",
          excerpt, text, len(text), run_id, now(), now(), now(), now(),
          json.dumps(meta, ensure_ascii=False)))
    saved = [s for s in re.findall(r"zhimg:([0-9a-f]{40})", text)]
    for idx, sha1 in enumerate(dict.fromkeys(saved), 1):
        ext, data = d["images"][sha1]
        con.execute("INSERT OR IGNORE INTO images(sha1,ext,mime,size,url,data,added_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (sha1, ext, MIME.get(ext, ""), len(data), "", data, now()))
        con.execute("INSERT OR REPLACE INTO item_images(kind,id,idx,sha1,url) "
                    "VALUES(?,?,?,?,'')", (d["kind"], d["id"], idx, sha1))
    return True


def run(proj, paths, dry_run=False, quiet=False, kind="article", owner=""):
    """逐个 odt 文件导入；-t 指定账号时全部归到该账号，否则用文档里的作者名。"""
    con = proj.db
    total_kept, total_skip, imported = 0, 0, 0
    report = []

    for path in paths:
        docs = collect_file(path, kind=kind, quiet=quiet)
        if not docs:
            log(f"[warn] {os.path.basename(path)} 没解析出内容，跳过")
            continue
        who = (owner or "").strip() or docs[0]["owner"]
        for d in docs:
            d["owner"] = who
        kept, skipped = dedupe_docs(docs, con, owner=who, quiet=quiet)
        report.append((path, who, len(docs), kept, skipped))
        total_kept += len(kept)
        total_skip += len(skipped)

        if not quiet:
            for d, why in skipped:
                log(f"  [跳过] {d['id']} {d['title'][:26]!r} ← {why}")
            log(f"[plan] {os.path.basename(path)} → 账号 {who}："
                f"解析 {len(docs)} 条，将导入 {len(kept)} 条，跳过 {len(skipped)} 条")

        if dry_run:
            continue

        proj.token = who
        for i, d in enumerate(kept, 1):
            insert(con, who, d)
            imported += 1
            if imported % 50 == 0:
                con.commit()
                if not quiet:
                    log(f"  [{imported}/{total_kept}] 已入库")
        con.commit()
        refresh_member(con, who, who)

    if not dry_run:
        con.execute("INSERT INTO meta(k,v) VALUES('last_import_odt',?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (now(),))
        con.commit()

    verb = "将导入" if dry_run else "已入库"
    log(f"[done] {verb} {total_kept} 条，跳过重复 {total_skip} 条")
    return {"report": report, "kept": total_kept, "skipped": total_skip,
            "imported": imported}
