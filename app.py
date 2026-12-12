#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
crawl4ai 交互式采集服务（本地优先 / 不出网 / 免费）
- POST /api/crawl      {url, use_llm?}  -> 抓取转 Markdown，存历史
- GET  /api/history?q= -> 历史列表（支持按 url/title 关键字搜索）
- GET  /api/crawls/<id>-> 单条详情（含 markdown / 抽取 json）
- GET  /api/crawls/<id>/download -> 下载 .md
- GET  /api/crawls/<id>  (DELETE) -> 删除
- GET  /               -> 前端页面
"""
import os
import sys
import io
import json
import sqlite3
import re
import html
import datetime
import time
import asyncio
import subprocess
import urllib.parse
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 分类层级：category 字段用 "父::子" 编码两级（现有单级值不变，零迁移）
CAT_SEP = "::"
CAT_MAX = 80          # 两级合计放宽到 80（单级仍限 30）

# ---------- 清掉代理，避免 Chromium 继承死代理 ----------
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy", "no_proxy"):
    os.environ.pop(_k, None)

# ---------- stdio 强制 UTF-8 ----------
# pythonw + cmd 重定向到 server.log 时，stdout 默认跟随系统 GBK 编码，
# 打印 ✓ 等非 GBK 字符会抛 UnicodeEncodeError（曾炸掉 playwright 拦截兜底）。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ---------- 子进程全局静默（不弹 cmd 黑窗） ----------
# 服务以 pythonw（无控制台）运行时，yt-dlp/ffmpeg 等控制台子进程会各自弹
# 新控制台窗口（闪现）。这里给 subprocess.run 打全局补丁：默认加
# CREATE_NO_WINDOW，子进程继承不可见控制台，输出照常捕获。
import subprocess as _subprocess
if os.name == "nt":
    _orig_subprocess_run = _subprocess.run
    _CREATE_NO_WINDOW = 0x08000000

    def _quiet_run(*args, **kwargs):
        kwargs.setdefault("creationflags", _CREATE_NO_WINDOW)
        return _orig_subprocess_run(*args, **kwargs)

    _subprocess.run = _quiet_run

    # playwright 的 node 驱动走 asyncio 子进程，同样静默
    _orig_cse = asyncio.create_subprocess_exec
    _orig_css = asyncio.create_subprocess_shell

    def _quiet_cse(*args, **kwargs):
        kwargs["creationflags"] = _CREATE_NO_WINDOW | kwargs.get("creationflags", 0)
        return _orig_cse(*args, **kwargs)

    def _quiet_css(*args, **kwargs):
        kwargs["creationflags"] = _CREATE_NO_WINDOW | kwargs.get("creationflags", 0)
        return _orig_css(*args, **kwargs)

    asyncio.create_subprocess_exec = _quiet_cse
    asyncio.create_subprocess_shell = _quiet_css

BASE = os.path.dirname(os.path.abspath(__file__))
CRAWLS_DIR = os.path.join(BASE, "crawls")
DB = os.path.join(BASE, "crawls.db")
PORT = int(os.environ.get("PORT", "8788"))
os.makedirs(CRAWLS_DIR, exist_ok=True)

# ---------- 视频整理（视频号/抖音） ----------
import video_downloader as vdl
import video_pipeline as vp

# ---------- 文章/笔记采集（公众号 / 小红书） ----------
try:
    import article_ingest as ai
except Exception as _aie:
    ai = None
    print("[warn] article_ingest 加载失败:", _aie, file=sys.stderr)

# 文章落库目录（Obsidian）：可用环境变量 ARTICLE_VAULT_DIR 覆盖
_ART_VAULT_DEFAULT = r"E:\Workbuddy\Claw\08-文章笔记"
ART_VAULT = (os.environ.get("ARTICLE_VAULT_DIR")
             or (_ART_VAULT_DEFAULT if os.path.isdir(os.path.dirname(_ART_VAULT_DEFAULT))
                 else os.path.join(BASE, "articles_vault")))
os.makedirs(ART_VAULT, exist_ok=True)

# ---------- VoiceStudio 本地 TTS 桥接 ----------
try:
    import voice_tts as vt
except Exception as _vte:
    vt = None
    print("[warn] voice_tts 加载失败:", _vte, file=sys.stderr)

TTS_OUT = os.path.join(BASE, "tts_out")
os.makedirs(TTS_OUT, exist_ok=True)

# ---------- 第三步：要点解析（文字类，复用 video_pipeline 的 Ollama） ----------
try:
    import content_analyze as ca
except Exception as _cae:
    ca = None
    print("[warn] content_analyze 加载失败:", _cae, file=sys.stderr)

# ---------- 抖音主页采集 ----------
try:
    import douyin_profile as dp
except Exception as _dpe:  # 依赖缺失不让整个服务挂掉
    dp = None
    print("[warn] douyin_profile 加载失败:", _dpe, file=sys.stderr)

# ---------- 抖音评论采集（MediaCrawler 评论接口设计借鉴） ----------
try:
    import douyin_comments as dcm
except Exception as _dcme:
    dcm = None
    print("[warn] douyin_comments 加载失败:", _dcme, file=sys.stderr)

# ---------- Twitter/X 采集（单条推文 + 账号推文清单） ----------
try:
    import twitter_ingest as twi
except Exception as _twe:
    twi = None
    print("[warn] twitter_ingest 加载失败:", _twe, file=sys.stderr)

_profile_lock = threading.Lock()   # 主页采集互斥：playwright 实例只跑一个

# ---------- 公众号批量采集（ltaoo mp/ 接口：按号拉历史文章清单） ----------
try:
    import wechat_mp as wmp
except Exception as _wmpe:
    wmp = None
    print("[warn] wechat_mp 加载失败:", _wmpe, file=sys.stderr)

# ---------- 技能包蒸馏（独立功能卡：对已存档笔记选择性蒸馏） ----------
_distill_state = {"running": False, "total": 0, "done": 0, "current": "", "results": []}
_distill_lock = threading.Lock()   # 蒸馏互斥：Ollama 串行，防打爆

# UI 弹窗驻留状态（预览浏览器失焦重载页面后恢复弹窗；服务端为权威存储，
# 预览环境的 sessionStorage/localStorage 分区可能随回收清空）
_ui_modal_state = {"fn": "", "args": [], "ts": 0}

def _skillpack_vault_dirs():
    """候选笔记的两个来源目录（视频 vault + 文章 vault）"""
    return [d for d in dict.fromkeys([vp.VAULT, ART_VAULT]) if os.path.isdir(d)]

def _skillpack_candidates():
    """扫描 vault 存档笔记，判定哪些带≥500字转写全文（可蒸馏）"""
    import skill_distill as sd
    out = []
    for d in _skillpack_vault_dirs():
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".md") or "技能包" in fn:
                continue
            fp = os.path.join(d, fn)
            try:
                with io.open(fp, "r", encoding="utf-8", errors="replace") as f:
                    md = f.read()
            except Exception:
                continue
            tr, _kind = sd.extract_transcript_from_note(md)
            m1 = re.search(r"^# (.+)$", md, re.M)
            m2 = re.search(r"^> 来源：(.+)$", md, re.M)
            st = os.stat(fp)
            out.append({
                "file": fp, "dir": os.path.basename(d),
                "title": (m1.group(1).strip() if m1 else fn[:-3])[:90],
                "url": m2.group(1).strip() if m2 else "",
                "has_tr": bool(tr), "tr_len": len(tr),
                "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
            })
    return out

def _distill_worker(files):
    """后台串行蒸馏：读存档 md → 抽转写 → sd.distill（判定/能力卡/落库/同步 LifeQA）"""
    import skill_distill as sd
    try:
        for fp in files:
            _distill_state["current"] = os.path.basename(fp)
            item = {"file": fp, "name": os.path.basename(fp)}
            try:
                with io.open(fp, "r", encoding="utf-8", errors="replace") as f:
                    md = f.read()
                tr, _kind = sd.extract_transcript_from_note(md)
                if not tr:
                    item.update(ok=False, reason="无≥500字转写全文，跳过")
                else:
                    m1 = re.search(r"^# (.+)$", md, re.M)
                    m2 = re.search(r"^> 来源：(.+)$", md, re.M)
                    meta = {"title": (m1.group(1).strip() if m1 else
                                      os.path.basename(fp)[:-3]),
                            "url": (m2.group(1).strip() if m2 else ""),
                            "source": "manual",
                            "slug": os.path.splitext(os.path.basename(fp))[0]}
                    r = sd.distill(tr, meta, write_vault=True, sync_lifeqa=True)
                    item.update(r)
                    item["title"] = meta["title"]
            except Exception as e:
                item.update(ok=False, error=f"{type(e).__name__}: {e}")
            _distill_state["results"].append(item)
            _distill_state["done"] += 1
    finally:
        _distill_state["running"] = False
        _distill_state["current"] = ""

# ---------- 📌 要点解析回填（工具箱功能卡①：给缺解析的已入库笔记补跑第三步） ----------
_analysis_state = {"running": False, "total": 0, "done": 0, "current": "", "results": []}
_analysis_lock = threading.Lock()

def _analysis_candidates():
    """扫描 articles 表：已入库、有 vault 文件、缺「📌 要点解析」段的记录。
    排除免解析来源（抖音音乐=极简笔记照搬、VOA=照搬+播放器）。"""
    out = []
    with db() as c:
        rows = c.execute(
            "SELECT id, title, source, platform, created_at, vault_path FROM articles "
            "WHERE status='done' AND vault_path!='' AND platform!='douyin_music' "
            "AND (source IS NULL OR source NOT LIKE 'VOA%') "
            "ORDER BY created_at DESC").fetchall()
    for rid, title, source, platform, created_at, vp_ in rows:
        if not vp_ or not os.path.isfile(vp_):
            continue
        try:
            with io.open(vp_, "r", encoding="utf-8") as f:
                md = f.read()
        except Exception:
            continue
        if "📌 要点解析" in md or len(md) < ca.MIN_TEXT_CHARS:
            continue
        out.append({"id": rid, "title": (title or "")[:90], "source": source or "",
                    "created_at": created_at or "", "chars": len(md)})
    return out

def _analysis_worker(ids):
    """后台串行回填：读 vault md → analyze_and_decorate → 原地写回 + 同步 md_len。
    每条独立容错，一条失败不拖垮整批（与蒸馏批次同策略）。"""
    try:
        for aid in ids:
            _analysis_state["current"] = aid
            item = {"id": aid, "title": aid}
            try:
                with db() as c:
                    row = c.execute("SELECT title, vault_path FROM articles WHERE id=?",
                                    (aid,)).fetchone()
                if not row or not row[1] or not os.path.isfile(row[1]):
                    item.update(ok=False, error="记录不存在或缺 vault 文件")
                else:
                    item["title"] = (row[0] or "")[:90]
                    with io.open(row[1], "r", encoding="utf-8") as f:
                        md = f.read()
                    if "📌 要点解析" in md:
                        item.update(ok=False, reason="已含要点解析，跳过")
                    else:
                        dec = ca.analyze_and_decorate(md)
                        res = dec["analyze"]
                        if not res.get("ok"):
                            item.update(ok=False, error=res.get("error", "解析输出为空"))
                        else:
                            with io.open(row[1], "w", encoding="utf-8") as f:
                                f.write(dec["md"])
                            with db() as c:
                                c.execute("UPDATE articles SET md_len=? WHERE id=?",
                                          (len(dec["md"]), aid))
                            item.update(ok=True, summary=(res.get("summary") or "")[:80],
                                        points=len(res.get("points") or []),
                                        tags=res.get("tags") or [],
                                        md_len=len(dec["md"]))
            except Exception as e:
                item.update(ok=False, error=f"{type(e).__name__}: {e}")
            _analysis_state["results"].append(item)
            _analysis_state["done"] += 1
    finally:
        _analysis_state["running"] = False
        _analysis_state["current"] = ""

# ---------- 🔁 记录升级（工具箱功能卡④：旧视频蒸馏升级 + 抖音AI解析回填） ----------
# 老记录入库时是「单段直蒸」旧解析 + 无抖音AI解析；此工具按新流水线原地升级：
#   蒸馏升级 = 对「语音转写全文」重跑时间轴分段蒸馏（无 segments 时退化为第N段 map-reduce）
#   AI回填   = 抓抖音官方「章节要点」卡（aweme_detail.recommend_chapter_info）追加
_upg_state = {"running": False, "total": 0, "done": 0, "current": "", "results": []}
_upg_lock = threading.Lock()
_UPGRADE_MIN_CHARS = 1500   # 转写低于此长度不值得重蒸（单段直蒸与旧结果差异极小）

def _extract_transcript(md):
    """从笔记里抠「## 语音转写全文」正文（到下一个 ## 或 --- 为止）。
    标题可能带字数标注后缀（## 语音转写全文（3,241 字）），正文首行若有同款标注也剥掉。"""
    if "## 语音转写全文" not in md:
        return ""
    t = md.split("## 语音转写全文", 1)[1]
    for stop in ("\n## ", "\n---\n"):
        i = t.find(stop)
        if i != -1:
            t = t[:i]
    t = re.sub(r"^\s*（[\d,]+\s*字）\s*", "", t.strip())
    return t.strip()

def _render_summary_block(summary, tr_chars=0):
    """把 summary dict 渲染成「## 摘要/要点/章节」区块（与 build_markdown 同格式）。"""
    lines = ["## 摘要", "", summary.get("摘要") or "（无）"]
    if summary.get("关键结论"):
        lines += ["", f"> **关键结论：** {summary['关键结论']}"]
    pts = summary.get("要点") or []
    if pts:
        lines += ["", "## 要点", ""] + [f"- {p}" for p in pts]
    ch = summary.get("章节") or []
    if ch:
        lines += ["", "## 章节", ""]
        for c in ch:
            if isinstance(c, dict) and c.get("要点"):
                lines.append(f"### {c.get('时间', '')} {c.get('主题', '')}".rstrip())
                lines.append("")
                for j, p in enumerate(c["要点"][:4], 1):
                    lines.append(f"{j}. {p}")
                lines.append("")
            else:
                t = c.get("时间", "") if isinstance(c, dict) else ""
                s = c.get("主题", "") if isinstance(c, dict) else str(c)
                lines.append(f"- **{t}** {s}")
    tr_info = f"（全文 {tr_chars:,} 字）" if tr_chars else ""
    if (summary.get("_distill_chunks") or 1) > 1:
        lines += ["", f"> 🧠 解析升级：分段蒸馏 {summary['_distill_chunks']} 段合并{tr_info}（要点已覆盖全片）"]
    else:
        lines += ["", f"> 🧠 解析升级：已按新流水线重蒸{tr_info}（全文较短未分段）"]
    return "\n".join(lines)

def _replace_summary_region(md, block):
    """把「## 摘要」起、到下一个保留章节（转写全文/关键帧/双语/AI解析）前的区域
    整体替换为新蒸馏区块；标题头部与后续章节原样保留。"""
    idx = md.find("## 摘要")
    if idx == -1:
        return md
    nxt, end = len(md), len(md)
    for head in ("\n## 语音转写全文", "\n## 关键帧", "\n## 双语字幕", "\n## 🤖"):
        i = md.find(head, idx)
        if i != -1 and i < end:
            nxt = end = i
    return md[:idx] + block + "\n" + md[end:]

# ---------- 📖 送 DeepRead 精读（工具箱功能卡⑤：初步整理材料 → DeepRead 深加工） ----------
# 链路：记录中心勾选 → 本机 DeepRead(8790) 跑深读管线 → DeepRead 报告区/历史卡片查看。
# 本地笔记只送「原文正文」：摘要/要点等整理段是初步加工品，混进去会被二次蒸馏污染。
DEEPREAD_URL = os.environ.get("DEEPREAD_URL", "http://127.0.0.1:8790")
_DR_MIN_CHARS = 50          # 与 DeepRead /api/read 的下限一致
_DR_MAX_CHARS = 600000      # 超长保护（DeepRead book 模式实测可处理 50 万字级）


def _dr_opener():
    """直连 opener：Windows 注册表死代理会劫持 urllib，127.0.0.1 必须 ProxyHandler({})。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _deepread_health():
    """探测 DeepRead 服务，在线返回 {ok, modes,...}，离线返回 None。"""
    try:
        with _dr_opener().open(DEEPREAD_URL + "/api/health", timeout=4) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


_DR_STRIP_HEADS = ("## 📌 要点解析", "## 摘要", "## 要点", "## 章节",
                   "## 关键帧", "## 双语字幕", "## 🤖")


def _dr_extract_body(md, rtype):
    """vault 笔记 → 送精读的纯正文。

    视频/音乐：优先抠「## 语音转写全文」（章节标题是定位锚，语义不变红线）；
    文章/图文：剥 frontmatter、整理段（摘要/要点/章节/要点解析等）、图片行、
    原文链接行——只留原文正文。"""
    md = md or ""
    if "## 语音转写全文" in md:
        return _extract_transcript(md)
    s = re.sub(r"\A---\n.*?\n---\n", "", md, flags=re.S)      # frontmatter
    out, skip = [], False
    for ln in s.splitlines():
        if any(ln.startswith(h) for h in _DR_STRIP_HEADS):
            skip = True
            continue
        if skip and (ln.strip() == "---"
                     or (ln.startswith("#") and not any(
                         ln.startswith(h) for h in _DR_STRIP_HEADS))):
            skip = False
        if not skip:
            out.append(ln)
    s = "\n".join(out)
    s = re.sub(r"^!\[.*$", "", s, flags=re.M)                 # 图片行
    s = re.sub(r"^> ?(原文|原文链接|来源链接)[:：].*$", "", s, flags=re.M)
    s = re.sub(r"\[([^\]]{1,60}?)\]\(https?://[^)]+\)", r"\1", s)  # 链接压文本
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _dr_send_one(rtype, rid, mode):
    """单条记录送 DeepRead。返回结果 dict（不抛异常，失败记 reason）。"""
    table = {"video": "videos", "voa": "videos", "article": "articles",
             "dymusic": "articles"}.get(rtype)
    if not table:
        return {"id": rid, "type": rtype, "ok": False, "reason": "不支持的记录类型"}
    try:
        with db() as c:
            row = c.execute(f"SELECT title, vault_path FROM {table} WHERE id=?",
                            (rid,)).fetchone()
        if not row:
            return {"id": rid, "type": rtype, "ok": False, "reason": "记录不存在"}
        title, vpath = row[0] or "", row[1] or ""
        if not vpath or not os.path.isfile(vpath):
            # 兜底：采集侧落地文件 CRAWLS_DIR/article_<id>.md
            alt = os.path.join(CRAWLS_DIR, f"article_{rid}.md")
            if os.path.isfile(alt):
                vpath = alt
            else:
                return {"id": rid, "type": rtype, "title": title,
                        "ok": False, "reason": "vault 文件不存在"}
        with io.open(vpath, "r", encoding="utf-8") as f:
            body = _dr_extract_body(f.read(), rtype)
        if len(body) < _DR_MIN_CHARS:
            return {"id": rid, "type": rtype, "title": title,
                    "ok": False, "reason": f"正文过短（{len(body)} 字 < {_DR_MIN_CHARS}）"}
        body = body[:_DR_MAX_CHARS]
        data = json.dumps({"mode": mode, "title": title, "text": body,
                           "critique": False, "story": True}).encode("utf-8")
        req = urllib.request.Request(
            DEEPREAD_URL + "/api/read", data=data,
            headers={"Content-Type": "application/json"})
        with _dr_opener().open(req, timeout=30) as r:
            resp = json.loads(r.read().decode("utf-8"))
        if resp.get("error"):
            return {"id": rid, "type": rtype, "title": title,
                    "ok": False, "reason": resp["error"][:120]}
        return {"id": rid, "type": rtype, "title": title, "ok": True,
                "job": resp.get("id"), "chars": len(body), "mode": mode}
    except Exception as e:
        return {"id": rid, "type": rtype,
                "ok": False, "reason": f"{type(e).__name__}: {e}"[:120]}


def _upgrade_candidates():
    """扫描 videos 表：已入库、有 vault 文件，且至少缺「蒸馏升级」或「抖音AI解析」之一。"""
    out = []
    with db() as c:
        rows = c.execute(
            "SELECT id, title, source, created_at, source_url, vault_path FROM videos "
            "WHERE status='done' AND vault_path!='' ORDER BY created_at DESC").fetchall()
    for rid, title, source, created_at, url, vp_ in rows:
        if not vp_ or not os.path.isfile(vp_):
            continue
        try:
            with io.open(vp_, "r", encoding="utf-8") as f:
                md = f.read()
        except Exception:
            continue
        tr = _extract_transcript(md)
        # 「🧠 解析升级」=升级工具写过；「🧠 分段蒸馏」=新流水线入库自带（>1段）——两者都算已升级
        need_d = (bool(tr) and len(tr) >= _UPGRADE_MIN_CHARS
                  and "🧠 解析升级" not in md and "🧠 分段蒸馏" not in md)
        need_a = ("douyin.com/video" in (url or "")) and ("抖音AI解析" not in md)
        if not (need_d or need_a):
            continue
        out.append({"id": rid, "title": (title or "")[:90], "source": source or "",
                    "created_at": created_at or "",
                    "need_distill": need_d, "need_ai": need_a,
                    "chars": len(tr)})
    return out

def _upgrade_worker(jobs):
    """后台串行升级：每条独立容错（与要点解析回填同策略）。
    jobs: [{"id": 记录id, "distill": bool, "ai": bool}]"""
    try:
        for job in jobs:
            rid = job["id"]
            _upg_state["current"] = rid
            item = {"id": rid, "title": rid}
            try:
                with db() as c:
                    row = c.execute("SELECT title, vault_path, source_url FROM videos WHERE id=?",
                                    (rid,)).fetchone()
                if not row or not row[1] or not os.path.isfile(row[1]):
                    item.update(ok=False, error="记录不存在或缺 vault 文件")
                    _upg_state["results"].append(item)
                    _upg_state["done"] += 1
                    continue
                title, vp_, url = row
                item["title"] = (title or "")[:90]
                with io.open(vp_, "r", encoding="utf-8") as f:
                    vault_md = f.read()
                rec_md_path = os.path.join(CRAWLS_DIR, "video_" + rid + ".md")
                rec_md = ""
                if os.path.isfile(rec_md_path):
                    try:
                        with io.open(rec_md_path, "r", encoding="utf-8") as f:
                            rec_md = f.read()
                    except Exception:
                        rec_md = ""
                notes = []
                # ---- 蒸馏升级 ----
                if job.get("distill"):
                    tr = _extract_transcript(vault_md)
                    if len(tr) < _UPGRADE_MIN_CHARS:
                        notes.append("蒸馏跳过：转写过短")
                    elif "🧠 解析升级" in vault_md or "🧠 分段蒸馏" in vault_md:
                        notes.append("蒸馏跳过：已是新流水线解析")
                    else:
                        _upg_state["current"] = f"{rid}（蒸馏中）"
                        # 升级场景分块取 1200 字（新流水线默认 11000 是为短视频设计，
                        # 存量长文几乎都低于它，会退化成单段直蒸；1200 保证章节粒度足够细）
                        summary = vp.summarize(vp.correct_transcript(tr), [],
                                               {"title": title}, chunk_chars=1200)
                        if not (summary.get("要点") or (summary.get("摘要") or "").strip()):
                            notes.append("蒸馏跳过：模型输出为空")
                        else:
                            block = _render_summary_block(summary, len(tr))
                            # 老笔记转写标题补字数标注（新记录 build_markdown 已自带）
                            vault_md = re.sub(r"## 语音转写全文\n",
                                              f"## 语音转写全文（{len(tr):,} 字）\n",
                                              vault_md, count=1)
                            if rec_md:
                                rec_md = re.sub(r"## 语音转写全文\n",
                                                f"## 语音转写全文（{len(tr):,} 字）\n",
                                                rec_md, count=1)
                            vault_md = _replace_summary_region(vault_md, block)
                            if rec_md:
                                rec_md = _replace_summary_region(rec_md, block)
                            notes.append(f"蒸馏✅ {len(summary.get('要点') or [])}要点/"
                                         f"{len(summary.get('章节') or [])}章节"
                                         f"（分{summary.get('_distill_chunks', 1)}段）")
                # ---- 抖音AI解析回填 ----
                if job.get("ai") and "douyin.com/video" in (url or ""):
                    if "抖音AI解析" in vault_md:
                        notes.append("AI跳过：已有抖音AI解析")
                    else:
                        _upg_state["current"] = f"{rid}（抓AI解析）"
                        rec = _append_douyin_ai_section(
                            {"markdown": vault_md, "vault_path": vp_}, url)
                        vault_md = rec.get("markdown") or vault_md
                        if rec.get("ai_section_error"):
                            notes.append(f"AI❌ {rec['ai_section_error'][:60]}")
                        elif "抖音AI解析" in vault_md:
                            # 同步追加到记录中心 md（vault 由 _append 内部已写）
                            suffix = vault_md[len(vault_md.rstrip().rsplit("\n\n---\n\n", 1)[0]):] \
                                if "\n\n---\n\n" in vault_md else ""
                            if rec_md and "抖音AI解析" not in rec_md:
                                rec_md = rec_md.rstrip() + suffix
                            notes.append("AI✅ 抖音官方章节要点已追加")
                        else:
                            notes.append("AI跳过：该视频无AI解析卡")
                # ---- 写回 ----
                with io.open(vp_, "w", encoding="utf-8") as f:
                    f.write(vault_md)
                if rec_md:
                    with io.open(rec_md_path, "w", encoding="utf-8") as f:
                        f.write(rec_md)
                with db() as c:
                    c.execute("UPDATE videos SET md_len=? WHERE id=?",
                              (len(rec_md or vault_md), rid))
                item.update(ok=True, detail="；".join(notes) or "无操作")
            except Exception as e:
                item.update(ok=False, error=f"{type(e).__name__}: {e}")
            _upg_state["results"].append(item)
            _upg_state["done"] += 1
    finally:
        _upg_state["running"] = False
        _upg_state["current"] = ""

# ---------- 🗑 原件清理（工具箱功能卡③：videos_inbox 已入库原件选择性清理） ----------
# 原则：抖音音乐/VOA 的媒体本体在 Obsidian 库内（在线播放用），不在此列；
# 视频流水线（抖音/YouTube/B站/Twitter）成功入库后原始 mp4 留在 videos_inbox
# 不进库，这里提供「进回收站」式清理——可恢复，不硬删。
def _inbox_file_id(fn: str) -> str:
    """从 inbox 文件名提取平台视频 id（新老命名兼容）。
    新：dy_<id>.mp4 / yt_<id>.mp4 / bili_<id> / tw_<id>
    老：<douyin_id>_标题.mp4（本地下载器早期命名）"""
    m = re.match(r"(?:dy_|tw_)(\d{10,25})", fn)
    if m:
        return m.group(1)
    m = re.match(r"yt_([A-Za-z0-9_\-]{5,20})[.\-_ ]", fn)
    if m:
        return m.group(1)
    m = re.match(r"bili_([A-Za-z0-9]{6,20})", fn)
    if m:
        return m.group(1)
    m = re.match(r"(\d{15,25})[_\-]", fn)
    if m:
        return m.group(1)
    return ""

def _inbox_rows():
    """扫描 videos_inbox：文件大小/时间 + 是否已成功入库（status=done）。"""
    out = []
    with db() as c:
        for fn in sorted(os.listdir(vp.INBOX)):
            fp = os.path.join(vp.INBOX, fn)
            if not os.path.isfile(fp):
                continue
            vid = _inbox_file_id(fn)
            rec = None
            if vid:
                row = c.execute(
                    "SELECT id, title FROM videos WHERE source_url LIKE ? "
                    "AND status='done' ORDER BY created_at DESC LIMIT 1",
                    (f"%{vid}%",)).fetchone()
                if row:
                    rec = {"id": row[0], "title": (row[1] or "")[:70]}
            st = os.stat(fp)
            out.append({"file": fn, "size": st.st_size,
                        "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                        "vid": vid, "done": bool(rec), "rec": rec})
    out.sort(key=lambda x: (0 if x["done"] else 1, -x["size"]))
    return out

# ---------- DB ----------
_lock = threading.Lock()

# ---------- 抖音图文（文章/图片帖） ----------
try:
    import douyin_imgtext as dit
except Exception as _e:
    dit = None
    print(f"[warn] douyin_imgtext 加载失败: {_e}", flush=True)


def _ingest_douyin_article(url, write_vault=True, analyze=True):
    """抖音纯文本长文（/article/<id>）：CDP 渲染提取 → 原文入库 + 要点解析。"""
    vp.set_progress("抓取中", "抖音文章 CDP 渲染提取正文…", url)
    art = dit.fetch_article(url)
    text = (art.get("text") or "").strip()
    if len(text) < 100:
        raise RuntimeError(f"文章正文提取过短（{len(text)} 字），页面结构可能变化")
    title = art.get("title") or dit._sanitize(text.splitlines()[0])
    date = art.get("date") or ""
    md = f"# {title}\n\n> 来源：[抖音文章]({url}) · {date}\n\n---\n\n{text}\n"
    ares = None
    if analyze:
        vp.set_progress("要点解析中", "qwen3:14b 摘要+要点+标签（约 20~60s）", url)
        try:
            dec = ca.analyze_and_decorate(md)
            if isinstance(dec, dict) and dec.get("md"):
                md, ares = dec["md"], dec
        except Exception as e:
            ares = {"error": str(e)[:200]}
    vpath = ""
    if write_vault:
        os.makedirs(ART_VAULT, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        vpath = os.path.join(ART_VAULT, f"{ts}-{dit._sanitize(title)}.md")
        base, ext = os.path.splitext(vpath)
        n = 1
        while os.path.exists(vpath):
            vpath = f"{base}-{n}{ext}"
            n += 1
        with io.open(vpath, "w", encoding="utf-8") as f:
            f.write(md)
    aid, _ = save_article(url, "douyin_article", title, md, vault_path=vpath,
                          source="抖音视频/图文")
    vp.set_progress("", "")
    return {"id": aid, "ok": True, "platform": "douyin_article",
            "title": title, "md": md, "vault_path": vpath, "analyze": ares}


def _ingest_douyin_images(url, write_vault=True, analyze=True, verbose=True):
    """抖音纯图片图文帖：下载原图 + qwen3-vl 逐图解析 + 要点解析 + 入库。"""
    vp.set_progress("详情拦截", "抖音图文 aweme_detail…", url)
    detail = dit.fetch_image_detail(url, verbose=verbose)
    if not detail:
        # 未拦截到 detail：可能是限流，也可能该 modal_id 实为视频 → 交由上层回退视频流水线
        raise dit.NotImgtextError("未拦截到图文 detail（可能限流，或该链接实为视频）")
    imgs = detail.get("images") or []
    if not imgs:
        raise dit.NotImgtextError("该作品无 images 字段，实为视频")
    aweme_id = detail.get("aweme_id") or ""
    img_dir = os.path.join(ART_VAULT, "images", "douyin")
    vp.set_progress("图片下载", f"共 {len(imgs)} 张原图…", url)
    paths = dit.download_images(detail, img_dir, verbose=verbose)
    if not paths:
        raise RuntimeError("所有图片下载失败（douyinpic CDN 不可达或防盗链变化）")
    img_dir_rel = f"images/douyin"
    analyses = []
    for i, p in enumerate(paths, 1):
        vp.set_progress("图片解析", f"qwen3-vl 转录+解释 第 {i}/{len(paths)} 张…", url)
        analyses.append(dit.analyze_image(p))
    md = dit.build_image_md(detail, paths, analyses, url, img_dir_rel)
    title = dit._sanitize((detail.get("desc") or "").strip()) or f"抖音图文_{aweme_id}"
    ares = None
    if analyze:
        vp.set_progress("要点解析中", "qwen3:14b 摘要+要点+标签（约 20~60s）", url)
        try:
            dec = ca.analyze_and_decorate(md)
            if isinstance(dec, dict) and dec.get("md"):
                md, ares = dec["md"], dec
        except Exception as e:
            ares = {"error": str(e)[:200]}
    vpath = ""
    if write_vault:
        os.makedirs(ART_VAULT, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        vpath = os.path.join(ART_VAULT, f"{ts}-{aweme_id}-{title}.md")
        base, ext = os.path.splitext(vpath)
        n = 1
        while os.path.exists(vpath):
            vpath = f"{base}-{n}{ext}"
            n += 1
        with io.open(vpath, "w", encoding="utf-8") as f:
            f.write(md)
    aid, _ = save_article(url, "douyin_imgtext", title, md, vault_path=vpath,
                          source="抖音视频/图文")
    vp.set_progress("", "")
    return {"id": aid, "ok": True, "platform": "douyin_imgtext",
            "title": title, "md": md, "vault_path": vpath, "analyze": ares,
            "images": len(paths)}
_video_lock = threading.Lock()   # 视频流水线全局互斥：多请求串行，防 Ollama/CPU 争抢


def init_db():
    with sqlite3.connect(DB) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS crawls (
            id TEXT PRIMARY KEY,
            url TEXT,
            title TEXT,
            created_at TEXT,
            md_len INTEGER,
            fit_len INTEGER,
            use_llm INTEGER,
            status TEXT,
            error TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS videos (
            id TEXT PRIMARY KEY,
            source_url TEXT,
            title TEXT,
            created_at TEXT,
            status TEXT,
            md_len INTEGER,
            vault_path TEXT,
            error TEXT
        )""")
        # 迁移：videos 增加 category 列（记录分类管理，''=未分类）
        try:
            c.execute("ALTER TABLE videos ADD COLUMN category TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # 迁移：videos 增加 source 列（来源分类：抖音视频/YouTube视频，''=未标来源）
        try:
            c.execute("ALTER TABLE videos ADD COLUMN source TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # 迁移：videos 增加 author 列（作者维度，''=无作者）
        try:
            c.execute("ALTER TABLE videos ADD COLUMN author TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # 迁移：videos 增加 series 列（作品系列，''=无系列；值形如 "作者::系列名"）
        try:
            c.execute("ALTER TABLE videos ADD COLUMN series TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # 维度池：预先建好的分类/来源/作者名（0 条记录也保留，供管理弹窗直接添加）
        c.execute("""CREATE TABLE IF NOT EXISTS dim_pool (
            dim TEXT NOT NULL,
            name TEXT NOT NULL,
            UNIQUE(dim, name)
        )""")
        # 文章/笔记采集（公众号 / 小红书）
        c.execute("""CREATE TABLE IF NOT EXISTS articles (
            id TEXT PRIMARY KEY,
            url TEXT,
            platform TEXT,
            title TEXT,
            created_at TEXT,
            status TEXT,
            md_len INTEGER,
            vault_path TEXT,
            error TEXT
        )""")
        # 迁移：articles 增加 category/source/author 列（与 videos 同一套分类/来源/作者池，''=未分类/未标来源/无作者）
        for _col in ("category", "source", "author", "series"):
            try:
                c.execute(f"ALTER TABLE articles ADD COLUMN {_col} TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass  # 列已存在
        # 存量文章按平台一次性回填来源（只填空值，幂等）
        for _p, _s in (("twitter", "Twitter"), ("wechat", "公众号"), ("xhs", "小红书")):
            c.execute("UPDATE articles SET source=? WHERE source='' AND platform=?",
                      (_s, _p))
        # TTS 配音记录（VoiceStudio 本地合成）
        c.execute("""CREATE TABLE IF NOT EXISTS tts (
            id TEXT PRIMARY KEY,
            created_at TEXT,
            text TEXT,
            voice TEXT,
            fmt TEXT,
            chars INTEGER,
            chunks INTEGER,
            seconds REAL,
            file TEXT,
            error TEXT
        )""")
        c.commit()


def db():
    return sqlite3.connect(DB)


def short_id(url: str) -> str:
    t = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    h = abs(hash(url)) % 100000
    return f"{t}-{h:05d}"


def save_crawl(rec: dict, markdown: str, fit: str, extracted):
    with _lock:
        path = os.path.join(CRAWLS_DIR, rec["id"] + ".md")
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(markdown or "")
        if fit:
            with io.open(os.path.join(CRAWLS_DIR, rec["id"] + ".fit.md"), "w", encoding="utf-8") as f:
                f.write(fit)
        if extracted:
            with io.open(os.path.join(CRAWLS_DIR, rec["id"] + ".json"), "w", encoding="utf-8") as f:
                json.dump(extracted, f, ensure_ascii=False, indent=2)
        with db() as c:
            c.execute(
                "INSERT OR REPLACE INTO crawls (id,url,title,created_at,md_len,fit_len,use_llm,status,error) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (rec["id"], rec["url"], rec["title"], rec["created_at"],
                 rec["md_len"], rec["fit_len"], rec["use_llm"], rec["status"], rec["error"]),
            )
            c.commit()


# ---------- crawl ----------
def do_crawl(url: str, use_llm: bool, proxy: str = ""):
    from crawl4ai import (AsyncWebCrawler, BrowserConfig, CrawlerRunConfig,
                          CacheMode, LLMConfig)
    from crawl4ai.extraction_strategy import LLMExtractionStrategy

    browser_conf = BrowserConfig(
        browser_type="chromium",
        headless=True,
        extra_args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-gpu",
                    "--disable-dev-shm-usage"]
                    + (["--no-proxy-server"] if not proxy else ["--proxy-server=" + proxy]),
    )
    run_conf = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        page_timeout=120000,
        # 等 fetch/XHR 全部静默再取 HTML（SPA/动态加载站点必须：
        # 否则 DOM 一好就收工，异步加载的正文拿不到，只剩页面壳）
        wait_until="networkidle",
        delay_before_return_html=2.0,
    )
    extracted = None
    if use_llm:
        try:
            llm = LLMConfig(provider="ollama/qwen3:14b", api_token="sk-noauth")
            run_conf.extraction_strategy = LLMExtractionStrategy(
                llm_config=llm,
                instruction=("从网页抽取关键事实，输出 JSON 数组，每条含字段："
                             "name(主体名), business(业务), products(产品/服务), "
                             "region(地区), summary(一句话摘要)。只输出 JSON。"),
            )
        except Exception as e:
            print("[warn] llm setup skipped:", e, file=sys.stderr)

    async def _run():
        async with AsyncWebCrawler(config=browser_conf) as crawler:
            return await crawler.arun(url=url, config=run_conf)

    result = asyncio.run(_run())
    # crawl4ai 0.9.3: result.markdown 是 str 兼容对象本身即是 Markdown 文本
    raw = str(result.markdown) if result.markdown else ""
    fit = getattr(result, "fit_markdown", "") or ""
    if use_llm and getattr(result, "extracted_content", None):
        try:
            extracted = json.loads(result.extracted_content)
        except Exception:
            extracted = result.extracted_content
    return raw or "", fit or "", extracted


# ---------- 视频整理（视频号/抖音） ----------
def detect_source_name(url):
    """按 URL 推断来源名称（写入 videos.source 列）；推断不出返回 ''。"""
    try:
        s = vdl.detect_source(url)
    except Exception:
        s = ""
    if s == "youtube":
        return "YouTube视频"
    if s == "douyin":
        return "抖音视频/图文"
    if s == "bilibili":
        return "B站视频"
    if s == "channels":
        return "微信视频号"
    return ""


def do_video_pipeline(source_url, video_path, write_vault, bilingual=False, first_frame_only=False,
                      source="", skill_distill=False, caption_segments=None):
    """处理单个已下载/已上传的视频：软字幕/转写->总结->Markdown->落库。"""
    rec = {"source_url": source_url, "video_path": video_path, "source": source or ""}
    # 软字幕优先（用户拍板 2026-11-15）：链接抓取与本地上传统一在入口判断，
    # 有则直接取用、跳过 whisper；无 / 探测受限 / 任何异常都回落原转写路径。
    # 探测不阻断入库；抖音限流时模块内部熔断冷却，不逐条重试。
    if caption_segments:
        cap_segs, cap_note = caption_segments, f"✅ 外部字幕 {len(caption_segments)} 句"
    else:
        import caption_probe as cp
        cap_segs, cap_note = cp.probe(source_url, video_path)
    rec["caption_note"] = cap_note
    try:
        r = vp.process_video(video_path, url=source_url,
                             source=source or "视频号/抖音",
                             write_vault=write_vault,
                             bilingual=bilingual, first_frame_only=first_frame_only,
                                             skill_distill=skill_distill,
                                             caption_segments=cap_segs)
        rec.update({
            "ok": r.get("ok", False),
            "title": r.get("title", os.path.basename(video_path)),
            "markdown": r.get("markdown", ""),
            "vault_path": r.get("vault_path", ""),
            "transcript_len": r.get("transcript_len", 0),
            "caption_source": r.get("caption_source", ""),
            "frames": r.get("frames", 0),
            "tags": r.get("tags", []),
            "lang": r.get("lang", ""),
            "bilingual": r.get("bilingual", False),
            "skillpack": r.get("skillpack", None),
            "error": r.get("vault_error") or r.get("transcript_error") or "",
        })
    except Exception as e:
        rec["ok"] = False
        rec["error"] = f"{type(e).__name__}: {e}"
        rec["markdown"] = ""
    return rec


def _parse_count_spec(spec, default=50):
    """账号采集数量语法解析 -> (抓取上限 max_count, 跳过条数 offset)。

    支持：'50'（前 50 条）/ '0'（全部）/ '1-20'（第 1~20 条）/
          '20-70'（第 20~70 条）/ '70-'（第 70 条到末尾）。均为 1-based 闭区间。
    返回 max_count=0 表示不限量（抓到接口自然结束）。
    """
    s = str(spec if spec is not None else "").strip()
    if not s:
        return default, 0
    m = re.match(r"^(\d+)\s*-\s*(\d*)$", s)
    if m:
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else 0
        if start < 1:
            raise ValueError("范围起点从 1 开始（如 1-20 / 20-70 / 70-）")
        if end and end < start:
            raise ValueError(f"范围终点({end})不能小于起点({start})")
        return (end or 0), (start - 1)
    try:
        return max(0, int(s)), 0
    except ValueError:
        raise ValueError(f"数量格式不识别：{s}（支持 50 / 0 / 1-20 / 20-70 / 70-）")


class _DownloadHeartbeat:
    """下载期间每 10s 刷新「下载中」进度（监视 inbox 内 .part 增长）。

    防止长视频下载几十分钟无更新，被前端 60s stale 判定清空阶段显示。
    """
    def __init__(self, url):
        self._url = url
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        t0 = time.time()
        while not self._stop.wait(10):
            try:
                parts = [f for f in os.listdir(vp.INBOX)
                         if f.endswith((".part", ".ytdl", ".tmp"))]
                sz = sum(os.path.getsize(os.path.join(vp.INBOX, f)) for f in parts)
                if sz:
                    vp.set_progress("下载中", f"已下载 {sz/1e6:.0f} MB…", self._url)
                else:
                    vp.set_progress("下载中", f"下载进行中 {int(time.time()-t0)} 秒…", self._url)
            except Exception:
                pass

    def stop(self):
        self._stop.set()


def _append_douyin_ai_section(rec, url):
    """抖音视频补充维度：抓官方 AI 解析（「章节要点」卡，页面标「内容由AI生成」），
    追加到笔记与记录 markdown。任何失败只降级跳过，不影响主记录；
    无 AI 解析（多数短视频没有该卡片）也静默跳过。"""
    try:
        vp.set_progress("AI解析补充", "抓取抖音AI章节要点…", url)
        import douyin_auto as da
        import time as _t
        sec = ""
        last_err = None
        for i in range(2):
            try:
                # 字幕探测可能已取到同一份 detail，复用它避免二次页面请求
                detail = None
                try:
                    import caption_probe as cp
                    detail = cp.take_detail(cp._extract_vid(url))
                except Exception:
                    pass
                if not detail:
                    detail = da.fetch_direct_url(url, verbose=True,
                                                 return_full=True, wait_secs=30)
                sec = da.format_ai_section(da.extract_ai_chapters(detail))
                last_err = None
                break
            except Exception as e:
                last_err = e
                if i == 0:
                    _t.sleep(35)
        if last_err:
            rec["ai_section_error"] = str(last_err)[:150]
            rec["ai_note"] = "🤖AI解析⚠ 失败已降级（" + str(last_err)[:60] + "）"
        if not sec:
            if not last_err:
                rec["ai_note"] = "🤖AI解析— 该视频无AI卡，跳过"
            return rec
        if "抖音AI解析" not in (rec.get("markdown") or ""):
            rec["markdown"] = (rec.get("markdown") or "").rstrip() + \
                "\n\n---\n\n" + sec
            vpath = rec.get("vault_path")
            if vpath and os.path.isfile(vpath):
                with io.open(vpath, "a", encoding="utf-8") as f:
                    f.write("\n---\n\n" + sec)
            rec["ai_note"] = "🤖AI解析✅ 官方章节要点已追加"
    except Exception as e:
        rec["ai_section_error"] = str(e)[:150]
    return rec


def do_video_batch(urls, write_vault, bilingual=False, first_frame_only=False, source_hint="",
                   skill_distill=False, ai_grab=False, article_analyze=False):
    """链接清单批量：**逐条**「下载 -> 整理 -> 立即入库」。

    设计要点（防止一条卡死拖垮整批）：
    - 每条处理完立即 save_video 写 DB，后面哪怕卡住，已完成的记录也都在；
    - 单条异常被捕获转为 error 记录，不会中断循环；
    - 全程持 _video_lock 串行执行，避免多个并发请求同时压本机 Ollama/CPU。
    """
    results = []
    with _video_lock:
        for raw in urls:
            url = (raw or "").strip()
            if not url or url.startswith("#"):
                continue
            # --- 抖音纯文本长文分支：/article/<id> → 文章管线（要点解析按勾选），
            #     避免被下方视频下载管线误处理 ---
            if dit and dit.is_article_url(url) and ai:
                try:
                    ares = _ingest_douyin_article(url, write_vault=write_vault,
                                                  analyze=article_analyze)
                    rec = {"source_url": url, "ok": True, "id": ares.get("id"),
                           "title": ares.get("title", ""),
                           "markdown": ares.get("md", ""),
                           "vault_path": ares.get("vault_path", ""),
                           "source": "抖音视频/图文", "_icon": "📄"}
                    an = ares.get("analyze")
                    if article_analyze and isinstance(an, dict):
                        rec["analyze"] = an
                    results.append(rec)
                except Exception as e:
                    results.append({"source_url": url, "ok": False,
                                    "error": f"{type(e).__name__}: {e}",
                                    "markdown": "", "source": "抖音视频/图文",
                                    "_icon": "📄"})
                continue
            # --- 抖音图文帖分支：modal_id/note/slides → 先按图文试；
            #     detail 判实为视频（无 images）则回退下方视频流水线 ---
            if dit and dit.looks_like_imgtext_url(url):
                rec = None
                try:
                    rec = _ingest_douyin_images(url, write_vault=write_vault)
                    rec["source_url"] = url
                    rec["source"] = "抖音视频/图文"
                    rec["_icon"] = "🖼"
                except dit.NotImgtextError:
                    rec = None    # modal_id 实为视频 → 继续走视频路径
                except Exception as e:
                    rec = {"source_url": url, "ok": False,
                           "error": f"{type(e).__name__}: {e}", "markdown": ""}
                    rec["source"] = "抖音视频/图文"
                    rec["_icon"] = "🖼"
                if rec is not None:
                    results.append(rec)
                    continue
            try:
                vp.set_progress("下载中", "拉取视频直链/页面拦截…", url)
                hb = _DownloadHeartbeat(url)
                try:
                    path, err = vdl.download_one(url, vp.INBOX)
                finally:
                    hb.stop()
                # 来源：URL 可推断优先，否则用发起页提示（直链/短链场景）
                rec_src = detect_source_name(url) or source_hint
                if not path:
                    rec = {"source_url": url, "ok": False,
                           "error": err or "下载失败", "markdown": ""}
                else:
                    # 软字幕探测已下沉到 do_video_pipeline 入口，链接/本地上传都覆盖
                    vp.set_progress("准备转写", f"文件 {os.path.basename(path)}", url)
                    rec = do_video_pipeline(url, path, write_vault,
                                            bilingual=bilingual,
                                            first_frame_only=first_frame_only,
                                            source=rec_src,
                                            skill_distill=skill_distill)
                    rec["source_url"] = url
                    # 抖音官方 AI 解析（章节要点）作为另一维度补充进记录；
                    # **仅勾选「🤖 AI解析抓取」才执行**（默认关：抓 AI 卡需额外 detail
                    # 请求，批量勾选易触发抖音风控）；失败/无该卡片均静默跳过
                    if ai_grab and rec.get("ok") and "douyin.com" in url:
                        rec = _append_douyin_ai_section(rec, url)
            except Exception as e:
                rec = {"source_url": url, "ok": False,
                       "error": f"{type(e).__name__}: {e}", "markdown": ""}
                rec_src = detect_source_name(url) or source_hint
            rec["source"] = rec_src
            try:
                vid, _ = save_video(rec)
                rec["id"] = vid
            except Exception as se:
                rec["save_error"] = str(se)[:200]
            results.append(rec)
    # 批次结束：清空进度状态，避免进度栏永远挂着最后一个阶段
    vp.set_progress("", "")
    return results


def parse_multipart(body, boundary):
    """极简 multipart 解析，返回 [(filename, bytes), ...]（仅取文件部分）。"""
    parts = []
    delim = ("--" + boundary).encode()
    for seg in body.split(delim):
        if seg in (b"--\r\n", b"--", b"", b"\r\n"):
            continue
        head_end = seg.find(b"\r\n\r\n")
        if head_end == -1:
            continue
        head = seg[:head_end].decode("utf-8", "ignore")
        m = re.search(r'filename="([^"]+)"', head)
        if not m:
            continue
        data = seg[head_end + 4:]
        if data.endswith(b"\r\n"):
            data = data[:-2]
        parts.append((m.group(1), data))
    return parts


def save_video(rec):
    with _lock:
        src = rec.get("source_url", "")
        vid = ""
        prev_cat = ""
        prev_source = ""
        # 去重：同一来源链接，成功记录复用原 id 覆盖更新，失败记录复用原失败行，
        # 避免重复提交/重试在列表里堆积重复条目
        if src:
            want = "done" if rec.get("ok") else "error"
            with db() as c:
                row = c.execute("SELECT id, category, source FROM videos WHERE source_url=? AND status=?",
                                (src, want)).fetchone()
            if row:
                vid = row[0]
                prev_cat = row[1] or ""
                prev_source = row[2] or ""
        if not vid:
            vid = short_id(src or rec.get("title") or "video")
        path = os.path.join(CRAWLS_DIR, "video_" + vid + ".md")
        md = rec.get("markdown") or ""
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(md)
        with db() as c:
            c.execute(
                "INSERT OR REPLACE INTO videos "
                "(id,source_url,title,created_at,status,md_len,vault_path,error,category,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (vid, rec.get("source_url", ""), (rec.get("title", "") or "")[:120],
                 datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "done" if rec.get("ok") else "error", len(md),
                 rec.get("vault_path", ""), str(rec.get("error", ""))[:500], prev_cat,
                 (rec.get("source") or "").strip() or prev_source))
            c.commit()
    return vid, path


def save_article(url, platform, title, md, vault_path="", error="", source=""):
    """文章采集结果写 DB（同 URL 成功记录覆盖更新，失败记 error 行）。

    重复抓取保留用户已编辑的 category/source；首次入库 source 按平台自动标注。"""
    with _lock:
        aid = ""
        status = "done" if md else "error"
        prev_cat, prev_src, prev_vault, prev_created = "", "", "", ""
        if url:
            with db() as c:
                row = c.execute("SELECT id FROM articles WHERE url=? AND status=?",
                                (url, status)).fetchone()
            if row:
                aid = row[0]
        if aid:
            with db() as c:
                row = c.execute("SELECT category, source, vault_path, created_at "
                                "FROM articles WHERE id=?", (aid,)).fetchone()
                if row:
                    prev_cat, prev_src = row[0] or "", row[1] or ""
                    prev_vault, prev_created = row[2] or "", row[3] or ""
        if not aid:
            aid = short_id(url or title or "article")
        _PLAT_SRC = {"twitter": "Twitter", "wechat": "公众号", "xhs": "小红书",
                     "voa": "VOA"}
        def_src = prev_src or source or _PLAT_SRC.get((platform or "").lower(), "")
        path = os.path.join(CRAWLS_DIR, "article_" + aid + ".md")
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(md or "")
        with db() as c:
            c.execute(
                "INSERT OR REPLACE INTO articles "
                "(id,url,platform,title,created_at,status,md_len,vault_path,error,category,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (aid, url, platform, (title or "")[:120],
                 prev_created or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 status, len(md or ""), vault_path or prev_vault, str(error)[:500],
                 prev_cat, def_src))
            c.commit()
    return aid, path


def _fetch_article_body(link: str, proxy: str = "", timeout: int = 45) -> str:
    """轻量抓外链正文：urllib 拉页面 -> 剥脚本/样式 -> 提取 <p> / article-paragraph 段落。
    不走 crawl4ai/chromium（Windows 上 async 清理偶发挂起会卡死请求线程）。
    支持简单分页（?page=N，如纽约时报中文网）。"""
    import urllib.request as _ur

    def _extract(html: str) -> list:
        html = re.sub(r"<(script|style|nav|header|footer|aside|form)[^>]*>.*?</\1\s*>",
                      "", html, flags=re.S | re.I)
        m = re.search(r"<article[^>]*>(.*?)</article\s*>", html, flags=re.S | re.I)
        seg = m.group(1) if m else html
        paras = []
        for a, b in re.findall(r"<p[^>]*>(.*?)</p\s*>"
                               r"|<div[^>]*class=\"[^\"]*article-paragraph[^\"]*\"[^>]*>(.*?)</div\s*>",
                               seg, flags=re.S | re.I):
            txt = re.sub(r"<[^>]+>", "", a or b)
            txt = re.sub(r"\s+", " ", txt).strip()
            if len(txt) >= 40:
                paras.append(txt)
        return paras

    def _get(u: str) -> str:
        req = _ur.Request(u, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "identity",
        })
        op = _ur.build_opener(_ur.ProxyHandler(
            {"http": proxy, "https": proxy} if proxy else {}))
        with op.open(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "ignore")

    paras = _extract(_get(link))
    # 简单分页跟进（NYT 中文网等 ?page=N），最多 5 页
    if paras and "?" not in link.split("#")[0]:
        base = link.split("#")[0]
        for pg in range(2, 6):
            try:
                more = _extract(_get(f"{base}?page={pg}"))
            except Exception:
                break
            if not more:
                break
            paras.extend(more)
    return "\n\n".join(paras)


def _tweet_follow_link(tweet):
    """从推文正文提取第一条外部原文链接（推文常是长文的'指针'）。"""
    import re as _re
    if not tweet:
        return None
    skip = ("x.com", "twitter.com", "pbs.twimg.com", "video.twimg.com")
    best = None
    for u in _re.findall(r"https?://\S+", tweet.get("text") or ""):
        u = u.rstrip(").，。；、\\]}>\"'")
        host = u.split("/")[2].lower() if "://" in u else ""
        if any(s in host for s in skip):
            continue
        if "t.co" in host:          # Twitter 官方短链：备选（302 到真实地址）
            best = best or u
            continue
        return u                    # 明确的原文链接优先
    return best


# ---------------- 文章 md 远程图片本地化（微信防盗链：无 Referer 才放行） ----------------
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")


def _localize_md_images(md, img_dir, base_dir):
    """把 md 里的远程图片下载到 img_dir，替换为相对 base_dir 的路径；失败保留外链。

    微信 mmbiz.qpic.cn 有 Referer 防盗链（Obsidian/记录中心加载会被拒），必须本地化；
    返回 (新md, 成功本地化张数)。
    """
    if not md or not img_dir:
        return md, 0
    os.makedirs(img_dir, exist_ok=True)
    import hashlib
    import urllib.request
    n = 0

    def _dl(m):
        nonlocal n
        alt, url = m.group(1), m.group(2)
        # 仅处理公众号/微信系 CDN（其余源各自已处理或无明显防盗链）
        if "qpic.cn" not in url and "mmbiz" not in url and "wx.qlogo.cn" not in url:
            return m.group(0)
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                # 故意不带 Referer：微信 CDN 靠 Referer 防盗链
            })
            data = urllib.request.urlopen(req, timeout=30).read()
            if len(data) < 1000:      # 防盗链会返回很小的占位图
                return m.group(0)
            ext = ".png" if data[:8].startswith(b"\x89PNG") else (".gif" if data[:3] == b"GIF" else ".jpg")
            name = hashlib.md5(url.encode("utf-8")).hexdigest()[:16] + ext
            dest = os.path.join(img_dir, name)
            if not os.path.exists(dest):
                with open(dest, "wb") as f:
                    f.write(data)
            rel = os.path.relpath(dest, base_dir).replace("\\", "/")
            n += 1
            return f"![{alt}]({rel})"
        except Exception:
            return m.group(0)

    return _MD_IMG_RE.sub(_dl, md), n


def _backfill_wechat_images():
    """存量公众号记录一次性回填：vault 与 crawls 两份 md 都本地化图片（幂等）。"""
    try:
        with db() as c:
            rows = c.execute(
                "SELECT id, vault_path FROM articles "
                "WHERE platform='wechat' AND status='done'").fetchall()
    except Exception:
        return
    done = 0
    for aid, vpath in rows:
        targets = [p for p in (vpath, os.path.join(CRAWLS_DIR, f"article_{aid}.md"))
                   if p and os.path.isfile(p)]
        if not targets:
            continue
        img_dir = os.path.join(ART_VAULT, "images", "wechat")
        for p in targets:
            try:
                with io.open(p, "r", encoding="utf-8") as f:
                    md = f.read()
                new_md, n = _localize_md_images(md, img_dir, os.path.dirname(p) or ".")
                if n and new_md != md:
                    with io.open(p, "w", encoding="utf-8") as f:
                        f.write(new_md)
                    done += n
            except Exception:
                pass
    if done:
        print(f"[backfill] 公众号存量图片本地化 {done} 张")


def _plain_text_len(md: str) -> int:
    """估算 md 正文纯文字长度（去 frontmatter/图片/链接/URL/标记符），作 OCR 兜底判据。"""
    body = re.sub(r"^---\n.*?\n---\n", "", md or "", flags=re.S)
    if "\n## 图片" in body:
        body = body.split("\n## 图片")[0]
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body)
    body = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", body)
    body = re.sub(r"https?://\S+", "", body)
    body = re.sub(r"[#>*`|_-]", " ", body)
    return len(re.sub(r"\s", "", body))


def _maybe_ocr_images(md: str, vault_root: str):
    """全平台通用兜底：正文纯文字过短且 md 里有已本地化图片 → 本地 qwen3-vl OCR 补文字。
    覆盖 xhs/twitter/wechat 及未来任何走文章管线、做了图片本地化的源。
    返回 (新md, 描述)。失败不阻断。"""
    try:
        if _plain_text_len(md) >= 120:
            return md, ""
        locals_ = sorted(set(re.findall(
            r"!\[[^\]]*\]\((images/[A-Za-z0-9_\-]+/[^)]+)\)", md)))
        paths = []
        for s in locals_:
            fp = os.path.join(vault_root, s.replace("/", os.sep))
            if os.path.isfile(fp):
                paths.append(fp)
        if not paths:
            return md, ""
        import vision_ocr
        texts = vision_ocr.ocr_images(paths)
        got = [(i + 1, t) for i, t in enumerate(texts) if t.strip()]
        if not got:
            return md, ""
        seg = ["", "## 📝 图片文字识别（本地 qwen3-vl）", ""]
        seg += [f"**图 {n}**\n\n{t}\n" for n, t in got]
        ocr_md = "\n".join(seg).rstrip() + "\n"
        if "\n## 图片" in md:
            md = md.replace("\n## 图片", "\n" + ocr_md + "\n## 图片", 1)
        else:
            md = md.rstrip() + "\n\n" + ocr_md
        return md, f"正文过短，已 OCR {len(got)}/{len(paths)} 张图片补文字（本地 qwen3-vl）"
    except Exception as _e:
        return md, f"OCR 兜底失败（不阻断）：{str(_e)[:100]}"


def _backfill_vault_refs():
    """后台回填（线程，不阻塞启动）：
    ① 修存量 xhs/twitter 本地图引用前缀（旧格式缺 images/：](xhs/… → ](images/xhs/…）
    ② 图片型 xhs/twitter 旧记录（正文过短）补本地 qwen3-vl OCR 段。均幂等。"""
    import threading

    def _work():
        n_fix = n_ocr = 0
        try:
            with db() as c:
                rows = c.execute(
                    "SELECT id, vault_path FROM articles "
                    "WHERE platform IN ('xhs','twitter') AND status='done'").fetchall()
        except Exception:
            return
        for aid, vpath in rows:
            targets = [p for p in (vpath, os.path.join(CRAWLS_DIR, f"article_{aid}.md"))
                       if p and os.path.isfile(p)]
            if not targets:
                continue
            need_ocr = False
            for p in targets:
                try:
                    with io.open(p, "r", encoding="utf-8") as f:
                        md = f.read()
                    new = re.sub(r"\]\((xhs|twitter)/", r"](images/\1/", md)
                    if new != md:
                        with io.open(p, "w", encoding="utf-8") as f:
                            f.write(new)
                        n_fix += 1
                    if (p == targets[0] and "图片文字识别" not in new
                            and re.search(r"images/(xhs|twitter|wechat)/", new)):
                        need_ocr = True
                except Exception:
                    pass
            # 图片型笔记补 OCR：正文纯文字（去图片/链接/标记符）过短
            if need_ocr and vpath and os.path.isfile(vpath):
                try:
                    with io.open(vpath, "r", encoding="utf-8") as f:
                        md = f.read()
                    # 注意：正文为空的占位文案含"反爬拦截"字样，
                    # 那正是最需要 OCR 的场景，不能据此跳过
                    if _plain_text_len(md) >= 120:
                        continue
                    vault_root = os.path.dirname(vpath)
                    locals_ = re.findall(
                        r"!\[[^\]]*\]\((images/(?:xhs|twitter|wechat)/[^)]+)\)", md)
                    paths = [os.path.join(vault_root, s.replace("/", os.sep))
                             for s in locals_ if os.path.isfile(os.path.join(vault_root, s.replace("/", os.sep)))]
                    if not paths:
                        continue
                    import vision_ocr
                    texts = vision_ocr.ocr_images(paths)
                    got = [(i + 1, t) for i, t in enumerate(texts) if t.strip()]
                    if not got:
                        continue
                    seg = ["", "## 📝 图片文字识别（本地 qwen3-vl）", ""]
                    seg += [f"**图 {n}**\n\n{t}\n" for n, t in got]
                    ocr_md = "\n".join(seg).rstrip() + "\n"
                    md = md.replace("（正文为空，可能被反爬拦截，建议配置 XHS_COOKIE）",
                                    "（正文为空，文字内容见图内 OCR）")
                    if "\n## 图片" in md:
                        md = md.replace("\n## 图片", "\n" + ocr_md + "\n## 图片", 1)
                    else:
                        md = md.rstrip() + "\n\n" + ocr_md
                    with io.open(vpath, "w", encoding="utf-8") as f:
                        f.write(md)
                    # crawls 副本同步
                    cp = os.path.join(CRAWLS_DIR, f"article_{aid}.md")
                    if os.path.isfile(cp):
                        with io.open(cp, "w", encoding="utf-8") as f:
                            f.write(md)
                    n_ocr += 1
                except Exception:
                    pass
        if n_fix or n_ocr:
            print(f"[backfill] 图引用前缀修正 {n_fix} 处，图片型笔记补 OCR {n_ocr} 条")

    threading.Thread(target=_work, daemon=True).start()


def do_article_ingest(url, write_vault=True, platform="", analyze=False,
                      follow=False, meta=None):
    """公众号/小红书/Twitter 采集 -> Markdown -> 推文外链跟进(可选) -> 第三步要点解析(可选) -> 可选写 Obsidian 库。"""
    plat = (platform or "").strip() or ai.detect_platform(url) or ""
    # 抖音纯文本长文：CDP 渲染提取 → 原文入库 + 要点解析
    if dit and dit.is_article_url(url):
        return _ingest_douyin_article(url, write_vault=write_vault,
                                      analyze=bool(analyze))
    # VOA 源只做「照搬」（音频+双语字幕+播放器），不做要点解析等任何解析任务
    if plat == "voa":
        analyze = False
    # VOA 列表页链接 → 批量采集：自动排除已抓条目、顺延翻页，每次抓 BATCH_SIZE 条新内容
    if plat == "voa":
        try:
            import voa_ingest as _vi
            if _vi.is_list(url):
                have = set()
                try:
                    with db() as c:
                        for (u,) in c.execute(
                                "SELECT url FROM articles WHERE platform='voa'"):
                            m = re.search(r"[?&]id=(\d+)", u or "")
                            if m:
                                have.add(m.group(1))
                except Exception:
                    pass
                items, skipped, pages = _vi.fetch_new_items(
                    url, limit=_vi.BATCH_SIZE, have_ids=have)
                if not items:
                    return {"id": "", "ok": True, "platform": "voa",
                            "title": "VOA 批量采集：没有新内容",
                            "md": "", "vault_path": "", "analyze": None,
                            "follow": f"该栏目已抓条目全部跳过（{skipped} 条），无新增",
                            "batch": [], "ocr": ""}
                batch, first = [], None
                for it in items:
                    try:
                        sub = do_article_ingest(it["play_url"], write_vault,
                                                platform="voa", analyze=False,
                                                follow=False, meta=it)
                        batch.append({"title": sub.get("title", ""), "ok": True})
                        if not first:
                            first = sub.get("md", "")
                    except Exception as _be:
                        batch.append({"title": it.get("title", ""), "ok": False,
                                      "error": str(_be)[:120]})
                okn = sum(1 for b in batch if b["ok"])
                return {"id": "", "ok": okn > 0, "platform": "voa",
                        "title": f"VOA 批量采集 {okn}/{len(batch)} 条新内容",
                        "md": first or "", "vault_path": "", "analyze": None,
                        "follow": (f"自动排除已抓 {skipped} 条 · 顺延扫描 {pages} 页 · "
                                   f"本次新增 {okn}/{len(batch)}"),
                        "batch": batch, "ocr": ""}
        except ImportError:
            pass
    # 图片统一落在 <vault 根>/images/<platform>/，笔记内写 images/<platform>/xxx。
    # 基准必须是 vault 根（Obsidian 按它解析），不是 ART_VAULT（08-文章笔记 子目录）。
    _vault_root = (ART_VAULT if os.path.isdir(os.path.join(ART_VAULT, ".obsidian"))
                   else os.path.dirname(ART_VAULT))
    img_dir = None
    if write_vault and plat in ("xhs", "twitter", "wechat", "voa", "zhihu", "substack"):
        img_dir = os.path.join(_vault_root, "images", plat)
    vp.set_progress("抓取中", f"{plat or '网页'} 页面渲染与正文提取…", url)
    out = ai.ingest(url, img_dir=img_dir if img_dir else None, meta=meta)
    # 公众号 md 里的远程图不落地（wechat_fetch 不支持 img_dir），入库前统一本地化
    if write_vault and plat == "wechat" and out.get("md"):
        vp.set_progress("图片本地化", "公众号远程图转存知识库…", url)
        out["md"], _n_img = _localize_md_images(
            out["md"], img_dir, _vault_root)
    # 全平台 OCR 兜底：正文纯文字过短且图已本地化（如 Twitter 纯图推文、
    # 公众号纯图文章、小红书图片型笔记）→ 本地 qwen3-vl 补文字，任何源通用
    ocr_info = ""
    if write_vault and out.get("md") and img_dir:
        vp.set_progress("OCR 兜底", "检测短正文/纯图笔记，必要时 qwen3-vl 识别", url)
        out["md"], ocr_info = _maybe_ocr_images(out["md"], _vault_root)
    follow_info = ""
    if follow and out.get("platform") == "twitter":
        # article 键在长文判定里是显式 None（_norm_article 对普通推文返回 None），
        # .get("article", {}) 的默认值此时不生效，会拿 None 再 .get("blocks") 而崩。
        if ((out.get("tweet") or {}).get("article") or {}).get("blocks"):
            follow_info = "X 原生长文（Article），全文已随推文抓取"
        else:
            link = _tweet_follow_link(out.get("tweet"))
            if link:
                try:
                    proxy = ""
                    try:
                        if twi is not None:
                            proxy = next((p for p in twi._proxy_candidates() if p), "")
                    except Exception:
                        proxy = ""
                    body = _fetch_article_body(link, proxy=proxy).strip()
                    if len(body) > 300:
                        out["md"] = (out["md"].rstrip()
                                     + "\n\n## 📄 原文全文（跟进自推文链接）\n\n"
                                     + f"> 链接：{link}\n\n" + body[:30000] + "\n")
                        follow_info = f"已跟进外链并抓取全文（{min(len(body),30000)} 字）"
                    else:
                        follow_info = "外链抓取内容过短，未合并"
                except Exception as _fe:
                    follow_info = f"外链跟进失败：{str(_fe)[:120]}"
            else:
                follow_info = "推文内无外部原文链接"
    ares = None
    if analyze and out.get("md"):
        try:
            vp.set_progress("要点解析中", "qwen3:14b 摘要+要点+标签（约 20~60s）", url)
            dec = ca.analyze_and_decorate(out["md"])
            out["md"] = dec["md"]
            ares = dec["analyze"]
        except Exception as _ae:  # 第三步失败不阻断入库
            ares = {"ok": False, "error": str(_ae)[:200]}
    vpath = ""
    if write_vault and out.get("md"):
        vp.set_progress("落库中", "写 Obsidian 知识库…", url)
        os.makedirs(ART_VAULT, exist_ok=True)
        vpath = os.path.join(ART_VAULT, out["filename"])
        # 同名文件加序号，避免覆盖历史
        base, ext = os.path.splitext(vpath)
        n = 1
        while os.path.exists(vpath):
            vpath = f"{base}-{n}{ext}"
            n += 1
        with io.open(vpath, "w", encoding="utf-8") as f:
            f.write(out["md"])
    aid, _ = save_article(url, out.get("platform", ""), out.get("title", ""),
                          out.get("md", ""), vault_path=vpath,
                          source=out.get("source", ""))
    vp.set_progress("", "")  # 单条结束清空进度，避免进度栏挂着旧阶段
    return {"id": aid, "ok": True, "platform": out.get("platform", ""),
            "title": out.get("title", ""), "md": out.get("md", ""),
            "vault_path": vpath, "analyze": ares, "follow": follow_info,
            "ocr": ocr_info or out.get("ocr", "")}


# ---------- 抖音音乐（采集·播放·管理，免解析） ----------
def do_douyin_music(url, write_vault=True, with_video=True, transcribe=True):
    """单条抖音作品链接 → 下载视频+音频落地 → 极简笔记入库（platform=douyin_music）。
    已抓过的链接直接跳过（返回 skipped），与 VOA 批量「自动排除已抓」一致。"""
    import douyin_music as dm
    url = (url or "").strip()
    if not url:
        raise RuntimeError("url 不能为空")
    with db() as c:
        row = c.execute("SELECT id, title FROM articles WHERE platform='douyin_music' "
                        "AND url=? AND status='done'", (url,)).fetchone()
    if row:
        return {"id": row[0], "ok": True, "platform": "douyin_music",
                "title": row[1] or "已抓过", "skipped": True,
                "md": "", "vault_path": "",
                "follow": f"该链接已采集过（记录 {row[0]}），自动跳过"}
    out = dm.ingest(url, vault_root=ART_VAULT, with_video=with_video,
                    transcribe=transcribe)
    vpath = ""
    if write_vault and out.get("md"):
        os.makedirs(ART_VAULT, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        vpath = os.path.join(ART_VAULT, f"{ts}-{out['aweme_id']}.md")
        with io.open(vpath, "w", encoding="utf-8") as f:
            f.write(out["md"])
    aid, _ = save_article(url, out["platform"], out["title"], out.get("md", ""),
                          vault_path=vpath, source=out.get("source", ""))
    return {"id": aid, "ok": True, "platform": "douyin_music",
            "title": out["title"], "source": out.get("source", ""),
            "aweme_id": out.get("aweme_id", ""), "md": out.get("md", ""),
            "media_rel": out.get("media_rel", ""),
            "video_rel": out.get("video_rel", ""), "vault_path": vpath,
            "skipped": False}


def _douyin_playlist_rows(source: str, cur_aid: str = "") -> list:
    """播放列表：同号主优先（号主为空则全部抖音音乐），当前条在前。"""
    rows, seen = [], set()
    with db() as c:
        qs = ("SELECT id, url, title, source FROM articles "
              "WHERE platform='douyin_music' AND status='done'")
        args = ()
        if source:
            qs += " AND source=?"
            args = (source,)
        qs += " ORDER BY created_at DESC LIMIT 100"
        try:
            allrows = c.execute(qs, args).fetchall()
        except Exception:
            allrows = []
    if not allrows and source:
        with db() as c:
            allrows = c.execute(
                "SELECT id, url, title, source FROM articles "
                "WHERE platform='douyin_music' AND status='done' "
                "ORDER BY created_at DESC LIMIT 100").fetchall()
    import douyin_music as dm
    # 当前条排最前，其余保持时间序
    ordered = []
    for r in allrows:
        if r[0] == cur_aid:
            ordered.insert(0, r)
        else:
            ordered.append(r)
    for aid, u, t, src in ordered:
        vid = dm.extract_id(u or "")
        if not vid or vid in seen:
            continue
        seen.add(vid)
        rows.append({"aid": aid, "vid": vid, "title": (t or f"抖音 {vid}")[:50],
                     "src": src or ""})
        if len(rows) >= 50:
            break
    return rows


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        # 页面与接口禁用缓存，避免改版后浏览器仍显示旧页面
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype, fname, inline=False):
        with io.open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition",
                         f'{"inline" if inline else "attachment"}; filename="{fname}"')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        if p == "/" or p == "/index.html":
            try:
                with io.open(os.path.join(BASE, "index.html"), "r", encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception:
                self._send(404, "index.html missing", "text/plain; charset=utf-8")
            return
        # 本地静态资源（marked / dompurify 等，仅 vendor/ 下 .js/.css，防目录穿越）
        if p.startswith("/vendor/"):
            fname = p[len("/vendor/"):]
            if ".." in fname or fname.startswith("/") or not fname.endswith((".js", ".css")):
                self._send(404, {"error": "not found"})
                return
            fpath = os.path.join(BASE, "vendor", fname)
            if os.path.isfile(fpath):
                with io.open(fpath, "rb") as f:
                    data = f.read()
                ctype = "application/javascript; charset=utf-8" if fname.endswith(".js") else "text/css; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "not found"})
            return
        # vault 本地化音频/LRC（VOA 等，media/... 相对路径 Web 渲染打到站点根，这里映射回 vault）
        if p.startswith("/media/"):
            fname = urllib.parse.unquote(p[len("/media/"):])
            parts = fname.split("/")
            def _seg_ok2(s):
                return bool(s) and ".." not in s and "/" not in s and "\\" not in s \
                    and all(c.isprintable() for c in s)
            if len(parts) != 2 or not _seg_ok2(parts[0]) or not _seg_ok2(parts[1]):
                self._send(404, {"error": "not found"})
                return
            fpath = os.path.join(ART_VAULT, "media", parts[0], parts[1])
            if os.path.isfile(fpath):
                ext = parts[1].rsplit(".", 1)[-1].lower()
                ctype = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav",
                         "mp4": "video/mp4", "webm": "video/webm",
                         "lrc": "text/plain; charset=utf-8",
                         "srt": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")
                fsize = os.path.getsize(fpath)
                # Range 分段响应（视频/音频拖动进度条必需）
                rng = self.headers.get("Range") or ""
                m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
                start, end = 0, fsize - 1
                partial = False
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        if m.group(2):
                            end = min(int(m.group(2)), fsize - 1)
                    else:
                        start = max(fsize - int(m.group(2)), 0)
                    start = min(start, fsize - 1)
                    end = max(end, start)
                    partial = True
                length = end - start + 1
                with io.open(fpath, "rb") as f:
                    f.seek(start)
                    data = f.read(length)
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{fsize}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "not found"})
            return
        # vault 本地化图片（记录中心 Web 渲染相对路径 images/... 会打到站点根，这里映射回 vault）
        if p.startswith("/images/"):
            fname = urllib.parse.unquote(p[len("/images/"):])
            parts = fname.split("/")
            # 仅允许 <platform>/<file> 两段；文件名可含中文/emoji，
            # 但禁路径分隔符、.. 与控制字符（防目录穿越）
            def _seg_ok(s):
                return bool(s) and ".." not in s and "/" not in s and "\\" not in s \
                    and all(c.isprintable() for c in s)
            if len(parts) != 2 or not _seg_ok(parts[0]) or not _seg_ok(parts[1]):
                self._send(404, {"error": "not found"})
                return
            # 图片实际落在 <vault 根>/images/<platform>/，而 ART_VAULT 指向 <vault 根>/08-文章笔记。
            # 两种根都试：兼容 ARTICLE_VAULT_DIR 被自定义指向 vault 根的情况。
            fpath = os.path.join(ART_VAULT, "images", parts[0], parts[1])
            if not os.path.isfile(fpath):
                fpath = os.path.join(os.path.dirname(ART_VAULT), "images",
                                     parts[0], parts[1])
            if os.path.isfile(fpath):
                ext = parts[1].rsplit(".", 1)[-1].lower()
                ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                         "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}.get(ext, "application/octet-stream")
                with io.open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "not found"})
            return
        # VOA 逐句学习播放器（音频+双语字幕同步，翻译可显示/遮掩/隐藏）
        m = re.match(r"^/player/voa/(\d+)$", p)
        if m:
            voaid = m.group(1)
            title = ""
            try:
                with db() as c:
                    r = c.execute(
                        "SELECT title FROM articles WHERE platform='voa' "
                        "AND url LIKE ? ORDER BY created_at DESC LIMIT 1",
                        (f"%id={voaid}%",)).fetchone()
                    title = r[0] if r else ""
            except Exception:
                pass
            import voa_player
            code, html = voa_player.render(voaid, title=title)
            self.send_response(code)
            body = html.encode("utf-8")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        # 抖音音乐播放器（纯播放+播放列表连播）。
        # <key> 两种形态：纯数字长 id = aweme_id；含 '-' = articles.id（记录主键）
        m = re.match(r"^/player/douyin/([^/]+)$", p)
        if m:
            import douyin_music as dm
            import douyin_player
            key = urllib.parse.unquote(m.group(1))
            vid, title, author, aid = "", "", "", ""
            if re.fullmatch(r"\d{10,}", key):
                vid = key
                try:
                    with db() as c:
                        r = c.execute(
                            "SELECT id, title, source FROM articles "
                            "WHERE platform='douyin_music' AND url LIKE ? "
                            "ORDER BY created_at DESC LIMIT 1",
                            (f"%{vid}%",)).fetchone()
                        if r:
                            aid, title, author = r[0], r[1] or "", r[2] or ""
                except Exception:
                    pass
            else:
                aid = key
                try:
                    with db() as c:
                        r = c.execute(
                            "SELECT url, title, source FROM articles "
                            "WHERE id=? AND platform='douyin_music'",
                            (aid,)).fetchone()
                        if not r:
                            self._send(404, "<h1>记录不存在</h1>", "text/html; charset=utf-8")
                            return
                        vid = dm.extract_id(r[0] or "")
                        title, author = r[1] or "", r[2] or ""
                except Exception:
                    pass
            if not vid:
                self._send(404, "<h1>无法从记录解析 aweme_id</h1>",
                           "text/html; charset=utf-8")
                return
            sents, sub_source = [], ""
            try:
                lrcp = dm.lrc_path(ART_VAULT, vid)
                if os.path.isfile(lrcp):
                    import douyin_player as _dp
                    sents = _dp.parse_lrc(lrcp)
                    sub_source = "官方字幕 / AI 转写"
            except Exception:
                pass
            code, html = douyin_player.render(
                vid, title=title, author=author,
                playlist=_douyin_playlist_rows(author, cur_aid=aid),
                sents=sents, sub_source=sub_source)
            body = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if p == "/api/history":
            q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            rows = []
            with db() as c:
                if q:
                    like = f"%{q}%"
                    cur = c.execute(
                        "SELECT id,url,title,created_at,md_len,use_llm,status FROM crawls "
                        "WHERE url LIKE ? OR title LIKE ? ORDER BY created_at DESC LIMIT 200",
                        (like, like))
                else:
                    cur = c.execute(
                        "SELECT id,url,title,created_at,md_len,use_llm,status FROM crawls "
                        "ORDER BY created_at DESC LIMIT 200")
                for r in cur.fetchall():
                    rows.append(dict(zip(
                        ["id", "url", "title", "created_at", "md_len", "use_llm", "status"], r)))
            self._send(200, rows)
            return
        m = re.match(r"^/api/crawls/([^/]+)$", p)
        if m:
            cid = m.group(1)
            with db() as c:
                row = c.execute(
                    "SELECT id,url,title,created_at,md_len,fit_len,use_llm,status,error "
                    "FROM crawls WHERE id=?", (cid,)).fetchone()
            if not row:
                self._send(404, {"error": "not found"})
                return
            rec = dict(zip(["id", "url", "title", "created_at", "md_len",
                            "fit_len", "use_llm", "status", "error"], row))
            md_path = os.path.join(CRAWLS_DIR, cid + ".md")
            rec["markdown"] = io.open(md_path, "r", encoding="utf-8").read() if os.path.exists(md_path) else ""
            jp = os.path.join(CRAWLS_DIR, cid + ".json")
            rec["extracted"] = json.load(io.open(jp, "r", encoding="utf-8")) if os.path.exists(jp) else None
            self._send(200, rec)
            return
        m = re.match(r"^/api/crawls/([^/]+)/download$", p)
        if m:
            cid = m.group(1)
            path = os.path.join(CRAWLS_DIR, cid + ".md")
            if os.path.exists(path):
                self._send_file(path, "text/markdown; charset=utf-8", f"{cid}.md")
            else:
                self._send(404, "not found")
            return
        if p == "/api/articles":
            q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            rows = []
            with db() as c:
                if q:
                    like = f"%{q}%"
                    cur = c.execute(
                        "SELECT id,url,platform,title,created_at,md_len,status,vault_path,"
                        "category,source,author,series "
                        "FROM articles WHERE url LIKE ? OR title LIKE ? "
                        "ORDER BY created_at DESC LIMIT 200", (like, like))
                else:
                    cur = c.execute(
                        "SELECT id,url,platform,title,created_at,md_len,status,vault_path,"
                        "category,source,author,series "
                        "FROM articles ORDER BY created_at DESC LIMIT 5000")
                for r in cur.fetchall():
                    rows.append(dict(zip(
                        ["id", "url", "platform", "title", "created_at",
                         "md_len", "status", "vault_path", "category", "source", "author", "series"], r)))
            self._send(200, rows)
            return
        m = re.match(r"^/api/articles/([^/]+)$", p)
        if m:
            aid = m.group(1)
            with db() as c:
                row = c.execute(
                    "SELECT id,url,platform,title,created_at,md_len,status,vault_path,error,"
                    "category,source,author,series "
                    "FROM articles WHERE id=?", (aid,)).fetchone()
            if not row:
                self._send(404, {"error": "not found"})
                return
            rec = dict(zip(["id", "url", "platform", "title", "created_at",
                            "md_len", "status", "vault_path", "error",
                            "category", "source", "author", "series"], row))
            md = ""
            vpath = rec.get("vault_path") or ""
            if vpath and os.path.isfile(vpath):
                with io.open(vpath, "r", encoding="utf-8") as f:
                    md = f.read()
            else:
                cp = os.path.join(CRAWLS_DIR, "article_" + aid + ".md")
                if os.path.exists(cp):
                    with io.open(cp, "r", encoding="utf-8") as f:
                        md = f.read()
            rec["markdown"] = md
            self._send(200, rec)
            return
        # ---------------- VoiceStudio TTS ----------------
        if p == "/api/tts/status":
            if vt is None:
                self._send(200, {"up": False, "error": "voice_tts 模块未加载"})
                return
            up, info = vt.health()
            self._send(200, {"up": up, **info})
            return
        if p == "/api/tts/voices":
            if vt is None:
                self._send(500, {"error": "voice_tts 模块未加载"})
                return
            voices, err = vt.list_voices()
            if err:
                self._send(502, {"error": f"VoiceStudio 后端不可达: {err}"})
                return
            self._send(200, voices)
            return
        if p == "/api/tts/history":
            rows = []
            with db() as c:
                cur = c.execute(
                    "SELECT id,created_at,text,voice,fmt,chars,chunks,seconds,file,error "
                    "FROM tts ORDER BY created_at DESC LIMIT 5000")
                for r in cur.fetchall():
                    rows.append(dict(zip(
                        ["id", "created_at", "text", "voice", "fmt", "chars",
                         "chunks", "seconds", "file", "error"], r)))
            self._send(200, rows)
            return
        m = re.match(r"^/api/tts/files/([A-Za-z0-9_.\-]+)$", p)
        if m:
            fp = os.path.join(TTS_OUT, m.group(1))
            if not os.path.isfile(fp):
                self._send(404, {"error": "not found"})
                return
            ctype = "audio/mpeg" if fp.endswith(".mp3") else "audio/wav"
            self._send_file(fp, ctype, m.group(1), inline=True)
            return
        if p == "/api/video/history":
            rows = []
            with db() as c:
                cur = c.execute(
                    "SELECT id,source_url,title,created_at,md_len,status,vault_path,category,source,author,series "
                    "FROM videos ORDER BY created_at DESC LIMIT 5000")
                for r in cur.fetchall():
                    rows.append(dict(zip(
                        ["id", "source_url", "title", "created_at",
                         "md_len", "status", "vault_path", "category", "source", "author", "series"], r)))
            self._send(200, rows)
            return
        if p == "/api/dims":
            # 维度池（管理弹窗预先添加的分类/来源/作者名，0 条记录也保留）
            out = {}
            with db() as c:
                for d in ("category", "source", "author", "series"):
                    out[d] = [r[0] for r in c.execute(
                        "SELECT name FROM dim_pool WHERE dim=? ORDER BY name", (d,)).fetchall()]
            self._send(200, out)
            return
        if p == "/api/skillpack/candidates":
            try:
                cands = _skillpack_candidates()
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
                return
            self._send(200, {"candidates": cands})
            return
        if p == "/api/analysis/candidates":
            if ca is None:
                self._send(500, {"error": "content_analyze 模块未加载"})
                return
            try:
                cands = _analysis_candidates()
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
                return
            self._send(200, {"candidates": cands})
            return
        if p == "/api/analysis/status":
            self._send(200, _analysis_state)
            return
        if p == "/api/upgrade/candidates":
            try:
                cands = _upgrade_candidates()
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
                return
            self._send(200, {"candidates": cands})
            return
        if p == "/api/upgrade/status":
            self._send(200, _upg_state)
            return
        if p == "/api/inbox/list":
            try:
                rows = _inbox_rows()
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
                return
            total = sum(r["size"] for r in rows)
            self._send(200, {"files": rows, "total_size": total})
            return
        if p == "/api/video/progress":
            self._send(200, vp.get_progress())
            return
        if p == "/api/skillpack/status":
            self._send(200, _distill_state)
            return
        if p == "/api/ui/modal":
            self._send(200, _ui_modal_state)
            return
        if p == "/api/deepread/health":
            h = _deepread_health()
            if h:
                self._send(200, {"ok": True, "url": DEEPREAD_URL,
                                 "modes": h.get("modes") or [],
                                 "version": h.get("version", "")})
            else:
                self._send(200, {"ok": False,
                                 "error": "DeepRead 服务未响应（默认 127.0.0.1:8790，先启动 deepread 的 server.py）"})
            return
        if p == "/api/video/health":
            # 工具可用性自诊断：确认当前进程加载的是新代码、依赖齐全
            health = {"python": sys.executable, "tools": {}}
            try:
                yt = vdl.get_yt_dlp_cmd()
                health["tools"]["yt_dlp"] = {"ok": True, "cmd": yt}
            except Exception as e:
                health["tools"]["yt_dlp"] = {"ok": False, "error": str(e)[:300]}
            try:
                ff = vp.get_ffmpeg()
                health["tools"]["ffmpeg"] = {"ok": bool(ff and os.path.exists(ff)),
                                             "path": ff}
            except Exception as e:
                health["tools"]["ffmpeg"] = {"ok": False, "error": str(e)[:300]}
            try:
                import faster_whisper  # noqa
                ws_dir = os.path.join(vp.WHISPER_LOCAL_ROOT,
                                      f"faster-whisper-{vp.TRANSCRIBE_MODEL}")
                binp = os.path.join(ws_dir, "model.bin")
                local_ok = os.path.isfile(binp) and os.path.getsize(binp) > 1_000_000
                health["tools"]["faster_whisper"] = {
                    "ok": True, "local_model": local_ok,
                    "model": vp.TRANSCRIBE_MODEL if local_ok else "tiny(回退)",
                    "model_dir": ws_dir if local_ok else "",
                    # 转写设备：auto 时的实际结果（GPU 优先，失败/显存不足自动降级 CPU）
                    "device_pref": getattr(vp, "WHISPER_DEVICE", "?"),
                    "device_used": vp._WHISPER_CACHE.get("device") or "(未加载，首次转写时决定)",
                    "compute_type": vp._WHISPER_CACHE.get("compute") or "",
                    "cuda_dll_dirs": getattr(vp, "_CUDA_DLLS", {}).get("dirs") or [],
                    "cuda_downgrade": getattr(vp, "_CUDA_DISABLED", {}).get("why") or "",
                    "vram_free_mb": vp._vram_free_mb(),
                }
            except Exception as e:
                health["tools"]["faster_whisper"] = {"ok": False,
                                                     "error": "未安装（转写将降级）"}
            health["vault"] = vp.VAULT
            self._send(200, health)
            return
        m = re.match(r"^/api/video/records/([^/]+)$", p)
        if m:
            vid = m.group(1)
            with db() as c:
                row = c.execute(
                    "SELECT id,source_url,title,created_at,md_len,status,vault_path,error,category,source,author,series "
                    "FROM videos WHERE id=?", (vid,)).fetchone()
            if not row:
                self._send(404, {"error": "not found"})
                return
            rec = dict(zip(["id", "source_url", "title", "created_at", "md_len",
                            "status", "vault_path", "error", "category", "source", "author", "series"], row))
            md = ""
            vpath = rec.get("vault_path") or ""
            if vpath and os.path.isfile(vpath):
                with io.open(vpath, "r", encoding="utf-8") as f:
                    md = f.read()
            else:
                cp = os.path.join(CRAWLS_DIR, "video_" + vid + ".md")
                if os.path.exists(cp):
                    with io.open(cp, "r", encoding="utf-8") as f:
                        md = f.read()
            rec["markdown"] = md
            self._send(200, rec)
            return
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        # 删除 TTS 记录（连同音频文件）
        m = re.match(r"^/api/tts/history/([^/]+)$", self.path)
        if m:
            tid = m.group(1)
            with _lock, db() as c:
                row = c.execute("SELECT file FROM tts WHERE id=?", (tid,)).fetchone()
                if not row:
                    self._send(404, {"error": "not found"})
                    return
                c.execute("DELETE FROM tts WHERE id=?", (tid,))
                c.commit()
            if row[0]:
                fp = os.path.join(TTS_OUT, os.path.basename(row[0]))
                if os.path.isfile(fp):
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
            self._send(200, {"ok": True})
            return
        # 删除分类/来源/作者：该值下的记录回落（记录本身不动）；?dim=source / ?dim=author 指定列
        _path_only, _, _query = self.path.partition("?")
        _dim_col = ("author" if "dim=author" in _query
                    else "source" if "dim=source" in _query
                    else "series" if "dim=series" in _query else "category")
        m = re.match(r"^/api/video/cats/(.+)$", _path_only)
        if m:
            cat = urllib.parse.unquote(m.group(1)).strip()
            if not cat:
                self._send(400, {"error": "分类名为空"})
                return
            _is_parent = (_dim_col == "category" and CAT_SEP not in cat)
            _pref = cat + CAT_SEP
            with _lock:
                with db() as c:
                    n = c.execute(f"UPDATE videos SET {_dim_col}='' WHERE {_dim_col}=?",
                                  (cat,)).rowcount
                    # 文章记录共用同一套分类/来源池，联动清空
                    n += c.execute(f"UPDATE articles SET {_dim_col}='' WHERE {_dim_col}=?",
                                   (cat,)).rowcount
                    # 维度池里的同名项一并删除（0 条记录的池项也能删）
                    c.execute("DELETE FROM dim_pool WHERE dim=? AND name=?", (_dim_col, cat))
                    if _is_parent:
                        # 删父分类：其下所有子分类记录回落未分类、池项一并删除
                        for _t in ("videos", "articles"):
                            for _rid, _v in c.execute(
                                    f"SELECT id, {_dim_col} FROM {_t} WHERE {_dim_col} LIKE ?",
                                    (_pref + "%",)).fetchall():
                                if _v and _v.startswith(_pref):
                                    c.execute(f"UPDATE {_t} SET {_dim_col}='' WHERE id=?", (_rid,))
                                    n += 1
                        for (_pn,) in c.execute(
                                "SELECT name FROM dim_pool WHERE dim=?", (_dim_col,)).fetchall():
                            if _pn.startswith(_pref):
                                c.execute("DELETE FROM dim_pool WHERE dim=? AND name=?",
                                          (_dim_col, _pn))
                    if _dim_col == "author":
                        # 删作者：其下作品系列一并清空（记录本身不动）
                        _apref = cat + CAT_SEP
                        for _t in ("videos", "articles"):
                            for _rid, _v in c.execute(
                                    f"SELECT id, series FROM {_t} WHERE series LIKE ?",
                                    (_apref + "%",)).fetchall():
                                if _v and _v.startswith(_apref):
                                    c.execute(f"UPDATE {_t} SET series='' WHERE id=?", (_rid,))
                        for (_pn,) in c.execute(
                                "SELECT name FROM dim_pool WHERE dim='series'").fetchall():
                            if _pn.startswith(_apref):
                                c.execute("DELETE FROM dim_pool WHERE dim='series' AND name=?", (_pn,))
                    c.commit()
            self._send(200, {"ok": True, "affected": n})
            return
        m = re.match(r"^/api/articles/([^/]+)$", self.path)
        if m:
            aid = m.group(1)
            removed = []
            with _lock:
                with db() as c:
                    row = c.execute(
                        "SELECT vault_path, platform, url FROM articles WHERE id=?",
                        (aid,)).fetchone()
                    c.execute("DELETE FROM articles WHERE id=?", (aid,))
                    c.commit()
            if row and row[0] and os.path.isfile(row[0]):
                try:
                    os.remove(row[0])
                    removed.append(row[0])
                except Exception:
                    pass
            # 抖音音乐：连同本地媒体（m4a/mp3/mp4）与封面一并删除
            if row and row[1] == "douyin_music":
                try:
                    import douyin_music as dm
                    vid = dm.extract_id(row[2] or "")
                    if vid:
                        removed += dm.cleanup_media(ART_VAULT, vid)
                except Exception:
                    pass
            fp = os.path.join(CRAWLS_DIR, "article_" + aid + ".md")
            if os.path.exists(fp):
                try:
                    os.remove(fp)
                    removed.append(fp)
                except Exception:
                    pass
            self._send(200, {"ok": True, "removed": removed})
            return
        m = re.match(r"^/api/crawls/([^/]+)$", self.path)
        if m:
            cid = m.group(1)
            with _lock:
                with db() as c:
                    c.execute("DELETE FROM crawls WHERE id=?", (cid,))
                    c.commit()
                for ext in (".md", ".fit.md", ".json"):
                    fp = os.path.join(CRAWLS_DIR, cid + ext)
                    if os.path.exists(fp):
                        os.remove(fp)
            self._send(200, {"ok": True})
            return
        m = re.match(r"^/api/video/([^/]+)$", self.path)
        if m:
            vid = m.group(1)
            removed = []
            with _lock:
                with db() as c:
                    row = c.execute(
                        "SELECT vault_path FROM videos WHERE id=?", (vid,)).fetchone()
                    c.execute("DELETE FROM videos WHERE id=?", (vid,))
                    c.commit()
            # 删知识库内的笔记（自包含 md，无外部引用）
            if row and row[0] and os.path.isfile(row[0]):
                try:
                    os.remove(row[0])
                    removed.append(row[0])
                except Exception:
                    pass
            # 删服务端的 md 副本
            fp = os.path.join(CRAWLS_DIR, "video_" + vid + ".md")
            if os.path.exists(fp):
                try:
                    os.remove(fp)
                    removed.append(fp)
                except Exception:
                    pass
            self._send(200, {"ok": True, "removed": removed})
            return
        self._send(404, {"error": "not found"})

    def do_PATCH(self):
        # 编辑视频记录：改名（同步重命名 Obsidian 笔记文件）/ 归类
        m = re.match(r"^/api/video/([^/]+)$", self.path)
        if m:
            vid = m.group(1)
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            new_title = (data.get("title") or "").strip()
            new_cat = data.get("category")
            new_src = data.get("source")
            with _lock:
                with db() as c:
                    row = c.execute(
                        "SELECT title, vault_path, category FROM videos WHERE id=?",
                        (vid,)).fetchone()
                    if not row:
                        self._send(404, {"error": "not found"})
                        return
                    old_title, vpath, _old_cat = row
                    vault_renamed = False
                    if new_title and new_title != old_title:
                        # 同步重命名知识库里的笔记文件（保持库内一致）
                        if vpath and os.path.isfile(vpath):
                            safe = re.sub(r'[\\/:*?"<>|\r\n]', "_", new_title)[:120]
                            nv = os.path.join(os.path.dirname(vpath), safe + ".md")
                            if not os.path.exists(nv):
                                try:
                                    os.rename(vpath, nv)
                                    vpath = nv
                                    vault_renamed = True
                                except Exception:
                                    pass  # 文件被占用等：只改数据库，vault_path 不变
                        c.execute("UPDATE videos SET title=?, vault_path=? WHERE id=?",
                                  (new_title[:120], vpath, vid))
                    if new_cat is not None:
                        cat = (str(new_cat) or "").strip()[:CAT_MAX]
                        c.execute("UPDATE videos SET category=? WHERE id=?", (cat, vid))
                    if new_src is not None:
                        sv = (str(new_src) or "").strip()[:30]
                        c.execute("UPDATE videos SET source=? WHERE id=?", (sv, vid))
                    if data.get("author") is not None:
                        aut = (str(data.get("author")) or "").strip()[:30]
                        c.execute("UPDATE videos SET author=? WHERE id=?", (aut, vid))
                        # 作者改名时同步系列归属前缀，避免系列仍挂在旧作者下
                        _srow = c.execute("SELECT series FROM videos WHERE id=?", (vid,)).fetchone()
                        _sold = (_srow[0] if _srow else "") or ""
                        if CAT_SEP in _sold:
                            _snew = aut + CAT_SEP + _sold.split(CAT_SEP, 1)[1]
                            c.execute("UPDATE videos SET series=? WHERE id=?",
                                      (_snew[:CAT_MAX], vid))
                    if data.get("series") is not None:
                        ser = (str(data.get("series")) or "").strip()[:CAT_MAX]
                        # 同时改作者时，强制把系列归属对齐新作者（防绕过 UI 造成孤儿系列）
                        _aut_now = ((str(data.get("author")) or "").strip()[:30]
                                    if data.get("author") is not None else "")
                        if _aut_now and CAT_SEP in ser:
                            ser = (_aut_now + CAT_SEP + ser.split(CAT_SEP, 1)[1])[:CAT_MAX]
                        c.execute("UPDATE videos SET series=? WHERE id=?", (ser, vid))
                    c.commit()
            self._send(200, {"ok": True, "vault_renamed": vault_renamed,
                             "vault_path": vpath})
            return
        # 编辑文章记录：改名（同步重命名 Obsidian 笔记文件）+ 归类/标来源
        m = re.match(r"^/api/articles/([^/]+)$", self.path)
        if m:
            aid = m.group(1)
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            new_title = (data.get("title") or "").strip()
            if not new_title:
                self._send(400, {"error": "title required"})
                return
            with _lock:
                with db() as c:
                    row = c.execute("SELECT title, vault_path FROM articles WHERE id=?",
                                    (aid,)).fetchone()
                    if not row:
                        self._send(404, {"error": "not found"})
                        return
                    old_title, vpath = row
                    vault_renamed = False
                    if new_title != old_title:
                        if vpath and os.path.isfile(vpath):
                            safe = re.sub(r'[\\/:*?"<>|\r\n]', "_", new_title)[:120]
                            nv = os.path.join(os.path.dirname(vpath), safe + ".md")
                            if not os.path.exists(nv):
                                try:
                                    os.rename(vpath, nv)
                                    vpath = nv
                                    vault_renamed = True
                                except Exception:
                                    pass  # 文件被占用等：只改数据库
                        c.execute("UPDATE articles SET title=?, vault_path=? WHERE id=?",
                                  (new_title[:120], vpath, aid))
                    new_cat = data.get("category")
                    if new_cat is not None:
                        c.execute("UPDATE articles SET category=? WHERE id=?",
                                  ((str(new_cat) or "").strip()[:CAT_MAX], aid))
                    new_src = data.get("source")
                    if new_src is not None:
                        c.execute("UPDATE articles SET source=? WHERE id=?",
                                  ((str(new_src) or "").strip()[:30], aid))
                    if data.get("author") is not None:
                        aut = (str(data.get("author")) or "").strip()[:30]
                        c.execute("UPDATE articles SET author=? WHERE id=?", (aut, aid))
                        _srow = c.execute("SELECT series FROM articles WHERE id=?", (aid,)).fetchone()
                        _sold = (_srow[0] if _srow else "") or ""
                        if CAT_SEP in _sold:
                            _snew = aut + CAT_SEP + _sold.split(CAT_SEP, 1)[1]
                            c.execute("UPDATE articles SET series=? WHERE id=?",
                                      (_snew[:CAT_MAX], aid))
                    if data.get("series") is not None:
                        _ser = (str(data.get("series")) or "").strip()[:CAT_MAX]
                        _aut_now = ((str(data.get("author")) or "").strip()[:30]
                                    if data.get("author") is not None else "")
                        if _aut_now and CAT_SEP in _ser:
                            _ser = (_aut_now + CAT_SEP
                                    + _ser.split(CAT_SEP, 1)[1])[:CAT_MAX]
                        c.execute("UPDATE articles SET series=? WHERE id=?", (_ser, aid))
                    c.commit()
            self._send(200, {"ok": True, "vault_renamed": vault_renamed,
                             "vault_path": vpath})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # 批量归类：items=[{type,id},…] + category/source（键存在才修改；''=清空）
        # type: video->videos 表；article/voa/dymusic->articles 表（共用一套分类/来源池）
        if self.path == "/api/records/batch":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            items = data.get("items") or []
            if not isinstance(items, list) or not items:
                self._send(400, {"error": "items required（[{type,id},…]）"})
                return
            set_cat = "category" in data
            set_src = "source" in data
            set_aut = "author" in data
            set_ser = "series" in data
            if not (set_cat or set_src or set_aut or set_ser):
                self._send(400, {"error": "category/source/author/series 至少给一个（不修改的字段不要传）"})
                return
            cat = (str(data.get("category") or "")).strip()[:CAT_MAX] if set_cat else None
            src = (str(data.get("source") or "")).strip()[:30] if set_src else None
            aut = (str(data.get("author") or "")).strip()[:30] if set_aut else None
            ser = (str(data.get("series") or "")).strip()[:CAT_MAX] if set_ser else None
            if set_ser and set_aut and aut and CAT_SEP in (ser or ""):
                ser = (aut + CAT_SEP + ser.split(CAT_SEP, 1)[1])[:CAT_MAX]
            sets = []
            vals0 = []
            if set_cat:
                sets.append("category=?"); vals0.append(cat)
            if set_src:
                sets.append("source=?"); vals0.append(src)
            if set_aut:
                sets.append("author=?"); vals0.append(aut)
            if set_ser:
                sets.append("series=?"); vals0.append(ser)
            updated, missing = 0, []
            with _lock:
                with db() as c:
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        typ = (it.get("type") or "").strip()
                        rid = (it.get("id") or "").strip()
                        if typ == "video":
                            table = "videos"
                        elif typ in ("article", "voa", "dymusic"):
                            table = "articles"
                        else:
                            missing.append(f"{typ}:{rid}")
                            continue
                        if not rid or not c.execute(
                                f"SELECT 1 FROM {table} WHERE id=?", (rid,)).fetchone():
                            missing.append(f"{typ}:{rid}")
                            continue
                        c.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE id=?",
                                  vals0 + [rid])
                        # 批量改作者而没显式改系列时，同步系列前缀
                        if set_aut and not set_ser:
                            _srow = c.execute(
                                f"SELECT series FROM {table} WHERE id=?", (rid,)).fetchone()
                            _sold = (_srow[0] if _srow else "") or ""
                            if CAT_SEP in _sold:
                                _snew = aut + CAT_SEP + _sold.split(CAT_SEP, 1)[1]
                                c.execute(f"UPDATE {table} SET series=? WHERE id=?",
                                          (_snew[:CAT_MAX], rid))
                        updated += 1
                    c.commit()
            self._send(200, {"ok": True, "updated": updated, "missing": missing})
            return
        if self.path == "/api/ui/modal":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            fn = str(data.get("fn") or "")
            args = data.get("args") if isinstance(data.get("args"), list) else []
            ev = str(data.get("ev") or "")
            if re.fullmatch(r"[A-Za-z_$][\w$]{0,60}", fn):
                _ui_modal_state["fn"] = fn
                _ui_modal_state["args"] = [a for a in args
                                           if isinstance(a, (str, int, float))][:6]
            else:
                _ui_modal_state.update(fn="", args=[])
            _ui_modal_state["ts"] = int(datetime.datetime.now().timestamp() * 1000)
            # 调试日志：弹窗驻留排查（open/close/clear/restore 事件序列），滚动保留 200 行
            try:
                _lg = "_ui_modal_debug.log"
                _lines = []
                if os.path.isfile(_lg):
                    with open(_lg, encoding="utf-8", errors="replace") as f:
                        _lines = f.readlines()[-199:]
                _lines.append(f"{datetime.datetime.now().isoformat(timespec='seconds')}"
                              f" | {ev or 'set'} | {fn} | "
                              f"{json.dumps(_ui_modal_state['args'], ensure_ascii=False)}"
                              + (f" | stack: {data.get('stack')}" if data.get("stack") else "")
                              + "\n")
                with open(_lg, "w", encoding="utf-8") as f:
                    f.writelines(_lines)
            except Exception:
                pass
            self._send(200, {"ok": True})
            return
        if self.path == "/api/skillpack/run":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            files = data.get("files") or []
            allowed = {os.path.realpath(d) for d in _skillpack_vault_dirs()}
            safe = []
            for fp in files:
                fp = str(fp)
                rp = os.path.realpath(fp)
                if not fp.endswith(".md") or "技能包" in os.path.basename(fp):
                    continue
                if not any(rp == a or rp.startswith(a + os.sep) for a in allowed):
                    continue
                if os.path.isfile(rp):
                    safe.append(rp)
            if not safe:
                self._send(400, {"error": "没有有效的候选文件（须为存档笔记 md）"})
                return
            with _distill_lock:
                if _distill_state["running"]:
                    self._send(409, {"error": "蒸馏已在进行中，请等当前批次完成"})
                    return
                _distill_state.update(running=True, total=len(safe), done=0,
                                      current="", results=[])
            threading.Thread(target=_distill_worker, args=(safe,), daemon=True).start()
            self._send(200, {"ok": True, "total": len(safe)})
            return
        if self.path == "/api/analysis/run":
            if ca is None:
                self._send(500, {"error": "content_analyze 模块未加载"})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            ids = [str(x) for x in (data.get("ids") or [])]
            # 白名单校验：只接受 DB 里真实存在且 vault 文件可读的记录 id，防注入任意路径
            safe = []
            with db() as c:
                for aid in ids:
                    row = c.execute("SELECT vault_path FROM articles WHERE id=?",
                                    (aid,)).fetchone()
                    if row and row[0] and os.path.isfile(row[0]):
                        safe.append(aid)
            if not safe:
                self._send(400, {"error": "没有有效的记录 id"})
                return
            with _analysis_lock:
                if _analysis_state["running"]:
                    self._send(409, {"error": "要点解析回填已在进行中，请等当前批次完成"})
                    return
                _analysis_state.update(running=True, total=len(safe), done=0,
                                       current="", results=[])
            threading.Thread(target=_analysis_worker, args=(safe,), daemon=True).start()
            self._send(200, {"ok": True, "total": len(safe)})
            return
        if self.path == "/api/upgrade/run":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            # 白名单校验：只接受 DB 里真实存在且 vault 文件可读的记录 id
            req = {str(j.get("id")): j for j in (data.get("jobs") or [])
                   if j.get("id") and (j.get("distill") or j.get("ai"))}
            safe = {}
            with db() as c:
                for rid in req:
                    row = c.execute("SELECT vault_path FROM videos WHERE id=?",
                                    (rid,)).fetchone()
                    if row and row[0] and os.path.isfile(row[0]):
                        safe[rid] = {"id": rid,
                                     "distill": bool(req[rid].get("distill")),
                                     "ai": bool(req[rid].get("ai"))}
            jobs = list(safe.values())
            if not jobs:
                self._send(400, {"error": "没有有效的记录 id"})
                return
            with _upg_lock:
                if _upg_state["running"]:
                    self._send(409, {"error": "记录升级已在进行中，请等当前批次完成"})
                    return
                _upg_state.update(running=True, total=len(jobs), done=0,
                                  current="", results=[])
            threading.Thread(target=_upgrade_worker, args=(jobs,), daemon=True).start()
            self._send(200, {"ok": True, "total": len(jobs)})
            return
        if self.path == "/api/deepread/send":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            mode = str(data.get("mode") or "deep")
            items = data.get("items") or []
            if not items:
                self._send(400, {"error": "没有勾选任何记录"})
                return
            if not _deepread_health():
                self._send(503, {"error": "DeepRead 服务未响应（默认 127.0.0.1:8790），请先启动后重试"})
                return
            # 白名单：只接受库里真实存在 vault 的记录 id
            jobs = []
            with db() as c:
                for it in items:
                    t, rid = str(it.get("type") or ""), str(it.get("id") or "")
                    table = {"video": "videos", "voa": "videos",
                             "article": "articles", "dymusic": "articles"}.get(t)
                    if not table or not rid:
                        continue
                    row = c.execute(f"SELECT vault_path FROM {table} WHERE id=?",
                                    (rid,)).fetchone()
                    if row is not None:
                        jobs.append((t, rid))
            if not jobs:
                self._send(400, {"error": "没有有效的记录 id"})
                return
            results = [_dr_send_one(t, rid, mode) for t, rid in jobs]  # 串行提交
            okn = sum(1 for r in results if r.get("ok"))
            self._send(200, {"ok": True, "mode": mode, "sent": okn,
                             "total": len(results), "results": results})
            return
        if self.path == "/api/open/location":
            # 📂 在资源管理器中打开记录所在文件夹并选中文件
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            typ = data.get("type")
            rid = str(data.get("id") or "")
            fp = None
            try:
                with db() as c:
                    if typ == "video":
                        row = c.execute("SELECT vault_path FROM videos WHERE id=?",
                                        (rid,)).fetchone()
                        fp = row[0] if row else None
                    elif typ in ("article", "voa", "dymusic"):
                        try:
                            qid = int(rid)
                        except ValueError:
                            qid = rid
                        row = c.execute("SELECT vault_path FROM articles WHERE id=?",
                                        (qid,)).fetchone()
                        fp = row[0] if row else None
                    elif typ == "tts":
                        row = c.execute("SELECT file FROM tts WHERE id=?",
                                        (rid,)).fetchone()
                        fp = os.path.join(TTS_OUT, os.path.basename(row[0])) \
                            if row and row[0] else None
            except Exception:
                fp = None
            if not fp or not os.path.isfile(fp):
                self._send(404, {"error": "该记录没有对应的本地文件（网页类记录只存数据库，无 .md 文件）"})
                return
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(fp)])
            except Exception as e:
                self._send(500, {"error": f"打开资源管理器失败: {e}"})
                return
            self._send(200, {"ok": True, "path": fp})
            return
        if self.path == "/api/inbox/delete":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            inbox_real = os.path.realpath(vp.INBOX)
            requested = data.get("files") or []
            safe, rejected = [], []
            for fn in requested:
                raw = str(fn)
                fn = os.path.basename(raw)          # 只收文件名，防路径穿越
                fp = os.path.join(vp.INBOX, fn)
                if os.path.isfile(fp) and os.path.realpath(fp).startswith(inbox_real + os.sep):
                    safe.append(fp)
                else:
                    rejected.append(raw)
            print(f"[inbox/delete] 收到 {len(requested)} 项，有效 {len(safe)}，无效 {len(rejected)}"
                  + (f"；无效样本: {rejected[:3]}" if rejected else ""), flush=True)
            if not safe:
                sample = rejected[0][:80] if rejected else "(空数组)"
                self._send(400, {"error": f"没有有效的待删文件（收到 {len(requested)} 项，"
                                         f"均不在 videos_inbox 中，首项：{sample}）"})
                return
            freed = sum(os.path.getsize(f) for f in safe)
            try:
                import _recycle
                rc, aborted = _recycle.recycle(safe)
            except Exception as e:
                self._send(500, {"error": f"回收站调用失败: {type(e).__name__}: {e}"})
                return
            # SHFileOperationW 即使全部成功也可能返回 2（尤其 FOF_NOERRORUI），
            # 以「文件是否仍在原地」为准，别把成功误报成失败。
            left = [f for f in safe if os.path.exists(f)]
            if left and rc != 0:
                self._send(500, {"error": f"回收站返回码 {rc}"
                                 + ("（用户中止）" if aborted else "")
                                 + f"，{len(left)} 个文件仍在原地"})
                return
            self._send(200, {"ok": True, "deleted": len(safe) - len(left),
                             "failed": len(left), "freed": freed,
                             "rc": rc, "note": "回收站返回码非 0 但文件已移除，按成功处理" if rc and not left else ""})
            return
        _rename_p, _, _rename_q = self.path.partition("?")
        _mg_dim = ("author" if "dim=author" in _rename_q
                   else "source" if "dim=source" in _rename_q
                   else "series" if "dim=series" in _rename_q else "category")
        # 添加分类/来源/作者：写入维度池（0 条记录也保留，供批量归类/编辑下拉选用）
        if _rename_p == "/api/video/cats/add":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            name = (data.get("name") or "").strip()
            parent = (data.get("parent") or "").strip()
            if not name or CAT_SEP in name or CAT_SEP in parent:
                self._send(400, {"error": "名称不能为空，且不可包含层级分隔符"})
                return
            if parent and _mg_dim not in ("category", "series"):
                self._send(400, {"error": "只有分类/作品系列支持层级"})
                return
            if _mg_dim == "series" and not parent:
                self._send(400, {"error": "作品系列必须指定所属作者（parent）"})
                return
            full = (parent + CAT_SEP if parent else "") + name
            if len(name) > 30 or len(full) > CAT_MAX:
                self._send(400, {"error": "名称过长"})
                return
            with _lock:
                with db() as c:
                    if parent and _mg_dim == "category" and not c.execute(
                            "SELECT 1 FROM dim_pool WHERE dim='category' AND name=?",
                            (parent,)).fetchone():
                        # 父分类可能只存在于记录中（未在池里）→ 自动补一条池项，保证可管理
                        c.execute("INSERT OR IGNORE INTO dim_pool(dim,name) VALUES('category',?)",
                                  (parent,))
                    cur = c.execute("INSERT OR IGNORE INTO dim_pool(dim,name) VALUES(?,?)",
                                    (_mg_dim, full))
                    c.commit()
            self._send(200, {"ok": True, "added": cur.rowcount, "name": full})
            return
        if _rename_p == "/api/video/cats/rename":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._send(400, {"error": "请求体解析失败"})
                return
            old = (data.get("old") or "").strip()
            new = (data.get("new") or "").strip()
            _old_is_sub = CAT_SEP in old
            _new_is_sub = CAT_SEP in new
            if (not old or not new or len(new) > CAT_MAX
                    or _old_is_sub != _new_is_sub
                    or (_old_is_sub and old.split(CAT_SEP, 1)[0] != new.split(CAT_SEP, 1)[0])):
                self._send(400, {"error": "名称为空、层级不一致、过长，或子分类试图换父分类"})
                return
            _col = _mg_dim
            # 一级分类改名时，联动改所有 "父::子" 前缀；子分类改名只按全值处理
            _is_parent = (_mg_dim == "category" and CAT_SEP not in old)
            with _lock:
                with db() as c:
                    n = c.execute(f"UPDATE videos SET {_col}=? WHERE {_col}=?",
                                  (new, old)).rowcount
                    # 文章记录共用同一套分类/来源/作者池，联动更新
                    n += c.execute(f"UPDATE articles SET {_col}=? WHERE {_col}=?",
                                   (new, old)).rowcount
                    # 维度池里的同名项一并改名（0 条记录的池项也能重命名）
                    c.execute("UPDATE dim_pool SET name=? WHERE dim=? AND name=?",
                              (new, _mg_dim, old))
                    if _is_parent:
                        pref = old + CAT_SEP
                        # Python 判前缀，避免 LIKE 通配符误伤
                        for _t in ("videos", "articles"):
                            for _rid, _v in c.execute(
                                    f"SELECT id, {_col} FROM {_t} WHERE {_col} LIKE ?",
                                    (pref + "%",)).fetchall():
                                if _v and _v.startswith(pref):
                                    _nv = new + CAT_SEP + _v[len(pref):]
                                    if len(_nv) <= CAT_MAX:
                                        c.execute(f"UPDATE {_t} SET {_col}=? WHERE id=?",
                                                  (_nv, _rid))
                                        n += 1
                        for (_pn,) in c.execute(
                                "SELECT name FROM dim_pool WHERE dim=?", (_mg_dim,)).fetchall():
                            if _pn.startswith(pref):
                                _nv = new + CAT_SEP + _pn[len(pref):]
                                c.execute("UPDATE OR IGNORE dim_pool SET name=? WHERE dim=? AND name=?",
                                          (_nv, _mg_dim, _pn))
                    if _mg_dim == "author":
                        # 作者改名：其下所有作品系列的归属前缀同步改掉
                        _apref = old + CAT_SEP
                        for _t in ("videos", "articles"):
                            for _rid, _v in c.execute(
                                    f"SELECT id, series FROM {_t} WHERE series LIKE ?",
                                    (_apref + "%",)).fetchall():
                                if _v and _v.startswith(_apref):
                                    _sv = new + CAT_SEP + _v[len(_apref):]
                                    if len(_sv) <= CAT_MAX:
                                        c.execute(f"UPDATE {_t} SET series=? WHERE id=?",
                                                  (_sv, _rid))
                        for (_pn,) in c.execute(
                                "SELECT name FROM dim_pool WHERE dim='series'").fetchall():
                            if _pn.startswith(_apref):
                                _sv = new + CAT_SEP + _pn[len(_apref):]
                                c.execute("UPDATE OR IGNORE dim_pool SET name=? WHERE dim='series' AND name=?",
                                          (_sv, _pn))
                    c.commit()
            self._send(200, {"ok": True, "affected": n})
            return
        if self.path == "/api/crawl":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                url = (data.get("url") or "").strip()
                use_llm = bool(data.get("use_llm", False))
                if not url:
                    self._send(400, {"error": "url required"})
                    return
                cid = short_id(url)
                rec = {"id": cid, "url": url, "title": url, "created_at":
                       datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "md_len": 0, "fit_len": 0, "use_llm": 1 if use_llm else 0,
                       "status": "running", "error": ""}
                try:
                    md, fit, extracted = do_crawl(url, use_llm)
                    rec["title"] = (md.split("\n", 1)[0].lstrip("# ").strip() or url)[:120]
                    rec["md_len"] = len(md)
                    rec["fit_len"] = len(fit)
                    rec["status"] = "done"
                    save_crawl(rec, md, fit, extracted)
                    out = dict(rec)
                    out["markdown"] = md
                    out["extracted"] = extracted
                    self._send(200, out)
                except Exception as e:
                    rec["status"] = "error"
                    rec["error"] = str(e)[:500]
                    save_crawl(rec, "", "", None)
                    self._send(500, rec)
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        # ---------------- 文章/笔记采集（公众号/小红书） ----------------
        if self.path == "/api/article":
            try:
                if ai is None:
                    self._send(500, {"error": "article_ingest 模块未加载（看服务日志）"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                url = (data.get("url") or "").strip()
                write_vault = bool(data.get("write_vault", True))
                platform = (data.get("platform") or "").strip()
                do_analyze = bool(data.get("analyze", False))
                do_follow = bool(data.get("follow", False))
                if not url:
                    self._send(400, {"error": "url required"})
                    return
                self._send(200, do_article_ingest(url, write_vault, platform,
                                                  analyze=do_analyze,
                                                  follow=do_follow))
            except Exception as e:
                # 失败也落一条 error 记录，便于前端历史里看到原因
                try:
                    save_article(url, platform, "", "", error=str(e)[:500])
                except Exception:
                    pass
                self._send(500, {"error": str(e)[:500]})
            return
        # ---------------- VoiceStudio TTS 合成 ----------------
        if self.path == "/api/tts":
            rec = {"id": "", "created_at": "", "text": "", "voice": "",
                   "fmt": "", "chars": 0, "chunks": 0, "seconds": 0,
                   "file": "", "error": ""}
            try:
                if vt is None:
                    self._send(500, {"error": "voice_tts 模块未加载（看服务日志）"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                text = (data.get("text") or "").strip()
                voice = (data.get("voice") or "demo0001").strip()[:64]
                fmt = (data.get("fmt") or "mp3").strip().lower()
                steps = int(data.get("steps") or 16)
                if fmt not in ("mp3", "wav"):
                    fmt = "mp3"
                if not text:
                    self._send(400, {"error": "text 不能为空"})
                    return
                # 健康预检：给用户明确提示而不是干等超时
                up, hinfo = vt.health()
                if not up:
                    self._send(502, {"error": "VoiceStudio 后端未启动（需先运行 VoiceStudio，端口 3900）"})
                    return
                rid = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                rec.update(id=rid, created_at=rid, text=text[:2000],
                           voice=voice, fmt=fmt, chars=len(text))
                audio, ext, nchunks, err = vt.synthesize(text, voice, fmt, steps=steps)
                if err or not audio:
                    rec["error"] = (err or "合成失败")[:500]
                    with _lock, db() as c:
                        c.execute("INSERT OR REPLACE INTO tts VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  tuple(rec[k] for k in ["id", "created_at", "text", "voice",
                                                         "fmt", "chars", "chunks", "seconds",
                                                         "file", "error"]))
                        c.commit()
                    self._send(502, rec)
                    return
                fname = f"tts_{rid}.{ext}"
                with open(os.path.join(TTS_OUT, fname), "wb") as f:
                    f.write(audio)
                # 估算时长：wav 用 wave 模块精确读，mp3 按 ~128kbps 估算
                secs = 0.0
                if ext == "wav":
                    import wave as _wave
                    try:
                        w = _wave.open(os.path.join(TTS_OUT, fname), "rb")
                        secs = w.getnframes() / max(w.getframerate(), 1)
                        w.close()
                    except Exception:
                        pass
                else:
                    secs = len(audio) * 8.0 / 128000.0
                rec.update(file=fname, chunks=nchunks, seconds=round(secs, 1))
                with _lock, db() as c:
                    c.execute("INSERT OR REPLACE INTO tts VALUES (?,?,?,?,?,?,?,?,?,?)",
                              tuple(rec[k] for k in ["id", "created_at", "text", "voice",
                                                     "fmt", "chars", "chunks", "seconds",
                                                     "file", "error"]))
                    c.commit()
                self._send(200, {"ok": True, **rec})
            except Exception as e:
                rec["error"] = str(e)[:500]
                try:
                    with _lock, db() as c:
                        c.execute("INSERT OR REPLACE INTO tts VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  tuple(rec[k] for k in ["id", "created_at", "text", "voice",
                                                         "fmt", "chars", "chunks", "seconds",
                                                         "file", "error"]))
                        c.commit()
                except Exception:
                    pass
                self._send(500, {"error": str(e)[:500]})
            return
        # ---------------- 抖音音乐采集（免解析，媒体落地+极简笔记） ----------------
        if self.path == "/api/douyin_music":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                url = (data.get("url") or "").strip()
                write_vault = bool(data.get("write_vault", True))
                with_video = bool(data.get("with_video", True))
                transcribe = bool(data.get("transcribe", True))
                self._send(200, do_douyin_music(url, write_vault=write_vault,
                                                with_video=with_video,
                                                transcribe=transcribe))
            except Exception as e:
                # 失败也落一条 error 记录，便于历史里看到原因
                try:
                    _u = (data.get("url") if isinstance(data, dict) else "") or ""
                    save_article(_u, "douyin_music", "", "", error=str(e)[:500])
                except Exception:
                    pass
                self._send(500, {"error": str(e)[:500]})
            return
        # ---------------- 抖音音乐 补转写字幕（本地 whisper，存量记录可用） ----------------
        m = re.match(r"^/api/douyin_transcribe/([^/]+)$", self.path)
        if m and self.command == "POST":
            try:
                import douyin_music as dm
                key = urllib.parse.unquote(m.group(1))
                # key 支持记录 id 或纯 aweme_id
                vid = key if re.fullmatch(r"\d{10,}", key) else ""
                if not vid:
                    with db() as c:
                        r = c.execute(
                            "SELECT url FROM articles WHERE id=? AND platform='douyin_music'",
                            (key,)).fetchone()
                        vid = dm.extract_id(r[0]) if r else ""
                if not vid:
                    self._send(404, {"error": "记录不存在或无法解析 aweme_id"})
                    return
                if dm.has_lrc(ART_VAULT, vid):
                    self._send(200, {"ok": True, "skipped": True,
                                     "msg": "已有字幕，无需重复转写"})
                    return
                segs = dm.transcribe_lrc(ART_VAULT, vid)
                n = len(segs)
                # 歌词写进 md 笔记（无歌词区才补），便于识别歌名
                with db() as c:
                    r2 = c.execute("SELECT vault_path FROM articles "
                                   "WHERE platform='douyin_music' AND url LIKE ?",
                                   (f"%{vid}%",)).fetchone()
                if r2 and r2[0] and os.path.isfile(r2[0]) and segs:
                    import io as _io
                    _txt = _io.open(r2[0], encoding="utf-8").read()
                    if "## 🎙 歌词" not in _txt:
                        _txt += ("## 🎙 歌词（来自字幕，AI 听写可能有误）\n\n"
                                 + "\n".join(t for _s, _e, t in segs) + "\n\n")
                        _io.open(r2[0], "w", encoding="utf-8").write(_txt)
                self._send(200, {"ok": True, "sentences": n,
                                 "msg": f"转写完成：{n} 句（AI 听写，个别字可能有误）"})
            except Exception as e:
                self._send(500, {"error": str(e)[:400]})
            return
        # ---------------- 视频号/抖音 整理 ----------------
        if self.path == "/api/video":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                urls = data.get("urls") or []
                write_vault = bool(data.get("write_vault", True))
                bilingual = bool(data.get("bilingual", False))
                first_frame_only = bool(data.get("first_frame", False))
                skill_distill = bool(data.get("skill", False))
                ai_grab = bool(data.get("ai_grab", False))
                article_analyze = bool(data.get("article_analyze", False))
                source_hint = (data.get("source_hint") or "").strip()[:30]
                if not urls:
                    self._send(400, {"error": "urls 不能为空"})
                    return
                results = do_video_batch(urls, write_vault,
                                         bilingual=bilingual,
                                         first_frame_only=first_frame_only,
                                         source_hint=source_hint,
                                         skill_distill=skill_distill,
                                         ai_grab=ai_grab,
                                         article_analyze=article_analyze)
                self._send(200, {"results": results})
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        if self.path == "/api/video/profile":
            try:
                if dp is None:
                    self._send(500, {"error": "douyin_profile 模块未加载（看服务日志）"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                url = (data.get("url") or "").strip()
                # 数量：新语法 count_spec（'50'/'0'/'1-20'/'20-70'/'70-'），
                # 兼容旧 max_count 数字（缺省 50）
                if data.get("count_spec") is not None:
                    max_count, offset = _parse_count_spec(data.get("count_spec"))
                else:
                    mc = data.get("max_count", None)
                    max_count = 50 if mc is None else max(0, int(mc))
                    offset = 0
                if not url:
                    self._send(400, {"error": "url required（抖音用户主页/合集链接）"})
                    return
                # 采集比较慢（要滚动翻页），与视频流水线互不抢资源但自身串行
                with _profile_lock:
                    if dp.is_collection_url(url):
                        # 合集页：输出结构对齐主页采集（nickname=合集名），UI 流程复用
                        out = dp.fetch_collection_videos(url, verbose=False,
                                                         max_count=max_count,
                                                         offset=offset)
                    else:
                        out = dp.fetch_profile_videos(url, verbose=False,
                                                      max_count=max_count,
                                                      offset=offset)
                self._send(200, out)
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        if self.path == "/api/comments/fetch":
            try:
                if dcm is None:
                    self._send(500, {"error": "douyin_comments 模块未加载（看服务日志）"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                url = (data.get("url") or "").strip()
                try:
                    max_count = max(1, min(500, int(data.get("max_count", 200))))
                except (TypeError, ValueError):
                    max_count = 200
                if not url:
                    self._send(400, {"error": "url required（抖音视频链接或ID）"})
                    return
                # 占用 playwright 采集锁（同一时刻只跑一个浏览器会话）
                # 采集可能 30~90s（含页内翻页/CDP 兜底），调用方耐心等响应
                with _profile_lock:
                    out = dcm.fetch_comments(url, verbose=False,
                                             max_count=max_count)
                self._send(200, out)
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        if self.path == "/api/wechat/mp/list":
            try:
                if wmp is None:
                    self._send(500, {"error": "wechat_mp 模块未加载（看服务日志）"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                account = (data.get("url") or data.get("account") or "").strip()
                spec = data.get("count_spec", data.get("max_count", "0"))
                spec = str(spec) if spec not in (None, "") else "0"
                if not account:
                    self._send(400, {"error": "account required（公众号名称 / 主页链接 / 文章链接 / biz）"})
                    return
                self._send(200, wmp.collect(account, spec))
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        if self.path == "/api/twitter/profile":
            try:
                if twi is None:
                    self._send(500, {"error": "twitter_ingest 模块未加载（看服务日志）"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                url = (data.get("url") or "").strip()
                if data.get("count_spec") is not None:
                    max_count, offset = _parse_count_spec(data.get("count_spec"))
                else:
                    mc = data.get("max_count", None)
                    max_count = 50 if mc is None else max(0, int(mc))
                    offset = 0
                if not url:
                    self._send(400, {"error": "url required（Twitter 主页链接或 @handle）"})
                    return
                # 纯网络抓取（syndication/guest 通道 + fxtwitter 补文本），不占 playwright
                self._send(200, twi.list_user_tweets(url, max_count, offset=offset))
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        if self.path.split("?")[0] == "/api/video/upload":
            try:
                _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                _src_hint = (_q.get("source_hint", [""])[0] or "").strip()[:30]
                ctype = self.headers.get("Content-Type", "")
                write_vault = True
                if "multipart/form-data" not in ctype:
                    self._send(400, {"error": "需要 multipart/form-data"})
                    return
                boundary = ctype.split("boundary=")[-1].strip()
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                files = parse_multipart(body, boundary)
                if not files:
                    self._send(400, {"error": "未收到文件"})
                    return
                results = []
                for fname, fdata in files:
                    outp = os.path.join(vp.INBOX, fname)
                    with open(outp, "wb") as f:
                        f.write(fdata)
                    with _video_lock:
                        rec = do_video_pipeline("", outp, write_vault,
                                                skill_distill=bool(_q.get("skill", ["0"])[0] in ("1", "true")))
                    rec["source_url"] = "(本地文件) " + fname
                    vid, _ = save_video(rec)
                    rec["id"] = vid
                    results.append(rec)
                self._send(200, {"results": results})
            except Exception as e:
                self._send(500, {"error": str(e)[:500]})
            return
        self._send(404, {"error": "not found"})


class NoReuseServer(ThreadingHTTPServer):
    # 禁用 SO_REUSEADDR：Windows 下它允许多个进程重复绑同一端口，
    # 造成双实例并存（请求随机分发 + GPU/模型争抢死锁），必须独占
    allow_reuse_address = False


def main():
    # 单实例守卫：启动前主动探测端口，已有实例则拒绝启动
    import socket
    _s = socket.socket()
    _s.settimeout(1)
    _already = (_s.connect_ex(("127.0.0.1", PORT)) == 0)
    _s.close()
    if _already:
        print(f"[abort] 端口 {PORT} 已有实例在运行，拒绝重复启动（这是防双实例死锁的守卫）")
        sys.exit(1)
    init_db()
    _backfill_wechat_images()   # 存量公众号记录图片本地化（幂等）
    _backfill_vault_refs()      # 后台：修图引用前缀 + 图片型笔记补 OCR（幂等）
    srv = NoReuseServer(("127.0.0.1", PORT), Handler)
    print(f"crawl4ai app running at http://127.0.0.1:{PORT} (pid={os.getpid()})")
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
