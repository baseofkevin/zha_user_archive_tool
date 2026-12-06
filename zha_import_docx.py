#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 Word 导出包导入内容（docx → archive.db）。

适用场景：拿到的不是 `_raw/` + md 的旧项目，而是别人整理好的 docx/pdf 导出包：

    <包根>/
      知乎文章/*.docx            一篇一个文件（标题 + 作者/日期 + 正文 + 图片）
      知乎想法/知乎想法/*.docx    一条一个文件（日期 + 知乎链接 + 正文）
      知乎问答.docx               一个文件装多条问答（`N. Q: ...` + `--------` 分隔）

设计要点：
  - **纯 stdlib 解析 docx**（zip + ElementTree），不额外装 python-docx
  - 文中有「知乎链接」就沿用真实 id/URL；没有就生成稳定合成 id（`doc-<sha1 前 12 位>`）
  - **重复内容不入库**：同 id 已存在 / 正文指纹相同 / 标题近似重复，一律跳过并记入报告
  - 图片按 sha1 入 BLOB，正文引用改写为 `zhimg:<sha1>.<ext>`
  - pdf 是 docx 的排版副本，默认只读 docx（同名的 pdf 直接忽略）
"""
from __future__ import annotations

import datetime as _dt
import glob
import hashlib
import json
import os
import re
import zipfile
from difflib import SequenceMatcher
from xml.etree import ElementTree as ET

from zha_core import KINDS, log, now

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"

RE_META_AUTHOR = re.compile(r"^作者\s*[:：]\s*(.+?)\s*$")
RE_META_DATE = re.compile(r"^(?:发布日期|发布时间|日期)\s*[:：]\s*(\d{4}-\d{2}-\d{2})")
RE_META_URL = re.compile(r"^(?:知乎链接|原文链接|链接)\s*[:：]\s*(https?://\S+)")
RE_IMG_PLACEHOLDER = re.compile(r"^\[包含[^\]]{0,30}\]$")
RE_FILE_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})[_ ]\s*(.*)$")
RE_QA_HEAD = re.compile(r"^(?:(\d+)\.\s*)?Q\s*[:：]\s*(\d{4}-\d{2}-\d{2})[_ ](.*)$")
RE_QA_SEP = re.compile(r"^-{10,}$")
RE_ARTICLE_LINK_ID = re.compile(r"zhuanlan\.zhihu\.com/p/(\d+)")
RE_PIN_LINK_ID = re.compile(r"zhihu\.com/pin/(\d+)")

EXT_ALIAS = {".jpeg": ".jpg", ".jpe": ".jpg"}
MIME = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
        ".webp": "image/webp", ".bmp": "image/bmp"}


# ---------------------------------------------------------------- docx 解析

def _rels(z):
    """rId → 包内目标路径（word/media/image1.jpg）。"""
    try:
        xml = z.read("word/_rels/document.xml.rels")
    except KeyError:
        return {}
    out = {}
    for el in ET.fromstring(xml):
        out[el.get("Id")] = el.get("Target", "").lstrip("/")
    return out


def _read_media(z, target):
    """读 word/media 下的图片 → (sha1, ext, data)；找不到返回 None。"""
    name = target if target.startswith("word/") else "word/" + target
    try:
        data = z.read(name)
    except KeyError:
        return None
    ext = os.path.splitext(name)[1].lower()
    ext = EXT_ALIAS.get(ext, ext)
    if ext not in MIME:
        return None
    return hashlib.sha1(data).hexdigest(), ext, data


def _para_segments(p):
    """按文档顺序拆一段：[(text|img, 值)]，图片值为 (sha1, ext, data) 占位后的 rId。"""
    segs, style = [], ""
    ppr = p.find(W + "pPr")
    if ppr is not None:
        st = ppr.find(W + "pStyle")
        if st is not None:
            style = st.get(W + "val") or ""
    for el in p.iter():
        tag = el.tag
        if tag == W + "t":
            segs.append(("t", el.text or ""))
        elif tag == W + "tab":
            segs.append(("t", " "))
        elif tag in (W + "br", W + "cr"):
            segs.append(("t", "\n"))
        elif tag == A + "blip":
            rid = el.get(R + "embed") or el.get(R + "link")
            if rid:
                segs.append(("img", rid))
    return segs, style


def read_docx(path):
    """docx → (段落列表 [(文本, 样式, 图片列表)], 图片表 {sha1: (ext, data)})。

    段落里的图片已从 rId 换成 (sha1, ext)，文本中不留占位符。
    """
    z = zipfile.ZipFile(path)
    rels = _rels(z)
    xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    body = root.find(W + "body")
    paras, blobs = [], {}
    if body is None:
        return paras, blobs
    for p in body:
        if p.tag != W + "p":
            continue
        segs, style = _para_segments(p)
        text, imgs = [], []
        for kind, val in segs:
            if kind == "t":
                text.append(val)
            else:
                got = _read_media(z, rels.get(val, ""))
                if got:
                    blobs[got[0]] = (got[1], got[2])
                    imgs.append((got[0], got[1]))
        s = "".join(text).strip()
        if s and RE_IMG_PLACEHOLDER.match(s):
            s = ""
        if not s and not imgs:
            continue
        paras.append((s, style, imgs))
    z.close()
    return paras, blobs


def _para_to_md(text, style):
    if not text:
        return ""
    if style in ("Heading1", "Heading2", "Title", "Subtitle"):
        return "## " + text.lstrip("# ").strip()
    return text


def _img_md(sha1, ext):
    return f"![](zhimg:{sha1}{ext})"


def parse_file(path):
    """解析单个 docx → dict(title,date,url,author,body_md,images,plain)。"""
    paras, blobs = read_docx(path)
    title, date, url, author = "", "", "", ""
    body_lines, plain_lines = [], []
    first_heading_seen = False
    for text, style, imgs in paras:
        m = RE_META_AUTHOR.match(text) if text else None
        if m:
            author = m.group(1)
            continue
        m = RE_META_DATE.match(text) if text else None
        if m:
            date = m.group(1)
            continue
        m = RE_META_URL.match(text) if text else None
        if m:
            url = m.group(1).rstrip("。，,；;")
            continue
        if text and not first_heading_seen and style in ("Heading1", "Title"):
            first_heading_seen = True
            title = text.lstrip("# ").strip()
            continue
        if text and RE_FILE_DATE.match(text) and len(text) <= 11:
            date = date or RE_FILE_DATE.match(text).group(1)
            first_heading_seen = True
            continue
        if text:
            body_lines.append(_para_to_md(text, style))
            plain_lines.append(text)
        for sha1, ext in imgs:
            body_lines.append(_img_md(sha1, ext))
    body = "\n\n".join(x for x in body_lines if x).strip()
    return {"title": title, "date": date, "url": url, "author": author,
            "body_md": body, "plain": "\n".join(plain_lines).strip(),
            "images": blobs}


# ---------------------------------------------------------------- 问答合集

def parse_qa_docx(path):
    """把「一个文件多条问答」拆成条目列表。"""
    paras, blobs = read_docx(path)
    lines = [p[0] for p in paras if p[0]]
    entries, cur = [], []
    for line in lines:
        if RE_QA_SEP.match(line):
            if cur:
                entries.append(cur)
            cur = []
        else:
            cur.append(line)
    if cur:
        entries.append(cur)

    out = []
    for chunk in entries:
        head_i, head = None, None
        for i, line in enumerate(chunk[:3]):
            m = RE_QA_HEAD.match(line)
            if m:
                head_i, head = i, m
                break
        if not head:
            continue
        date = head.group(2)
        rest = chunk[head_i + 1:]
        # head 后面的第一段是问题原文（可能被硬换行拆成多段），作者/发布 行之前的都算问题。
        # 有些条目没有作者/时间行，那就退化成「第一段是问题，其余是回答」。
        q_parts, body, meta_seen = [], [], False
        for line in rest:
            if RE_META_AUTHOR.match(line) or RE_META_DATE.match(line):
                meta_seen = True
                continue
            if not meta_seen:
                q_parts.append(line)
            else:
                body.append(line)
        if not meta_seen:
            q_parts, body = rest[:1], rest[1:]
        question = _pick_question(q_parts) or head.group(3).strip()
        if not body:
            continue
        out.append({
            "title": question,
            "date": date,
            "url": "",
            "author": "",
            "body_md": "\n\n".join(body).strip(),
            "plain": "\n".join(body).strip(),
            "images": blobs,
        })
    return out


def _dedupe_lines(parts):
    """把硬换行拆碎的问题合并；完全相同/包含关系的片段只留一次。"""
    keep = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if keep and (p in keep[-1]):
            continue
        if keep and keep[-1] in p:
            keep[-1] = p
            continue
        keep.append(p)
    return "".join(keep)


def _pick_question(parts):
    """从「标题换行碎片 + 问题原文」里挑真正的问题句。

    docx 里标题过长会硬换行，碎片（如「用K线技术分析」）会混进问题段；
    真正的问句通常最长且以问号/句号收尾。
    """
    cands = [p.strip() for p in parts if p and p.strip()]
    if not cands:
        return ""
    if len(cands) == 1:
        return cands[0]
    scored = sorted(cands, key=lambda s: (s.endswith(("？", "?")),
                                          len(s)), reverse=True)
    best = scored[0]
    # 若最短的碎片完整出现在 best 里，说明是换行碎片，弃掉
    return best


# ---------------------------------------------------------------- 去重

def normalize(text):
    """去空白与标点，用于判重（不含图片引用）。"""
    return re.sub(r"[\W_]+", "", text or "")


def fingerprint(text, shas):
    """正文指纹：去标点文本 + 图片 sha1 集合。"""
    key = normalize(re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text or "")) + "|" + ",".join(sorted(shas))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def db_fingerprints(con):
    """库里已有内容的指纹 → {fp: (kind, id, title)}，用于跨账号跨批次判重。"""
    idx = {}
    for r in con.execute("SELECT kind,id,title,COALESCE(content_md,'') md FROM items"):
        shas = re.findall(r"zhimg:([0-9a-f]{40})", r["md"])
        fp = fingerprint(r["md"], shas)
        idx.setdefault(fp, (r["kind"], r["id"], r["title"] or ""))
    return idx


def similar(a, b):
    return SequenceMatcher(None, a, b).ratio()


# ---------------------------------------------------------------- 扫描目录

def _mk(doc, kind, source, stem=""):
    """补 id / 指纹等派生字段。"""
    text = doc["body_md"]
    shas = [s for s, _ in doc.get("images", {}).items()]
    doc.update(kind=kind, source=source, stem=stem,
               fingerprint=fingerprint(text, shas),
               norm_title=normalize(doc["title"]))
    return doc


def _id_from_url(kind, url):
    m = RE_PIN_LINK_ID.search(url or "") if kind == "pin" else RE_ARTICLE_LINK_ID.search(url or "")
    return m.group(1) if m else ""


def _subdirs(root, names):
    """按名字找子目录（容忍「知乎文章」/「文章」这类前缀差异）。"""
    got = []
    for d in sorted(os.listdir(root)):
        p = os.path.join(root, d)
        if not os.path.isdir(p) or d.startswith("."):
            continue
        if d in names or any(d.endswith(n) for n in names):
            got.append(p)
    return got


def collect(root, quiet=False):
    """扫出所有待导入条目（不写库）。"""
    docs = []
    root = os.path.abspath(root)

    def skip(f):
        b = os.path.basename(f)
        return "问答" in b or b.startswith("~$")

    # 1) 文章
    art_dirs = _subdirs(root, ("知乎文章", "文章", "posts"))
    if not art_dirs:
        art_dirs = [root]        # 平铺目录：docx 直接放在包根
    seen_paths = set()
    for d in art_dirs:
        for f in sorted(glob.glob(os.path.join(d, "*.docx"))):
            if f in seen_paths or skip(f):
                continue
            seen_paths.add(f)
            stem = os.path.splitext(os.path.basename(f))[0]
            doc = parse_file(f)
            m = RE_FILE_DATE.match(stem)
            if m:
                doc["date"] = doc["date"] or m.group(1)
                doc["title"] = doc["title"] or m.group(2).strip()
            if not doc["title"]:
                doc["title"] = stem
            _mk(doc, "article", os.path.relpath(f, root), stem)
            docs.append(doc)

    # 2) 想法（目录名多为「知乎想法」，里面可能再套一层同名目录）
    pin_files = []
    for d in _subdirs(root, ("知乎想法", "想法", "pins")):
        for cur, _, files in os.walk(d):
            pin_files += [os.path.join(cur, f) for f in files
                          if f.endswith(".docx") and not skip(f)]
    for f in sorted(set(pin_files)):
        stem = os.path.splitext(os.path.basename(f))[0]
        doc = parse_file(f)
        m = RE_FILE_DATE.match(stem)
        if m:
            doc["date"] = doc["date"] or m.group(1)
            suffix = m.group(2).strip()
            if doc["title"] in ("", doc["date"]):
                doc["title"] = "" if suffix in ("无标题", "") else suffix
        _mk(doc, "pin", os.path.relpath(f, root), stem)
        if not doc["title"]:
            # 图片型想法没有文字：标题留空，交给网页端用正文兜底
            doc["title"] = first_text_line(doc["plain"])
        docs.append(doc)

    # 3) 问答合集（一个 docx 装多条回答）
    for f in sorted(glob.glob(os.path.join(root, "*.docx"))):
        if "问答" not in os.path.basename(f):
            continue
        for e in parse_qa_docx(f):
            _mk(e, "answer", os.path.relpath(f, root), os.path.basename(f))
            docs.append(e)

    if not quiet:
        from collections import Counter
        c = Counter(d["kind"] for d in docs)
        log(f"[scan] 解析到 {len(docs)} 条：" +
            " / ".join(f"{k} {c.get(k,0)}" for k in ("article", "pin", "answer")))
    return docs


def first_text_line(s, limit=60):
    for line in (s or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


# ---------------------------------------------------------------- 入库

def _ts(date):
    try:
        return int(_dt.datetime.strptime(date, "%Y-%m-%d").timestamp())
    except (TypeError, ValueError):
        return None


def _synthetic_id(doc):
    # 标题必须参与：问答合集里同一个文件同一天有多条，只用文件名会撞号
    key = f"{doc['kind']}|{doc.get('stem') or ''}|{doc['date']}|{doc['title']}"
    return "doc-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def plan_ids(docs):
    """分配 id：优先真实知乎 id，其余用稳定合成 id。"""
    for d in docs:
        real = _id_from_url(d["kind"], d["url"])
        if real:
            d["id"] = real
            d["real"] = True
        else:
            d["id"] = _synthetic_id(d)
            d["real"] = False
        if d["kind"] == "pin":
            d["url"] = d["url"] or (f"https://www.zhihu.com/pin/{d['id']}" if d["real"] else "")
    return docs


def dedupe(docs, con, owner=None, fuzzy_title=True, quiet=False):
    """挑出重复项：同 id / 同正文指纹 / 标题近似，返回 (保留, 跳过报告)。"""
    existing_ids = {(r["kind"], r["id"]) for r in
                    con.execute("SELECT kind,id FROM items")}
    db_fp = db_fingerprints(con)

    # 库里已有的回答标题（跨批次判重：同一问题的不同转写版本不会再进一次）
    db_titles = []
    if fuzzy_title:
        sql = "SELECT id,title,created FROM items WHERE kind='answer' AND status='ok'"
        params = ()
        if owner:
            sql += " AND owner=?"
            params = (owner,)
        for r in con.execute(sql, params):
            db_titles.append((r["id"], normalize(r["title"] or ""),
                              _day(r["created"])))

    kept, skipped, batch_fp = [], [], {}
    for d in docs:
        key = (d["kind"], d["id"])
        if key in existing_ids:
            skipped.append((d, "库里已有同 ID"))
            continue
        fp = d["fingerprint"]
        if fp in db_fp:
            k, i, t = db_fp[fp]
            skipped.append((d, f"正文与库里已有内容完全一致（{k}/{i} {t[:20]}）"))
            continue
        if fp in batch_fp:
            skipped.append((d, f"与本批 {batch_fp[fp]['source']} 正文重复"))
            continue
        if fuzzy_title and d["kind"] == "answer":
            twin = _fuzzy_twin(d, kept, db_titles)
            if twin:
                skipped.append((d, f"标题近似重复（{twin}）"))
                continue
        batch_fp[fp] = d
        kept.append(d)

    if not quiet:
        log(f"[dedupe] 保留 {len(kept)} 条，跳过重复 {len(skipped)} 条")
    return kept, skipped


def _day(ts_val):
    try:
        return _dt.datetime.fromtimestamp(int(ts_val)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def _fuzzy_twin(d, kept, db_titles):
    """同一问题换了个标题/断句的版本：同日期且标题相似度 ≥0.85 视为同一条。"""
    head = d["norm_title"][:60]
    if len(head) < 6:
        return ""
    for k in kept:
        if k["kind"] == "answer" and k["date"] == d["date"] \
                and similar(k["norm_title"][:60], head) >= 0.85:
            return f"本批 {k['id']}"
    for iid, ntitle, day in db_titles:
        if day == d["date"] and similar(ntitle[:60], head) >= 0.85:
            return f"库里 {iid}"
    return ""


def insert(con, owner, d, run_id=None):
    text = d["body_md"]
    plain = d.get("plain") or ""
    ts = _ts(d["date"])
    title = (d["title"] or "").strip()
    excerpt = re.sub(r"\s+", " ", plain)[:80]
    meta = {"source_file": d["source"], "source_format": "docx",
            "synthetic_id": not d.get("real")}
    con.execute("""
        INSERT INTO items(owner,kind,id,title,url,question_id,author,created,updated,
                          voteup,comments,excerpt,content_kind,content_raw,content_md,
                          md_chars,status,seen_run,first_seen,last_seen,fetched_at,rendered_at,meta_json)
        VALUES(?,?,?,?,?,'',?,?,?,0,0,?,'docx',NULL,?,?,'ok',?,?,?,?,?,?)
    """, (owner, d["kind"], d["id"], title, d["url"], d.get("author") or "",
          ts, ts, excerpt, text, len(text), run_id, now(), now(), now(), now(),
          json.dumps(meta, ensure_ascii=False)))
    for idx, (sha1, ext, data) in enumerate(
            [(s, *d["images"][s]) for s in d["images"]], 1):
        con.execute("INSERT OR IGNORE INTO images(sha1,ext,mime,size,url,data,added_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (sha1, ext, MIME.get(ext, ""), len(data), "", data, now()))
        con.execute("INSERT OR REPLACE INTO item_images(kind,id,idx,sha1,url) "
                    "VALUES(?,?,?,?,?)", (d["kind"], d["id"], idx, sha1, ""))
    # 图片在正文里的出现顺序比 dict 顺序更准，按正文顺序重排 idx
    order = re.findall(r"zhimg:([0-9a-f]{40})", text)
    if order:
        con.execute("DELETE FROM item_images WHERE kind=? AND id=?", (d["kind"], d["id"]))
        for idx, sha1 in enumerate(order, 1):
            con.execute("INSERT OR REPLACE INTO item_images(kind,id,idx,sha1,url) "
                        "VALUES(?,?,?,?,?)", (d["kind"], d["id"], idx, sha1, ""))
    return True


def refresh_member(con, owner, name=""):
    cnt = {k: con.execute("SELECT COUNT(*) c FROM items WHERE owner=? AND kind=? "
                           "AND status='ok'", (owner, k)).fetchone()["c"] for k in KINDS}
    con.execute("""
        INSERT INTO members(token,name,headline,url,answer_count,articles_count,
                            pins_count,follower_count,checked_at)
        VALUES(?,?,?,?,?,?,?,NULL,?)
        ON CONFLICT(token) DO UPDATE SET
          name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE members.name END,
          answer_count=excluded.answer_count, articles_count=excluded.articles_count,
          pins_count=excluded.pins_count, checked_at=excluded.checked_at
    """, (owner, name, "", f"https://www.zhihu.com/people/{owner}",
          cnt["answer"], cnt["article"], cnt["pin"], now()))


def run(proj, root, dry_run=False, quiet=False, name=""):
    con = proj.db
    docs = plan_ids(collect(root, quiet=quiet))
    kept, skipped = dedupe(docs, con, quiet=quiet)

    if not quiet:
        for d, why in skipped:
            log(f"  [跳过] {d['kind']}/{d['id']} {d['title'][:28]!r} ← {why}")

    if dry_run:
        from collections import Counter
        c = Counter(d["kind"] for d in kept)
        log(f"[dry-run] 将导入 {len(kept)} 条：" +
            " / ".join(f"{k} {c.get(k,0)}" for k in ("article", "pin", "answer")) +
            f"，图片 {sum(len(d['images']) for d in kept)} 张")
        return {"kept": kept, "skipped": skipped, "imported": 0}

    n = 0
    for d in kept:
        insert(con, proj.token, d)
        n += 1
        if n % 50 == 0:
            con.commit()
            if not quiet:
                log(f"  [{n}/{len(kept)}] 已入库")
    con.commit()
    refresh_member(con, proj.token, name)
    con.execute("INSERT INTO meta(k,v) VALUES('last_import_docs',?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (now(),))
    con.commit()

    if not quiet:
        from collections import Counter
        c = Counter(d["kind"] for d in kept)
        log(f"[done] 入库 {n} 条：" +
            " / ".join(f"{k} {c.get(k,0)}" for k in ("article", "pin", "answer")))
    return {"kept": kept, "skipped": skipped, "imported": n}
