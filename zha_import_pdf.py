#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PDF 导入：有文字层的按目录拆篇，纯图片的走 OCR 切帖，全部与库内判重。

依赖系统里的 poppler（pdftotext / pdftoppm）；纯图片 PDF 还需要
tesseract 及 chi_sim 语言包。缺依赖时会给出明确提示，不影响其它命令。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

from zha_core import UsageError, log, now


# ---------------------------------------------------------------- 文本 PDF

def pdf_pages(path, timeout=300):
    """pdftotext -layout 按页输出；返回 [页文本]。"""
    if not shutil.which("pdftotext"):
        raise UsageError("缺少 poppler 工具 pdftotext，请先安装（apt install poppler-utils）")
    p = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", path, "-"],
                       capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise UsageError(f"pdftotext 解析失败：{p.stderr.decode('utf-8', 'replace')[:200]}")
    return p.stdout.decode("utf-8", "replace").split("\f")


def _cjk(s):
    return len(re.findall(r"[\u4e00-\u9fff]", s or ""))


def _norm(s):
    return re.sub(r"[\W_]+", "", s or "").lower()


def _shingles(s, n=4):
    s = _norm(s)
    return frozenset(s[i:i + n] for i in range(max(0, len(s) - n + 1)))


def _paragraphs(page):
    out = []
    for block in page.replace("\r", "").split("\n\n\n"):
        t = re.sub(r"\s*\n\s*", "", block).strip()
        if t:
            out.append(t)
    return out


SECTION_RE = re.compile(r"^[一二三四五六七八九十]+\s*[．.、]")


def parse_toc(pages):
    """从开头几页里找带点线（......）的目录行，返回 [(section, title)]。"""
    entries, section = [], ""
    for page in pages[:6]:
        for line in page.splitlines():
            if not re.search(r"[.．]{4,}", line):
                if SECTION_RE.match(line.strip()):
                    section = re.sub(r"[.．]{3,}.*$", "", line).strip()
                continue
            title = re.sub(r"[.．]{3,}.*$", "", line).strip()
            if not title or title in ("目录", "目 录"):
                continue
            if SECTION_RE.match(title):
                section = title
                continue
            entries.append((section, title))
    return entries


def _heading_index(body, title, cursor):
    """在 body 段落里找标题位置（允许标题和正文粘在同一段）。"""
    nt = _norm(title)
    bare = _norm(re.sub(r"^\d{1,2}[.．]\s*", "", title))
    for i in range(cursor, len(body)):
        row = body[i][1] if isinstance(body[i], tuple) else body[i]
        nb = _norm(row)
        if not nb:
            continue
        if (nb == nt or nb.startswith(nt) or (nt.startswith(nb) and len(nb) >= 8)
                or nb == bare
                or (len(bare) >= 8 and (nb.startswith(bare) or bare.startswith(nb)))):
            return i
    key = nt[:12]
    for i in range(cursor, len(body)):
        row = body[i][1] if isinstance(body[i], tuple) else body[i]
        if key and key in _norm(row):
            return i
    return None


def split_text_pdf(pages):
    """按目录拆篇；没有目录时整本作为一条。"""
    entries = parse_toc(pages)
    body = []
    for pi, page in enumerate(pages):
        for para in _paragraphs(page):
            body.append((pi + 1, para))

    if len(entries) < 3:
        text = "\n\n".join(p for _, p in body if _cjk(p) >= 2)
        return [{"title": "", "text": text, "page": 1, "section": ""}]

    starts, cursor = [], 0
    for section, title in entries:
        idx = _heading_index(body, title, cursor)
        if idx is None:
            continue
        starts.append((idx, section, title))
        cursor = idx + 1

    items = []
    for k, (idx, section, title) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(body)
        head = body[idx][1]
        need, pos, seen = len(_norm(title)), 0, 0
        while pos < len(head) and seen < need:      # 切掉粘在正文前的标题
            if re.match(r"[\w]", head[pos]):
                seen += 1
            pos += 1
        rest = head[pos:].strip()
        if _norm(rest) == _norm(title):
            rest = ""
        paras = ([rest] if rest else []) + [body[i][1] for i in range(idx + 1, end)]
        paras = [p for p in paras if not re.fullmatch(r"\d{1,3}", p)]
        if paras and _norm(paras[0]) == _norm(title):
            paras = paras[1:]
        text = "\n\n".join(paras).strip()
        title = re.sub(r"^\s*\d{1,2}[.．]\s*", "", title).strip()
        items.append({"title": title, "text": text, "section": section,
                      "page": body[idx][0]})
    return items


# ---------------------------------------------------------------- 图片 PDF / OCR

RE_VOTE = re.compile(r"(\d+)\s*人\s*赞\s*同\s*了\s*该\s*(想\s*法|回\s*答|文\s*章)")
RE_DATE = re.compile(r"(20\d{2})\s*[-—]\s*(\d{1,2})\s*[-—]\s*(\d{1,2})\s*"
                     r"(?:(\d{1,2})\s*[:：]\s*(\d{2}))?")
RE_CN = re.compile(r"[\u4e00-\u9fff]")
DROP = re.compile(r"(欢迎参与讨论|理性发言|大家在讨论|默认.{0,3}最新|"
                  r"查看\s*\d*\s*条回复|^评论\s*\d*$|^展开$|^回复$|二级市场|"
                  r"职业投资|已关注|^关注$|^赞$|^分享$|知乎|@|dcCy)")


def ensure_ocr():
    if not shutil.which("pdftoppm"):
        raise UsageError("缺少 poppler 工具 pdftoppm")
    if not shutil.which("tesseract"):
        raise UsageError("缺少 tesseract-ocr，请先安装")
    p = subprocess.run(["tesseract", "--list-langs"], capture_output=True)
    langs = p.stdout.decode("utf-8", "replace")
    if "chi_sim" not in langs:
        raise UsageError("tesseract 缺少 chi_sim 语言包。把 tessdata_fast 里的 "
                         "chi_sim.traineddata 放进一个 tessdata 目录，再设置 "
                         "TESSDATA_PREFIX=<该目录> 后重跑；例如：\n"
                         "  TESSDATA_PREFIX=~/tessdata ./zhihu_archive.py import-pdf ...")


def ocr_pdf(path, dpi=150, pages=None, quiet=False):
    """逐页 OCR，返回 [(页码, 文本)]。"""
    ensure_ocr()
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    out = []
    for i, page in enumerate(pages, 1):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "p")
            subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page),
                            "-r", str(dpi), "-png", "-singlefile", path, base],
                           check=True, capture_output=True, timeout=180)
            r = subprocess.run(["tesseract", base + ".png", "-", "-l", "chi_sim",
                                "--psm", "6"], capture_output=True, env=env,
                               timeout=300)
        out.append((page, r.stdout.decode("utf-8", "replace")))
        if not quiet and (i % 10 == 0):
            print(f"  OCR {i}/{len(pages)} 页", flush=True)
    return out


def _clean_line(ln):
    ln = ln.strip()
    if not ln or DROP.search(ln) or len(RE_CN.findall(ln)) < 4:
        return None
    return re.sub(r"^[^\u4e00-\u9fff《“\"（(]+", "", ln).strip()


def _assemble(lines):
    paras, cur = [], []
    for blank, ln in lines:
        if blank:
            if cur:
                paras.append("".join(cur))
                cur = []
            continue
        c = _clean_line(ln)
        if c:
            cur.append(c)
    if cur:
        paras.append("".join(cur))

    seen, acc, out = set(), "", []
    for p in paras:
        keep = []
        for sent in re.split(r"(?<=[。！？!?])", p):
            k = _norm(sent)
            if len(k) < 6:
                if k:
                    keep.append(sent)
                continue
            if k in seen or (len(k) >= 15 and k[:15] in acc):
                continue
            seen.add(k)
            acc += k
            keep.append(sent)
        if keep:
            out.append("".join(keep).strip())
    return out


def _parse_post(pages):
    vote = kind = date = None
    lines, seen_body = [], False
    for _, txt in pages:
        for ln in txt.splitlines():
            m = RE_VOTE.search(ln)
            if m and vote is None:
                vote = int(m.group(1))
                kind = {"想法": "pin", "回答": "answer", "文章": "article"}[
                    re.sub(r"\s", "", m.group(2))]
                continue
            if vote is None:
                continue
            d = RE_DATE.search(ln)
            if d and date is None and seen_body and len(lines) > 2:
                date = int(time.mktime((int(d.group(1)), int(d.group(2)),
                                        int(d.group(3)), int(d.group(4) or 0),
                                        int(d.group(5) or 0), 0, 0, 0, -1)))
                return vote, kind, date, _assemble(lines)
            if not ln.strip():
                lines.append((True, ""))
            else:
                lines.append((False, ln))
                if len(_clean_line(ln) or "") >= 4:
                    seen_body = True
    paras = _assemble(lines)
    if vote and paras:
        return vote, kind, None, paras
    return None


def posts_from_ocr(ocr_pages):
    starts = [i for i, (_, t) in enumerate(ocr_pages) if RE_VOTE.search(t)]
    posts = []
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else len(ocr_pages)
        r = _parse_post(ocr_pages[s:e])
        if not r:
            continue
        vote, kind, date, paras = r
        body = "\n\n".join(paras)
        if len(_norm(body)) < 60:
            continue
        posts.append({"title": paras[0][:40], "text": body, "kind": kind,
                      "vote": vote, "created": date,
                      "page": ocr_pages[s][0], "section": ""})
    return posts


# ---------------------------------------------------------------- 判重 / 入库

def dedupe(items, con, owner, quiet=False):
    rows = list(con.execute("SELECT kind,id,title,content_md FROM items "
                            "WHERE owner=? AND length(content_md)>0", (owner,)))
    db = [(_norm(r["title"]), _shingles(r["content_md"]), r["kind"], r["id"])
          for r in rows]
    texts = {_norm(r["content_md"]) for r in rows}
    ids = {r["id"] for r in rows}

    kept, skipped = [], []
    for it in items:
        text = (it["text"] or "").strip()
        if len(_norm(text)) < 30:
            skipped.append((it, "正文过短（可能是识别失败）"))
            continue
        if _norm(text) in texts:
            skipped.append((it, "正文与库内完全相同"))
            continue
        sh = _shingles(text)
        best, hit = 0.0, None
        for nt, dsh, dk, di in db:
            if not dsh:
                continue
            c = len(sh & dsh) / max(1, min(len(sh), len(dsh)))
            if c > best:
                best, hit = c, (dk, di, nt)
        if best >= 0.6:
            skipped.append((it, f"与 {hit[0]}/{hit[1]} 正文重合 {best:.0%}"))
            continue
        title = (it["title"] or "").strip()
        first = _norm(title)[:12]
        if first and any(nt.startswith(first) for nt, _, _, _ in db):
            skipped.append((it, f"标题与库内《{title[:16]}》重复"))
            continue
        it = dict(it)
        it["id"] = ("book-" if it.get("format") == "pdf_text" else "shot-") + \
            hashlib.sha1(_norm(title or text[:30]).encode()).hexdigest()[:12]
        if it["id"] in ids:
            skipped.append((it, "合成 ID 冲突"))
            continue
        ids.add(it["id"])
        kept.append(it)
        if not quiet:
            print(f"  + p{it['page']:>4} {len(_norm(text)):>5}字 {title[:40]}", flush=True)
    return kept, skipped


def insert(con, owner, it, pdf_name, run_id):
    ts = now()
    excerpt = re.sub(r"\s+", " ", it["text"])[:80]
    meta = {"source_file": pdf_name, "source_format": it["format"],
            "page": it["page"], "section": it.get("section") or ""}
    if it.get("vote"):
        meta["voteup"] = it["vote"]
    if it["format"] == "pdf_ocr":
        meta["note"] = "截屏 OCR 识别文本"
    created = it.get("created")
    con.execute("""
        INSERT INTO items(owner,kind,id,title,url,question_id,author,created,updated,
                          voteup,comments,excerpt,content_kind,content_raw,content_md,
                          md_chars,status,seen_run,first_seen,last_seen,fetched_at,rendered_at,meta_json)
        VALUES(?,?,?,?,'','',?,?,?,?,0,?,?,NULL,?,?,'ok',?,?,?,?,?,?)
    """, (owner, it.get("kind") or "article", it["id"], it["title"], owner,
          created, created, it.get("vote") or 0, excerpt, it["format"],
          it["text"], len(it["text"]), run_id, ts, ts, ts, ts,
          json.dumps(meta, ensure_ascii=False)))


def run(proj, pdf, owner, dry_run=False, force_ocr=False, pages=None,
        dpi=150, quiet=False):
    """pages 可以是 "1-3,7" 这样的页码范围，也可以是真接的页码列表。"""
    con = proj.db
    pdf_name = os.path.basename(pdf)
    pages_text = []
    if not force_ocr:
        pages_text = pdf_pages(pdf)
    total_cjk = sum(_cjk(p) for p in pages_text)

    if total_cjk >= 200:
        items = split_text_pdf(pages_text)
        fmt = "pdf_text"
        for it in items:
            it["format"] = fmt
            it["kind"] = "article"
        if not quiet:
            print(f"[pdf] 文字版：{len(pages_text)} 页，按目录拆出 {len(items)} 篇")
    else:
        total_pages = len(pages_text) - (1 if pages_text and not pages_text[-1].strip() else 0)
        total_pages = max(total_pages, 1)
        if isinstance(pages, str):
            ocr_pages_list = parse_pages(pages, total_pages) or list(range(1, total_pages + 1))
        else:
            ocr_pages_list = pages or list(range(1, total_pages + 1))
        if not quiet:
            print(f"[pdf] 无文字层：{pdf_name} 共 {total_pages} 页，走 OCR 识别 {len(ocr_pages_list)} 页")
        ocr = ocr_pdf(pdf, dpi=dpi, pages=ocr_pages_list, quiet=quiet)
        items = posts_from_ocr(ocr)
        for it in items:
            it["format"] = "pdf_ocr"
        if not quiet:
            print(f"[pdf] OCR 完成：识别出 {len(items)} 条帖子")

    kept, skipped = dedupe(items, con, owner, quiet=quiet)
    if not quiet:
        for it, why in skipped:
            print(f"  [跳过] {it['title'][:30]!r} ← {why}")
    if dry_run:
        print(f"[dry-run] 将导入 {len(kept)} 条，跳过 {len(skipped)} 条")
        return {"kept": kept, "skipped": skipped, "imported": 0}

    ts = now()
    cur = con.cursor()
    cur.execute("INSERT INTO runs(owner,cmd,started,finished,status,stats_json,note) "
                "VALUES(?,?,?,?,'ok',?,?)",
                (owner, "import-pdf", ts, ts,
                 json.dumps({"added": len(kept), "skipped": len(skipped)},
                            ensure_ascii=False), pdf_name))
    run_id = cur.lastrowid
    for it in kept:
        insert(con, owner, it, pdf_name, run_id)
    con.commit()
    from zha_import_docx import refresh_member
    refresh_member(con, owner, name=owner)
    con.commit()
    print(f"[import-pdf] 新增 {len(kept)} 条，跳过 {len(skipped)} 条")
    return {"kept": kept, "skipped": skipped, "imported": len(kept)}


def parse_pages(spec, total):
    if not spec:
        return None
    out = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return sorted(p for p in out if 1 <= p <= total) if total else sorted(out)
