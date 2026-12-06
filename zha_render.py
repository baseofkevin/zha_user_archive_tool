#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染层：正文 HTML / 想法结构化 JSON → Markdown，图片以 BLOB 入库。

不落任何 md 文件。正文里的图片引用统一写成 `zhimg:<sha1>.<ext>`，
由 `item_images` 表映射到 `images.data` 的 BLOB —— 整个归档就是一个 .db 文件。

处理要点（从旧 build_md.py 完整继承）：
  - 图片取 `data-original` 原图；`data:` 占位图丢弃；同图按 sha1 去重
  - `<img data-formula>` / `equation?tex=` 还原为 `$$...$$`
  - markdownify 会转义下划线 → 先用占位符再回填
  - 想法 content 是结构化数组（text/image/link/video），不是 HTML，单独转换
  - 纯转发想法没有自己的文字正文 → 回落 origin_pin，并注明「转发自 @xx」
"""
from __future__ import annotations

import hashlib
import html as htmlmod
import json
import re
from urllib.parse import unquote

from zha_core import KINDS, Zhihu, log, now

TOK_IMG = "ZHIMGTOKEN{:05d}ZZ"
TOK_FML = "ZHFMLTOKEN{:05d}ZZ"
IMG_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
           "image/webp": ".webp", "image/svg+xml": ".svg", "image/bmp": ".bmp"}
URL_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")
REF_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
ZHIMG_RE = re.compile(r"^zhimg:([0-9a-f]{40})(\.[a-z0-9]+)?$")


def sanitize(name, maxlen=60):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", (name or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" ._")
    if len(name) > maxlen:
        name = name[:maxlen].rstrip(" ._")
    return name or "untitled"


def fix_url(u):
    if not u:
        return u
    if u.startswith("//"):
        return "https:" + str(u)
    return u


class ImageStore:
    """图片下载 + sha1 去重 + 增量写库。"""

    def __init__(self, proj, zh, quiet=True):
        self.proj = proj
        self.zh = zh
        self.quiet = quiet
        self.cache = {}          # url -> (sha1, ext) 或 None
        self.added = 0
        self.reused = 0
        self.failed = 0

    def get(self, url):
        url = fix_url(url)
        if not url or url.startswith("data:"):
            return None
        if url in self.cache:
            return self.cache[url]
        con = self.proj.db
        data, ctype = self.zh.blob(url)
        if not data:
            self.failed += 1
            self.cache[url] = None
            return None
        sha1 = hashlib.sha1(data).hexdigest()
        row = con.execute("SELECT sha1 FROM images WHERE sha1=?", (sha1,)).fetchone()
        if row:
            self.reused += 1
        else:
            ext = IMG_EXT.get((ctype or "").split(";")[0].strip().lower())
            if not ext:
                e = (url.split("?")[0].rsplit(".", 1) + [""])[1].lower()
                ext = "." + e if "." + e in URL_EXT else ".jpg"
            con.execute("INSERT INTO images(sha1,ext,mime,size,url,data,added_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (sha1, ext, ctype or "", len(data), url, data, now()))
            self.added += 1
        ext = con.execute("SELECT ext FROM images WHERE sha1=?", (sha1,)).fetchone()["ext"]
        self.cache[url] = (sha1, ext)
        if (self.added + self.reused) % 20 == 0:
            con.commit()
            if not self.quiet:
                log(f"    图片：新增 {self.added} 复用 {self.reused} 失败 {self.failed}")
        return sha1, ext


def process_html(html, img, stats, refs=None):
    """知乎正文 HTML → Markdown。图片落地为 zhimg: 引用。"""
    from bs4 import BeautifulSoup
    from markdownify import markdownify as md

    soup = BeautifulSoup(html or "", "lxml")
    repl = {}
    n_img = n_fml = 0
    seen = set()

    # 1) 公式：<img data-formula> 或 equation?tex=
    for im in soup.find_all("img"):
        tex = im.get("data-formula")
        if not tex:
            src = im.get("src") or ""
            if im.has_attr("eeimg") or "/equation" in src:
                tex = im.get("alt") or ""
                if not tex and "tex=" in src:
                    tex = unquote(src.split("tex=", 1)[1])
        if tex:
            n_fml += 1
            tok = TOK_FML.format(n_fml)
            repl[tok] = f" $${tex.strip()}$$ "
            im.replace_with(soup.new_string(tok))

    # 2) 图片：取原图，丢弃占位图，同图去重
    for im in soup.find_all("img"):
        raw = im.get("src") or ""
        src = im.get("data-original") or im.get("data-actualsrc") or raw
        if not src or src.startswith("data:") or raw.startswith("data:"):
            im.decompose()
            continue
        if src in seen:
            im.decompose()
            continue
        seen.add(src)
        n_img += 1
        got = img.get(src)
        tok = TOK_IMG.format(n_img)
        if got:
            sha1, ext = got
            stats["ok"] += 1
            repl[tok] = f"\n\n![{n_img}](zhimg:{sha1}{ext})\n\n"
            if refs is not None:
                refs.append((n_img, sha1, fix_url(src)))
        else:
            stats["fail"] += 1
            repl[tok] = f"\n\n[图片下载失败]({fix_url(src)})\n\n"
        im.replace_with(soup.new_string(tok))

    # 3) 站内相对链接补全
    for a in soup.find_all("a"):
        href = a.get("href") or ""
        if href.startswith("/"):
            a["href"] = "https://www.zhihu.com" + href

    text = md(str(soup), heading_style="ATX", bullets="-")
    for tok, val in repl.items():
        text = text.replace(tok, val)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def pin_has_text(c):
    if isinstance(c, str):
        return bool(c.strip())
    if isinstance(c, list):
        return any(it.get("type") == "text" and (it.get("content") or "").strip()
                   for it in c)
    return False


def pick_pin_content(obj):
    """返回 (content, 被转发作者名)。纯转发时回落 origin_pin。"""
    if isinstance(obj, list):
        content, origin = obj, None
    elif isinstance(obj, dict):
        content, origin = obj.get("content"), obj.get("origin_pin")
    else:
        content, origin = None, None
    if pin_has_text(content):
        return content, ""
    if isinstance(origin, dict) and pin_has_text(origin.get("content")):
        author = ((origin.get("author") or {}).get("name") or "").strip()
        return origin["content"], author
    return content, ""


def pin_to_md(content, img, stats, refs=None):
    """想法结构化 content 数组 → Markdown。"""
    parts, n_img = [], 0
    if isinstance(content, list):
        for item in content:
            t = item.get("type")
            if t == "text":
                txt = htmlmod.unescape(item.get("content") or "")
                txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.I)
                txt = re.sub(r"<[^>]+>", "", txt).strip()
                if txt:
                    parts.append(txt)
            elif t in ("image", "video_image"):
                n_img += 1
                u = first_of(item.get("original_url"), item.get("url"), item.get("content"))
                got = img.get(u) if u else None
                if got:
                    sha1, ext = got
                    stats["ok"] += 1
                    parts.append(f"\n\n![{n_img}](zhimg:{sha1}{ext})\n\n")
                    if refs is not None:
                        refs.append((n_img, sha1, fix_url(u)))
                else:
                    stats["fail"] += 1
                    parts.append(f"\n\n[图片下载失败]({fix_url(u or '')})\n\n")
            elif t == "link":
                title = first_of(item.get("title"), item.get("content"), "")
                u = item.get("url") or ""
                if u:
                    parts.append(f"[{title}]({u})")
                elif title:
                    parts.append(title)
            elif t == "video":
                u = first_of(item.get("url"), item.get("video_url"), "")
                if u:
                    parts.append(f"\n\n[视频]({u})\n\n")
    elif isinstance(content, str):
        parts.append(htmlmod.unescape(content))
    text = "\n\n".join(p.strip("\n") for p in parts if p and p.strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def first_of(*vals):
    for v in vals:
        if v:
            return v
    return None


def pin_title(content):
    if isinstance(content, list):
        for it in content:
            if it.get("type") == "text" and it.get("content"):
                raw = re.sub(r"<[^>]+>", " ", it["content"])
                return re.sub(r"\s+", " ", raw).strip()[:30]
    elif isinstance(content, str):
        return re.sub(r"\s+", " ", content).strip()[:30]
    return ""


def pending(con, owner, kind, force=False):
    sql = ("SELECT kind,id,title,content_kind,content_raw,fetched_at,rendered_at "
           "FROM items WHERE owner=? AND kind=? AND status IN ('ok','gone') "
           "AND content_raw IS NOT NULL AND content_raw<>''")
    if not force:
        sql += (" AND (content_md IS NULL OR rendered_at IS NULL "
                "OR COALESCE(rendered_at,'') < COALESCE(fetched_at,''))")
    return con.execute(sql, (owner, kind)).fetchall()


def render(proj, kinds=None, force=False, quiet=False):
    """把待渲染条目全部转成 Markdown 存进 items.content_md。"""
    kinds = kinds or KINDS
    con = proj.db
    zh = Zhihu(proj.token, proj.cookie, referer_path="answers")
    img = ImageStore(proj, zh, quiet)
    stats = {"ok": 0, "fail": 0}
    done = {}

    for kind in kinds:
        rows = pending(con, proj.token, kind, force)
        if not rows:
            if not quiet:
                log(f"[{kind}] 无待渲染条目，跳过")
            done[kind] = 0
            continue
        n = 0
        for r in rows:
            iid = r["id"]
            repin_from = ""
            refs = []
            try:
                if kind == "pin":
                    obj = json.loads(r["content_raw"])
                    content, repin_from = pick_pin_content(obj)
                    body = pin_to_md(content, img, stats, refs)
                    title = r["title"] or pin_title(content) or "想法"
                else:
                    body = process_html(r["content_raw"], img, stats, refs)
                    title = r["title"] or ""
            except Exception as e:
                if not quiet:
                    log(f"  [{kind}] {iid} 渲染失败：{type(e).__name__}: {e}")
                continue

            if repin_from:
                body = f"> 转发自 @{repin_from}\n\n" + body
            con.execute("UPDATE items SET content_md=?, md_chars=?, rendered_at=?, "
                        "repin_from=? WHERE owner=? AND kind=? AND id=?",
                        (body, len(body), now(), repin_from or None, proj.token, kind, iid))
            _save_refs(con, kind, iid, refs)
            n += 1
            if n % 40 == 0:
                con.commit()
                if not quiet:
                    log(f"  [{kind}] 已渲染 {n}/{len(rows)} | 图片 成功{stats['ok']} "
                        f"失败{stats['fail']}")
        con.commit()
        done[kind] = n
        if not quiet:
            log(f"[{kind}] 渲染 {n}/{len(rows)} 条")

    con.commit()
    if not quiet:
        log(f"[render] 合计 {sum(done.values())} 条 | 图片 新增 {img.added} "
            f"复用 {img.reused} 失败 {img.failed}")
    return {"rendered": done, "images": {"added": img.added, "reused": img.reused,
                                         "failed": img.failed}}


def _save_refs(con, kind, iid, refs):
    """登记「条目 → 图片」映射，verify 的「引用兑现」检查靠这张表。"""
    con.execute("DELETE FROM item_images WHERE kind=? AND id=?", (kind, iid))
    for idx, sha1, url in refs:
        con.execute("INSERT OR REPLACE INTO item_images(kind,id,idx,sha1,url) "
                    "VALUES(?,?,?,?,?)", (kind, iid, idx, sha1, url))


# ---------------------------------------------------------------- 单条重渲染

def render_one(proj, kind, iid, quiet=False):
    con = proj.db
    r = con.execute("SELECT * FROM items WHERE kind=? AND id=?", (kind, iid)).fetchone()
    if not r or not r["content_raw"]:
        return False
    return render_row(proj, r, quiet)


def render_row(proj, r, quiet=True):
    kind, iid = r["kind"], r["id"]
    con = proj.db
    zh = Zhihu(proj.token, proj.cookie)
    img = ImageStore(proj, zh, quiet)
    stats = {"ok": 0, "fail": 0}
    repin_from = ""
    refs = []
    if kind == "pin":
        obj = json.loads(r["content_raw"])
        content, repin_from = pick_pin_content(obj)
        body = pin_to_md(content, img, stats, refs)
        title = r["title"] or pin_title(content) or "想法"
    else:
        body = process_html(r["content_raw"], img, stats, refs)
        title = r["title"] or ""
    if repin_from:
        body = f"> 转发自 @{repin_from}\n\n" + body
    con.execute("UPDATE items SET content_md=?, md_chars=?, rendered_at=?, repin_from=? "
                "WHERE owner=? AND kind=? AND id=?",
                (body, len(body), now(), repin_from or None, proj.token, kind, iid))
    _save_refs(con, kind, iid, refs)
    con.commit()
    return True
