#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""zhihu-user-archive 唯一入口 —— 知乎用户内容全量归档 / 增量更新（SQLite 存储）。

所有账号共用一个库：./data/archive.db，靠 items.owner 区分。

    ./zhihu_archive.py accounts                        # 看库里有哪些账号
    ./zhihu_archive.py grab-cookie                     # 从本机浏览器自动取登录 Cookie
    ./zhihu_archive.py init    -t <token>               # 登记账号 + 建库
    ./zhihu_archive.py run     -t <token>               # 首次全量
    ./zhihu_archive.py update                           # 增量更新（多账号库自动全量更新）
    ./zhihu_archive.py update  -t <token>               # 只更新一个账号
    ./zhihu_archive.py update  --all                    # 显式更新全部账号
    ./zhihu_archive.py comments -t <token>              # 抓评论区里作者本人的讨论
    ./zhihu_archive.py verify  -t <token>               # 只校验
    ./zhihu_archive.py stats   -t <token>               # 看统计
    ./zhihu_archive.py search  关键词                    # 跨账号检索
    ./zhihu_archive.py show    <内容ID>
    ./zhihu_archive.py import  <旧项目目录>              # 迁移历史 md 项目

退出码：0 成功 / 1 部分账号失败 / 2 登录态失效（需重新取 z-Cookie）
        / 3 校验未通过 / 4 参数或环境问题
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import zha_core as core                       # noqa: E402
from zha_core import (KINDS, KIND_CN, AuthError, ZhaError, log, now,  # noqa: E402
                      resolve_project, start_run, finish_run, snapshot_items)

EXIT_OK, EXIT_PARTIAL, EXIT_AUTH, EXIT_VERIFY, EXIT_USAGE = 0, 1, 2, 3, 4


# ---------------------------------------------------------------- 工具

def parse_kinds(s):
    if not s:
        return list(KINDS)
    table = {"回答": "answer", "文章": "article", "想法": "pin",
             "answers": "answer", "articles": "article", "pins": "pin"}
    out = []
    for part in str(s).replace("，", ",").split(","):
        p = part.strip()
        if not p:
            continue
        k = table.get(p, p)
        if k not in KINDS:
            raise core.UsageError(f"未知内容类型：{p}（可选 answer/article/pin）")
        out.append(k)
    return out or list(KINDS)


def open_cookie(args):
    ck = args.cookie
    if args.cookie_file:
        if not os.path.exists(args.cookie_file):
            raise core.UsageError(f"cookie 文件不存在：{args.cookie_file}")
        ck = open(args.cookie_file, encoding="utf-8").read().strip()
    return ck


def comment_kinds(args):
    """--with-comments / comments 的默认范围：只回答与文章，想法要 -k pin 才抓。"""
    from zha_crawl import COMMENT_KINDS, COMMENT_RES
    if getattr(args, "kinds", None):
        return [k for k in parse_kinds(args.kinds) if k in COMMENT_RES]
    return list(COMMENT_KINDS)


def with_clone(proj, fn):
    """在数据库副本上跑，保证 `diff` / `--dry-run` 不动真库。"""
    proj.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    tmp = tempfile.mkdtemp(prefix="zha-preview-")
    dst = os.path.join(tmp, core.DB_NAME)
    shutil.copy2(proj.db_path, dst)
    clone = core.Project(proj.root, proj.token, proj.cookie, db_path=dst)
    try:
        return fn(clone)
    finally:
        clone.close()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 子命令

def cmd_init(args):
    root = os.path.abspath(args.project or os.getcwd())
    os.makedirs(root, exist_ok=True)
    cfg = args.token or core.guess_token_from_dir(root)
    if not cfg:
        raise core.UsageError("缺 token：把目录名设为 zhihu-<token>，或用 -t 指定")
    proj = core.Project(root, cfg, open_cookie(args) or "")
    proj.create_db = True
    proj.db  # 建库建表
    core.meta_set(proj.db, "token", cfg)
    core.meta_set(proj.db, "schema_version", core.TOOL_VERSION)
    core.meta_set(proj.db, "created_at", now())
    proj.db.commit()
    proj.save_token(cfg)
    if args.cookie or args.cookie_file:
        proj.save_cookie(proj.cookie)
        log(f"[init] cookie 已写入 {proj.cookie_path()}")
    log(f"[init] 账号就绪：{cfg}")
    log(f"       数据库 {proj.db_path}（所有账号共用这一个库）")
    log(f"       cookie 目录 {root}")
    if not args.no_probe and proj.cookie:
        try:
            cmd_probe(argparse.Namespace(project=root, token=cfg, cookie=None,
                                         cookie_file=None, no_db=False))
        except ZhaError as e:
            log(f"[init] 探测失败：{e}")
            log(f"[init] 若目录名不规则，请用 -t <token> 明确指定（当前推断为 {cfg}）")
    else:
        log("       下一步：补 cookie 后跑 `run -p 目标目录`")
    return EXIT_OK


def cmd_probe(args):
    proj = resolve_project(args.project, args.token, open_cookie(args))
    if os.path.exists(proj.db_path) and not getattr(args, "no_db", False):
        from zha_crawl import probe
        if probe(proj) is None:
            raise core.ZhaError(f"成员接口无数据：token「{proj.token}」可能不正确")
    else:
        from zha_core import Zhihu
        zh = Zhihu(proj.token, proj.cookie)
        j = zh.api(f"members/{proj.token}",
                   {"include": "answer_count,articles_count,pins_count,name,"
                               "headline,follower_count"})
        if not j:
            raise core.ZhaError("探测失败：接口无响应")
        log(f"[probe] {j.get('name')}（{proj.token}）回答 {j.get('answer_count')} / "
            f"文章 {j.get('articles_count')} / 想法 {j.get('pins_count')} / "
            f"粉丝 {j.get('follower_count')}")
        log(f"        {j.get('headline') or '（无签名）'}")
    return EXIT_OK


def cmd_crawl(args):
    proj = resolve_project(args.project, args.token, open_cookie(args))
    from zha_crawl import crawl
    run_id = start_run(proj.db, "crawl", proj.token)
    try:
        res = crawl(proj, parse_kinds(args.kinds), force=args.force, run_id=run_id)
        finish_run(proj.db, run_id, "ok", res)
    except ZhaError as e:
        finish_run(proj.db, run_id, "failed", note=str(e))
        raise
    return EXIT_OK


def cmd_fetch(args):
    proj = resolve_project(args.project, args.token, open_cookie(args))
    from zha_crawl import fetch
    run_id = start_run(proj.db, "fetch", proj.token)
    try:
        res = fetch(proj, parse_kinds(args.kinds))
        finish_run(proj.db, run_id, "ok", res)
    except ZhaError as e:
        finish_run(proj.db, run_id, "failed", note=str(e))
        raise
    return EXIT_OK


def cmd_render(args):
    proj = resolve_project(args.project, args.token, open_cookie(args))
    from zha_render import render
    run_id = start_run(proj.db, "render", proj.token)
    try:
        res = render(proj, parse_kinds(args.kinds), force=args.force)
        finish_run(proj.db, run_id, "ok", res)
    except ZhaError as e:
        finish_run(proj.db, run_id, "failed", note=str(e))
        raise
    return EXIT_OK


def cmd_comments(args):
    """抓「作者在评论区的讨论」：根评论翻到底，只落作者本人 + 读得懂所需的上下文。"""
    from zha_crawl import fetch_comments

    kinds = comment_kinds(args)

    def run_one(proj, quiet=False):
        run_id = start_run(proj.db, "comments", proj.token)
        try:
            res = fetch_comments(proj, kinds, max_pages=args.max_pages,
                                 child_pages=args.child_pages, force=args.force,
                                 limit_items=(args.items or None), quiet=quiet)
            finish_run(proj.db, run_id, "ok", res)
            return res
        except ZhaError as e:
            finish_run(proj.db, run_id, "failed", note=str(e))
            raise

    owners = core.db_owners()
    if args.all or (not (args.token or "").strip() and len(owners) > 1):
        if not owners:
            raise core.UsageError(
                f"库里还没有账号：{core.DB_PATH}\n先用 `init` / `run` / `import` 建库")
        proj = resolve_project(args.project, owners[0], open_cookie(args))
        bad = []
        for i, tok in enumerate(owners, 1):
            proj.token = tok
            log(f"\n──── ({i}/{len(owners)}) {tok} " + "─" * 36)
            try:
                run_one(proj)
            except AuthError as e:
                log(f"[comments] {tok} 登录态失效，后续账号中止：{e}")
                return e.code
            except ZhaError as e:
                log(f"[comments] {tok} 失败：{e}")
                bad.append(tok)
        if bad:
            log(f"[comments] {len(bad)}/{len(owners)} 个账号未完成：{'、'.join(bad)}")
            return EXIT_PARTIAL
        return EXIT_OK

    proj = resolve_project(args.project, args.token, open_cookie(args))
    run_one(proj)
    return EXIT_OK


def _final_verify(proj, run_id, res, cmd, quiet=False):
    from zha_verify import verify
    v = verify(proj, quiet=quiet)
    finish_run(proj.db, run_id, "ok" if v["ok"] else "verify-failed",
               {**res, "verify_ok": v["ok"]})
    if v["ok"]:
        if quiet:                     # 多账号批量时由汇总表统一呈现，不逐账号刷屏
            return EXIT_OK
        from zha_verify import stats as stats_fn
        log(f"[{cmd}] 完成，库已就绪：{proj.db_path}")
        stats_fn(proj)
        return EXIT_OK
    log(f"[{cmd}] 数据已入库，但校验未通过 —— 见上方 ✗ 项")
    return EXIT_VERIFY


def cmd_run(args):
    proj = resolve_project(args.project, args.token, open_cookie(args))
    from zha_crawl import crawl, fetch, fetch_comments, probe
    from zha_render import render
    run_id = start_run(proj.db, "run", proj.token)
    res = {}
    try:
        probe(proj)
        res["crawl"] = crawl(proj, parse_kinds(args.kinds), force=args.force, run_id=run_id)
        res["fetch"] = fetch(proj, parse_kinds(args.kinds))
        if getattr(args, "with_comments", False):
            res["comments"] = fetch_comments(proj, comment_kinds(args))
        res["render"] = render(proj, parse_kinds(args.kinds), force=args.force)
    except ZhaError as e:
        finish_run(proj.db, run_id, "failed", res, note=str(e))
        raise
    return _final_verify(proj, run_id, res, "run")


def _update_one(proj, args, quiet_verify=False):
    """单个账号的完整增量：重枚举 → 比对 → 失效改动项 → 补抓 → 渲染 → 校验。

    返回 {"code", "diff", "res"}；不抛异常之外的流程控制。
    """
    from zha_crawl import (crawl, diff, fetch, fetch_comments,  # noqa: F401
                           invalidate_changed, mark_gone, probe)
    from zha_render import render

    kinds = parse_kinds(args.kinds)
    run_id = start_run(proj.db, "update", proj.token)
    snap = snapshot_items(proj.db, proj.token)
    probe(proj, quiet=True)
    res = {"snapshot": snap}
    res["crawl"] = crawl(proj, kinds, force=True, run_id=run_id, quiet=quiet_verify)
    d = diff(proj, quiet=quiet_verify)
    res["diff"] = {k: {kk: len(vv) if isinstance(vv, list) else vv
                       for kk, vv in v.items()} for k, v in d.items()}
    changed = sum(len(d[k]["changed"]) for k in KINDS)
    if changed:
        invalidate_changed(proj, d)
        log(f"[update] {changed} 条内容有改动，正文将重抓")
    gone = mark_gone(proj, d)
    if gone:
        log(f"[update] {gone} 条内容已在知乎消失，标记 gone（正文保留）")
    new = sum(len(d[k]["added"]) for k in KINDS)
    if new:
        log(f"[update] 新增 {new} 条，将抓取正文")
    if args.dry_run:
        log("[update] --dry-run：到此为止，未抓正文、未改真库")
        finish_run(proj.db, run_id, "ok", res, note="dry-run")
        return {"code": EXIT_OK, "diff": d, "res": res}
    res["fetch"] = fetch(proj, kinds, quiet=quiet_verify)
    if getattr(args, "with_comments", False):
        res["comments"] = fetch_comments(proj, comment_kinds(args), quiet=quiet_verify)
    res["render"] = render(proj, kinds, quiet=quiet_verify)
    finish_run(proj.db, run_id, "ok", res)
    code = _final_verify(proj, run_id, res, "update", quiet=quiet_verify)
    return {"code": code, "diff": d, "res": res}


def _update_all(args, owners):
    """逐个账号跑完整 update；单账号失败不拖累其他账号。

    同一份 cookie 可读所有账号的公开内容，所以 cookie 只解析一次。
    """
    base = resolve_project(args.project, owners[0], open_cookie(args))
    log(f"[update] 多账号模式：共 {len(owners)} 个账号 "
        f"({'、'.join(owners)})")
    if not args.dry_run:
        log("[update] 逐个枚举会比单账号慢，中途 Ctrl-C 不会丢数据")

    results = {}

    def work(p):
        for i, tok in enumerate(owners, 1):
            p.token = tok
            log(f"\n──── ({i}/{len(owners)}) {tok} " + "─" * 36)
            t0 = time.time()
            try:
                out = _update_one(p, args, quiet_verify=True)
                results[tok] = dict(out, elapsed=time.time() - t0)
            except AuthError as e:
                # 同一个 cookie 失效，后面的账号也没法跑，直接收尾
                results[tok] = {"code": EXIT_AUTH, "err": str(e),
                                "elapsed": time.time() - t0}
                log(f"[update] {tok} 登录态失效，后续账号中止：{e}")
                break
            except ZhaError as e:
                results[tok] = {"code": e.code, "err": str(e),
                                "elapsed": time.time() - t0}
                log(f"[update] {tok} 失败：{e}")
            except Exception as e:                       # 单账号异常不影响批处理
                results[tok] = {"code": EXIT_PARTIAL, "err": repr(e),
                                "elapsed": time.time() - t0}
                log(f"[update] {tok} 异常：{e!r}")
            if i < len(owners) and not args.dry_run:
                time.sleep(2)

    if args.dry_run:
        with_clone(base, work)          # 全部账号都在副本上跑，真库零写入
    else:
        work(base)
    return _update_report(results, owners, args)


def _update_report(results, owners, args):
    """汇总表：每个账号新增/改动/消失 + 校验结果。"""
    log("\n" + "=" * 64)
    log("[update] 汇总" + ("（dry-run，未写入真库）" if args.dry_run else ""))
    bad, auth_failed = [], False
    for tok in owners:
        r = results.get(tok)
        if not r:
            log(f"  {tok:<26} 未执行")
            bad.append(tok)
            continue
        if r.get("err"):
            log(f"  {tok:<26} 失败：{r['err'][:64]}")
            bad.append(tok)
            auth_failed = auth_failed or r.get("code") == EXIT_AUTH
            continue
        d = r["diff"]
        n = sum(len(d[k]["added"]) for k in KINDS)
        c = sum(len(d[k]["changed"]) for k in KINDS)
        g = sum(len(d[k]["gone"]) for k in KINDS)
        ok = r["code"] == EXIT_OK
        log(f"  {tok:<26} 新增 {n:>4}  改动 {c:>4}  消失 {g:>3}  "
            f"校验 {'✓' if ok else '✗'}  {r.get('elapsed', 0):>4.0f}s")
        if not ok:
            bad.append(tok)
    if not bad:
        log("[update] 全部账号更新完成")
        return EXIT_OK
    log(f"[update] {len(bad)}/{len(owners)} 个账号未通过：{'、'.join(bad)}")
    return EXIT_AUTH if auth_failed else EXIT_VERIFY


def cmd_update(args):
    tok_arg = (args.token or "").strip()
    if args.all and tok_arg:
        raise core.UsageError("--all 与 -t 互斥：更新全部账号用 --all，"
                              "只更一个用 -t <token>（二者都空时多账号库默认全部更新）")
    owners = core.db_owners()
    if args.all or (not tok_arg and len(owners) > 1):
        if not owners:
            raise core.UsageError(
                f"库里还没有账号：{core.DB_PATH}\n"
                "先用 `init -t <token>` / `run` / `import <旧项目>` 建库")
        return _update_all(args, owners)
    proj = resolve_project(args.project, args.token, open_cookie(args))
    if args.dry_run:
        return with_clone(proj, lambda p: _update_one(p, args)["code"])
    return _update_one(proj, args)["code"]


def cmd_diff(args):
    """只看变更：不动真库，在副本上跑一遍枚举+比对。"""
    proj = resolve_project(args.project, args.token, open_cookie(args))
    from zha_crawl import crawl, diff

    def job(p):
        run_id = start_run(p.db, "diff", p.token)
        snapshot_items(p.db, p.token)
        crawl(p, parse_kinds(args.kinds), force=True, run_id=run_id)
        d = diff(p)
        finish_run(p.db, run_id, "ok",
                   {k: {kk: len(vv) if isinstance(vv, list) else vv
                        for kk, vv in v.items()} for k, v in d.items()})
        log("[diff] 真库未改动（本次在副本上比对）")
        return EXIT_OK

    return with_clone(proj, job)


def cmd_verify(args):
    proj = resolve_project(args.project, args.token, open_cookie(args), need_cookie=False)
    from zha_verify import verify
    v = verify(proj, quiet=args.quiet)
    return EXIT_OK if v["ok"] else EXIT_VERIFY


def cmd_stats(args):
    proj = resolve_project(args.project, args.token, open_cookie(args), need_cookie=False)
    from zha_verify import stats
    out = stats(proj, quiet=args.quiet)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return EXIT_OK


def _find_item(con, iid, kind=None):
    if kind:
        return con.execute("SELECT * FROM items WHERE kind=? AND id=?", (kind, iid)).fetchone()
    for k in KINDS:
        r = con.execute("SELECT * FROM items WHERE kind=? AND id=?", (k, iid)).fetchone()
        if r:
            return r
    return None


def cmd_show(args):
    con = core.connect(core.DB_PATH)
    r = _find_item(con, args.id, args.kind)
    if not r:
        raise core.UsageError(f"库里没有 {args.id}（可用 `search 关键词` 或 `accounts` 先看）")
    import datetime as dt

    def fmts(t):
        return dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"

    log(f"# {r['title']}")
    log(f"{KIND_CN[r['kind']]} · {r['url']}")
    log(f"账号 {r['owner']} · 发布 {fmts(r['created'])} / 更新 {fmts(r['updated'])} · "
        f"赞 {r['voteup'] if r['voteup'] is not None else '-'} · "
        f"评论 {r['comments'] if r['comments'] is not None else '-'} · "
        f"{r['md_chars'] or 0} 字 · 状态 {r['status']}")
    if not args.no_body:
        log("-" * 60)
        body = r["content_md"] or "（正文未入库）"
        first = body.split("\n", 1)[0].strip()
        if first == f"# {(r['title'] or '').strip()}":   # 去掉与标题重复的一级标题
            body = body.split("\n", 1)[1].lstrip("\n")
        print(body)

    if not args.no_comments:
        cms = con.execute(
            "SELECT author_name, created, like_count, is_context, content_text "
            "FROM comments WHERE kind=? AND item_id=? ORDER BY COALESCE(created,0)",
            (r["kind"], r["id"])).fetchall()
        mine = [c for c in cms if not c["is_context"]]
        if cms:
            log("-" * 60)
            log(f"评论区（作者本人 {len(mine)} 条"
                + (f"，另有 {len(cms)-len(mine)} 条路人评论作上下文" if len(cms) > len(mine) else "")
                + "）")
            for c in cms:
                tag = "作者" if not c["is_context"] else "路人"
                when = (dt.datetime.fromtimestamp(c["created"]).strftime("%Y-%m-%d")
                        if c["created"] else "-")
                log(f"  [{tag}] {c['author_name'] or '?':<12} {when}  ▲{c['like_count'] or 0}")
                for line in (c["content_text"] or "").splitlines() or [""]:
                    log(f"      {line}")
    return EXIT_OK


def cmd_search(args):
    """跨账号检索：默认搜全库，-t 可只看某个账号。"""
    con = core.connect(core.DB_PATH)
    kw = args.keyword
    like = f"%{kw}%"
    sql = ("SELECT owner,kind,id,title,url,content_md,created FROM items "
           "WHERE (content_md LIKE ? OR title LIKE ?)")
    params = [like, like]
    owner = (args.token or "").strip()
    if owner:
        sql += " AND owner=?"
        params.append(owner)
    if args.kind:
        sql += " AND kind=?"
        params.append(args.kind)
    sql += " ORDER BY created DESC LIMIT ?"
    params.append(args.limit)
    rows = con.execute(sql, params).fetchall()
    if not rows:
        log(f"没有命中「{kw}」" + (f"（范围：{owner}）" if owner else "（全库）"))
        return EXIT_OK
    for r in rows:
        idx = (r["content_md"] or "").find(kw)
        snippet = ""
        if idx >= 0:
            s = max(0, idx - 40)
            snippet = "…" + (r["content_md"] or "")[s:idx + len(kw) + 60].replace("\n", " ") + "…"
        log(f"[{KIND_CN[r['kind']]}][{r['owner']}] {r['id']}  {r['title']}")
        if snippet:
            log(f"    {snippet}")
    log(f"共 {len(rows)} 条（最多显示 {args.limit}）")
    return EXIT_OK


def cmd_accounts(args):
    """列出库里所有账号及其条目数。"""
    if not os.path.exists(core.DB_PATH):
        raise core.UsageError(f"还没有数据库：{core.DB_PATH}\n先跑 `init` 或 `import`")
    con = core.connect(core.DB_PATH)
    rows = con.execute("""
        SELECT t.token AS token, COALESCE(m.name,'') AS name,
               COALESCE(m.headline,'') AS headline, m.checked_at AS checked_at,
               SUM(CASE WHEN i.kind='answer' AND i.status='ok' THEN 1 ELSE 0 END) AS answers,
               SUM(CASE WHEN i.kind='article' AND i.status='ok' THEN 1 ELSE 0 END) AS articles,
               SUM(CASE WHEN i.kind='pin' AND i.status='ok' THEN 1 ELSE 0 END) AS pins,
               SUM(CASE WHEN i.content_md IS NOT NULL AND i.content_md<>'' THEN 1 ELSE 0 END) AS rendered
        FROM (SELECT token FROM members
              UNION SELECT owner FROM items WHERE COALESCE(owner,'')<>'') t
        LEFT JOIN members m ON m.token=t.token
        LEFT JOIN items i ON i.owner=t.token
        GROUP BY t.token ORDER BY answers DESC
    """).fetchall()
    if not rows:
        log("库里还没有账号")
        return EXIT_OK
    log(f"数据库 {core.DB_PATH}")
    total = 0
    for r in rows:
        n = (r["answers"] or 0) + (r["articles"] or 0) + (r["pins"] or 0)
        total += n
        log(f"  {r['token']:<24} {r['name'] or '（未探测昵称）':<14}"
            f" 回答 {r['answers'] or 0:>4} 文章 {r['articles'] or 0:>3}"
            f" 想法 {r['pins'] or 0:>4}  已渲染 {r['rendered'] or 0:>5}")
        if r["headline"]:
            log(f"  {'':<24} {r['headline'][:60]}")
    log(f"合计 {len(rows)} 个账号 / {total} 条内容")
    return EXIT_OK


def cmd_import(args):
    from zha_import import build_project, run as import_run
    root = os.path.abspath(args.legacy or args.project)
    if not os.path.isdir(root):
        raise core.UsageError(f"目录不存在：{root}")
    proj = build_project(root, args.token)
    log(f"[import] 源项目 {root}\n         → 账号 {proj.token} 入库 {proj.db_path}")
    counts = import_run(proj, root, dry_run=args.dry_run)
    if args.dry_run:
        return EXIT_OK
    from zha_verify import stats, verify
    stats(proj)
    v = verify(proj)
    return EXIT_OK if v["ok"] else EXIT_VERIFY


def cmd_import_docs(args):
    """把 docx/pdf 导出包导入库（纯本地解析，不需要 cookie）。"""
    from zha_import_docx import run as docs_run, refresh_member

    root = os.path.abspath(args.path)
    if not os.path.isdir(root):
        raise core.UsageError(f"目录不存在：{root}")
    proj = core.Project(root, "", "", db_path=args.db)
    proj.create_db = True
    # 账号：-t 显式指定；否则先用文档里的作者名，再退回目录名
    owner = (args.token or "").strip()
    if not owner:
        docs = __import__("zha_import_docx").collect(root, quiet=True)
        from collections import Counter
        names = Counter(d.get("author") for d in docs if d.get("author"))
        owner = (names.most_common(1)[0][0] if names
                 else os.path.basename(root.rstrip("/")))
        log(f"[info] 未指定 -t，用作者名作为账号：{owner}")
    proj.token = owner
    log(f"[import-docs] {root}\n              → 账号 {owner} 入库 {proj.db_path}")
    res = docs_run(proj, root, dry_run=args.dry_run, name=owner)
    if args.dry_run:
        return EXIT_OK
    from zha_verify import stats, verify
    stats(proj)
    v = verify(proj)
    return EXIT_OK if v["ok"] else EXIT_VERIFY


def cmd_import_pdf(args):
    """导入单个 pdf：有文字层按目录拆篇，纯图片自动 OCR 切帖，全部与库内判重。"""
    from zha_import_pdf import run as pdf_run

    path = os.path.abspath(args.path)
    if not os.path.isfile(path):
        raise core.UsageError(f"文件不存在：{path}")
    proj = core.Project(os.path.dirname(path), "", "", db_path=args.db)
    proj.create_db = True
    owner = (args.token or "").strip()
    if not owner:
        owner = os.path.splitext(os.path.basename(path))[0]
        log(f"[warn] 未指定 -t，用文件名作为账号：{owner}")
    proj.token = owner
    log(f"[import-pdf] {os.path.basename(path)}\n              → 账号 {owner} 入库 {proj.db_path}")
    res = pdf_run(proj, path, owner, dry_run=args.dry_run,
                  force_ocr=args.ocr, pages=args.pages, dpi=args.dpi)
    if args.dry_run:
        return EXIT_OK
    from zha_verify import stats, verify
    stats(proj)
    v = verify(proj)
    return EXIT_OK if v["ok"] else EXIT_VERIFY


def cmd_import_odt(args):
    """把 odt 汇编（一条内容一段）导入库：纯本地解析，不需要 cookie。"""
    from zha_import_odt import run as odt_run

    paths = []
    for p in args.paths:
        p = os.path.abspath(p)
        if os.path.isdir(p):
            paths += [os.path.join(p, f) for f in sorted(os.listdir(p))
                      if f.lower().endswith(".odt")]
        elif os.path.isfile(p):
            paths.append(p)
        else:
            raise core.UsageError(f"文件或目录不存在：{p}")
    if not paths:
        raise core.UsageError("没找到 .odt 文件")

    proj = core.Project(os.path.dirname(paths[0]), "", "", db_path=args.db)
    proj.create_db = True
    owner = (args.token or "").strip()
    log(f"[import-odt] {len(paths)} 个文件\n              → 入库 {proj.db_path}" +
        (f"（账号 {owner}）" if owner else "（账号取文档里的作者名）"))
    res = odt_run(proj, paths, dry_run=args.dry_run, kind=args.kind, owner=owner)
    if args.dry_run:
        return EXIT_OK
    from zha_verify import stats, verify
    for p, who, _n, _k, _s in res["report"]:
        proj.token = who
        stats(proj)
    v = verify(proj)
    return EXIT_OK if v["ok"] else EXIT_VERIFY


def cmd_set_cookie(args):
    proj = resolve_project(args.project, args.token, open_cookie(args))
    ck = open_cookie(args) or input("粘贴整行 Cookie（k=v; k=v）后回车：").strip()
    if not ck:
        raise core.UsageError("没有拿到 cookie")
    from zha_core import Zhihu
    zh = Zhihu(proj.token, ck)
    j = zh.api(f"members/{proj.token}", {"include": "name"})
    if not j:
        raise core.AuthError("Cookie 验证失败：接口无正常响应")
    proj.save_cookie(ck)
    log(f"[set-cookie] 验证通过（{j.get('name')}），已写入 {proj.cookie_path()}")


def cmd_grab_cookie(args):
    """从本机浏览器自动取 z_c0（httpOnly，手抄很麻烦）。"""
    import zha_cookie

    say = (lambda *a, **k: None) if args.quiet else log
    cookies, meta = zha_cookie.read_cookies(
        user_data_dir=args.user_data_dir, browser=args.browser,
        profile=args.profile, port=args.port, timeout=args.timeout)
    say(f"[grab-cookie] {meta['browser']} · {meta['profile']}"
        f"（{meta['dir']}）共读到 {meta['total']} 条 cookie")

    line, info = zha_cookie.build_cookie_line(cookies)
    say(f"[grab-cookie] 知乎字段 {len(info['fields'])} 个：{', '.join(info['fields'])}")
    say(f"[grab-cookie] z_c0 {info['z_c0_len']} 字节，前缀 {info['z_c0_prefix']}…，"
        f"到期 {info['expires']}")

    if not args.no_verify:
        j = zha_cookie.verify(line)
        say(f"[grab-cookie] 验证通过：{j.get('name')}（{j.get('url_token')}）")

    root = os.path.abspath(args.project) if args.project else core.TOOL_ROOT
    proj = core.Project(root, args.token or "", line)
    existed = bool(core.read_cookie_file(proj.cookie_path()))
    proj.save_cookie(line)
    log(f"[grab-cookie] {'已覆盖' if existed else '已写入'} {proj.cookie_path()}（权限 600）")
    if args.show:
        log(line)
    else:
        say("[grab-cookie] 明文未打印；要看就加 --show")
    return EXIT_OK


# ---------------------------------------------------------------- 参数

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-p", "--project", help="旧项目目录（取 cookie/token；数据库固定在工具目录）")
    common.add_argument("-t", "--token",
                        help="账号 token（update 省略时更新全部账号；其他命令在多账号库中必填）")
    common.add_argument("--cookie", help="直接给整行 cookie")
    common.add_argument("--cookie-file", help="cookie 文件路径")
    common.add_argument("-q", "--quiet", action="store_true", help="少输出")

    ap = argparse.ArgumentParser(
        prog="zhihu_archive.py",
        description="知乎用户内容全量归档 / 增量更新（内容全部存入 SQLite）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例（数据库固定为 ./data/archive.db，所有账号共用）：
  ./zhihu_archive.py accounts                              # 看库里有哪些账号
  ./zhihu_archive.py grab-cookie                           # 从本机浏览器取登录 Cookie
  ./zhihu_archive.py grab-cookie --browser edge            # 浏览器有多个时指定一个
  ./zhihu_archive.py init    -t 31-84-60-18-88 --cookie-file <cookie>
  ./zhihu_archive.py run     -t 31-84-60-18-88             # 首次全量
  ./zhihu_archive.py update                                 # 多账号库：全部更新
  ./zhihu_archive.py update  --all                          # 同上，写得更明确
  ./zhihu_archive.py update  -t 31-84-60-18-88              # 只更新这一个账号
  ./zhihu_archive.py update  --all --dry-run                # 全账号只预演，不动库
  ./zhihu_archive.py import  ~/MyData/知乎爬取牛人文章/zhihu-ebeijiu
  ./zhihu_archive.py search  半导体                         # 跨账号检索
  ./zhihu_archive.py show    2097100759204630718
""")
    ap.add_argument("--version", action="version",
                    version=f"zha_user_archive_tool {core.TOOL_VERSION}")
    sub = ap.add_subparsers(dest="cmd", metavar="<子命令>")

    p = sub.add_parser("init", parents=[common], help="初始化项目与数据库")
    p.add_argument("--no-probe", action="store_true", help="不探测账号")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("probe", parents=[common], help="匿名探测账号与内容量")
    p.add_argument("--no-db", action="store_true", help="不写库，只打印")
    p.set_defaults(func=cmd_probe)

    for name, fn, help_text in (("crawl", cmd_crawl, "枚举条目 ID 与元数据"),
                                ("fetch", cmd_fetch, "抓正文（缺失即补）"),
                                ("render", cmd_render, "正文转 Markdown 入库")):
        p = sub.add_parser(name, parents=[common], help=help_text)
        p.add_argument("-k", "--kinds", help="限定类型：answer,article,pin")
        p.add_argument("--force", action="store_true",
                       help="crawl 重头枚举 / render 全量重渲染")
        p.set_defaults(func=fn)

    p = sub.add_parser("comments", parents=[common],
                       help="抓评论区里作者本人的讨论（增量、可断点续传）")
    p.add_argument("-k", "--kinds", help="限定类型：answer,article,pin（默认回答+文章）")
    p.add_argument("--all", action="store_true", help="库里所有账号一起抓")
    p.add_argument("--max-pages", type=int, default=0,
                   help="每条内容最多翻几页根评论（0 = 不限，默认）")
    p.add_argument("--child-pages", type=int, default=None,
                   help="每层楼中楼最多翻几页（默认不限；0 = 只用接口内联的前 2 条）")
    p.add_argument("--items", type=int, default=0, help="本次最多处理几条内容（试跑用）")
    p.add_argument("--force", action="store_true", help="已抓完的也重抓")
    p.set_defaults(func=cmd_comments)

    p = sub.add_parser("run", parents=[common], help="首次全量：探测→枚举→抓正文→渲染→校验")
    p.add_argument("-k", "--kinds", help="限定类型：answer,article,pin")
    p.add_argument("--force", action="store_true", help="忽略断点，从头拉")
    p.add_argument("--with-comments", action="store_true",
                   help="顺带抓评论区里作者本人的讨论")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("update", parents=[common],
                       help="增量更新：重枚举→比对→补抓→渲染→校验")
    p.add_argument("-k", "--kinds", help="限定类型：answer,article,pin")
    p.add_argument("--all", action="store_true",
                   help="更新库里全部账号（多账号库不带 -t 时也是全部）")
    p.add_argument("--dry-run", action="store_true", help="只预演比对，不动真库")
    p.add_argument("--with-comments", action="store_true",
                   help="顺带抓评论区里作者本人的讨论")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("diff", parents=[common], help="只看新增/消失/被编辑（不动库）")
    p.add_argument("-k", "--kinds", help="限定类型")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("verify", parents=[common], help="质量校验")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("stats", parents=[common], help="统计概览")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("show", parents=[common], help="打印单条正文")
    p.add_argument("id", help="内容 ID")
    p.add_argument("-k", "--kind", choices=KINDS, help="类型（默认自动找）")
    p.add_argument("--no-body", action="store_true", help="只看元数据")
    p.add_argument("--no-comments", action="store_true", help="不打印评论区")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("search", parents=[common], help="全文关键词检索")
    p.add_argument("keyword", help="关键词")
    p.add_argument("-k", "--kind", choices=KINDS, help="限定类型")
    p.add_argument("--limit", type=int, default=20, help="最多显示多少条")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("import", parents=[common], help="迁移旧 md 项目进库")
    p.add_argument("legacy", nargs="?", help="旧项目目录（含 _raw/ 与 answers/）")
    p.add_argument("--dry-run", action="store_true", help="只统计不写库")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("import-docs", parents=[common],
                       help="导入 docx/pdf 导出包（文章/想法/问答）")
    p.add_argument("path", help="导出包目录（含 知乎文章/ 知乎想法/ 知乎问答.docx）")
    p.add_argument("--db", help="指定数据库（默认 ./data/archive.db）")
    p.add_argument("--dry-run", action="store_true", help="只解析与判重，不写库")
    p.set_defaults(func=cmd_import_docs)

    p = sub.add_parser("import-pdf", parents=[common],
                       help="导入单个 pdf（有文字层按目录拆篇；纯图片自动 OCR 切帖）")
    p.add_argument("path", help="pdf 文件路径")
    p.add_argument("--db", help="指定数据库（默认 ./data/archive.db）")
    p.add_argument("--dry-run", action="store_true", help="只解析与判重，不写库")
    p.add_argument("--ocr", action="store_true", help="强制走 OCR（忽略文字层）")
    p.add_argument("--pages", help='只处理这些页，如 "49-52"（OCR 调试用）')
    p.add_argument("--dpi", type=int, default=150, help="OCR 渲染 DPI（默认 150）")
    p.set_defaults(func=cmd_import_pdf)

    p = sub.add_parser("import-odt", parents=[common],
                       help="导入 odt 汇编（一条内容一段，自动判重）")
    p.add_argument("paths", nargs="+", help="odt 文件或含 odt 的目录")
    p.add_argument("--db", help="指定数据库（默认 ./data/archive.db）")
    p.add_argument("--dry-run", action="store_true", help="只解析与判重，不写库")
    p.add_argument("-k", "--kind", choices=KINDS, default="article",
                   help="统一记为哪种类型（默认 article）")
    p.set_defaults(func=cmd_import_odt)

    p = sub.add_parser("accounts", parents=[common], help="列出库里所有账号")
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("set-cookie", parents=[common], help="更新登录 Cookie")
    p.set_defaults(func=cmd_set_cookie)

    p = sub.add_parser("grab-cookie", parents=[common],
                       help="从本机浏览器自动取登录 Cookie（免手抄 z_c0）")
    p.add_argument("--browser", choices=["chrome", "chromium", "edge", "brave"],
                   help="指定浏览器（默认自动探测已登录的那个）")
    p.add_argument("--profile", default="Default",
                   help='浏览器配置名（默认 Default；多用户可试 "Profile 1"）')
    p.add_argument("--user-data-dir", help="直接指定浏览器用户数据目录")
    p.add_argument("--port", type=int, default=0, help="调试端口（默认自动挑空闲端口）")
    p.add_argument("--timeout", type=int, default=60, help="等浏览器起来的秒数（默认 60）")
    p.add_argument("--no-verify", action="store_true", help="跳过登录态接口校验")
    p.add_argument("--show", action="store_true", help="打印 cookie 明文（默认只显示掩码）")
    p.set_defaults(func=cmd_grab_cookie)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "cmd", None):
        ap.print_help()
        return EXIT_USAGE
    try:
        # grab-cookie 只用标准库：缺依赖时也得能跑，否则「取 cookie」这一步先卡死
        if args.cmd != "grab-cookie":
            core.ensure_runtime()
        return args.func(args) or EXIT_OK
    except ZhaError as e:
        log(f"\n[{type(e).__name__}] {e}")
        return e.code
    except KeyboardInterrupt:
        log("\n已中断（进度已保存，重跑可续传）")
        return 130


if __name__ == "__main__":
    sys.exit(main())
