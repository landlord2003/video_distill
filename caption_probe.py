#!/usr/bin/env python3
"""软字幕探测：有则直接取用，无则回落 whisper 转写。

用户拍板（2026-11-15）：抓取视频后先判断有没有软字幕，有就直接抓，没有走原路径。

设计红线
--------
1. **绝不阻断主流水线**：任何异常 / 风控限流 / 无字幕都返回 (None, note)，
   由调用方继续走原来的 faster-whisper 路径。
2. **尽量零额外请求**，按优先级取：
   ① 调用方传入的 aweme_detail（playwright/CDP 下载兜底本来就有）
   ② yt-dlp 落在视频同目录的 sidecar 字幕（.srt/.vtt/.json）
   ③ 进程内 detail 缓存（AI 解析抓取与字幕探测共享同一次请求）
   ④ 以上都没有才发**一次**短超时 detail 请求
3. **熔断 + 冷却**：连续 2 次探测失败后冷却 15 分钟，冷却期内不再发 detail 请求
   （2026-11-15 实测：连续抓取后 detail 会被限流，逐条重试只会加重风控）。
   冷却期仍会走 ①② 零成本路径。
4. 环境变量 `CAPTION_PROBE=0` 可整体关闭探测（运维后门，默认开）。

输出 segments 格式与 whisper 完全一致：[(start_sec, end_sec, text), ...]，
可直接喂 video_pipeline.summarize(segments=...) 产出「mm:ss 章节」。
"""

import json
import os
import re
import time
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

ENABLED = os.environ.get("CAPTION_PROBE", "1") != "0"
FAIL_LIMIT = 2
COOLDOWN = 15 * 60
CACHE_TTL = 30 * 60

_SRT_TS = re.compile(
    r"(\d{1,2}:)?(\d{1,2}):(\d{2})[.,](\d{1,3})\s*-->\s*"
    r"(\d{1,2}:)?(\d{1,2}):(\d{2})[.,](\d{1,3})")

_detail_cache = {}     # vid -> (ts, aweme_detail)
_negative_cache = {}   # key -> (ts, None)：已知无字幕，避免重复发 detail 请求
_result_cache = _negative_cache   # 兼容旧引用
_fail_streak = 0
_circuit_until = 0.0


# ---------------- 解析 ----------------

def _ts(h, mi, s, ms):
    return (int(h[:-1]) if h else 0) * 3600 + int(mi) * 60 + int(s) \
        + int(ms.ljust(3, "0")[:3]) / 1000.0


def parse_srt_vtt(blob):
    """SRT / WebVTT -> [(start, end, text)]"""
    txt = blob.decode("utf-8", errors="replace").replace("\r\n", "\n")
    segs, cur = [], None
    for line in txt.split("\n"):
        m = _SRT_TS.search(line)
        if m:
            if cur and cur[2]:
                segs.append(cur)
            g = m.groups()
            cur = [_ts(g[0], g[1], g[2], g[3]),
                   _ts(g[4], g[5], g[6], g[7]), []]
        elif cur is not None:
            t = line.strip()
            if not t:
                if cur[2]:
                    segs.append(cur)
                cur = None
            elif not t.isdigit() and t != "WEBVTT":
                cur[2].append(t)
    if cur and cur[2]:
        segs.append(cur)
    return [(round(s, 2), round(e, 2), " ".join(ls).strip())
            for s, e, ls in segs if " ".join(ls).strip()]


def parse_caption_json(blob):
    """抖音自动字幕 JSON：{utterances:[{start_time,end_time,text}...]}（毫秒）"""
    try:
        j = json.loads(blob.decode("utf-8", errors="replace"))
    except Exception:
        return []
    utts = j.get("utterances") if isinstance(j, dict) else None
    out = []
    for u in (utts or []):
        txt = (u.get("text") or "").strip() if isinstance(u, dict) else ""
        if not txt:
            continue
        try:
            s = float(u.get("start_time") or 0) / 1000.0
            e = float(u.get("end_time") or 0) / 1000.0
        except (TypeError, ValueError):
            continue
        out.append((round(s, 2), round(e, 2), txt))
    return out


def _norm(segs):
    """过滤空文本、按起始时间排序、去掉相邻完全重复句（字幕轨常见）。"""
    clean, prev = [], None
    for s, e, t in sorted((x for x in segs if x and (x[2] or "").strip()),
                          key=lambda x: x[0]):
        t = t.strip()
        if t == prev:
            continue
        clean.append((float(s), float(e), t))
        prev = t
    return clean


def _http_get(url, timeout=12):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Referer": "https://www.douyin.com/"})
    # 抖音国内站直连，忽略环境代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return r.read()


def _url_of(v):
    """字幕 url 字段可能是字符串，也可能是 {url_list:[...]}。"""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        lst = v.get("url_list") or []
        return lst[0] if lst else ""
    return ""


def parse_detail(detail):
    """从 aweme_detail 提取官方软字幕（yt-dlp DouyinIE 同款三级来源）。

    ① interaction_stickers[].auto_video_caption_info.auto_captions[]
    ② video.cla_info.caption_infos[]
    ③ video.subtitleInfos[]  ← 比 douyin_music._native_captions 多的一级
    """
    if not isinstance(detail, dict):
        return []
    aw = detail.get("aweme_detail") if isinstance(
        detail.get("aweme_detail"), dict) else detail

    jobs = []  # (priority, kind, payload)
    for st in (aw.get("interaction_stickers") or []):
        ci = (st or {}).get("auto_video_caption_info") or {}
        for cap in (ci.get("auto_captions") or []):
            lang = (cap.get("LanguageCodeName") or cap.get("lang") or "").lower()
            pri = 0 if lang.startswith("zh") else 1
            utts = cap.get("utterances")
            if utts:
                jobs.append((pri, "json", json.dumps(
                    {"utterances": utts}).encode("utf-8")))
            u = _url_of(cap.get("url"))
            if u:
                jobs.append((pri, "auto", u))
    video = aw.get("video") or {}
    for cap in ((video.get("cla_info") or {}).get("caption_infos") or []):
        u = _url_of(cap.get("url"))
        if u:
            jobs.append((0, "srt", u))
    for cap in (video.get("subtitleInfos") or []):
        u = _url_of(cap.get("Url") or cap.get("url"))
        if u:
            jobs.append((1, "srt", u))

    for _pri, kind, payload in sorted(jobs, key=lambda x: x[0]):
        try:
            blob = payload if isinstance(payload, bytes) else _http_get(payload)
            if kind == "json":
                segs = parse_caption_json(blob)
            elif kind == "auto":
                segs = parse_caption_json(blob) or parse_srt_vtt(blob)
            else:
                segs = parse_srt_vtt(blob) or parse_caption_json(blob)
            segs = _norm(segs)
            if segs:
                return segs
        except Exception:
            continue
    return []


def parse_local(video_path):
    """yt-dlp --write-subs 落下的 sidecar 字幕。

    语言后缀不固定（.zh-Hans / .zh-CN / .zh / .en ...），按同 stem 通配扫描，
    只认字幕扩展名；视频本身（.mp4）不在白名单，不会被误读。
    """
    if not video_path:
        return []
    import glob
    stem = os.path.splitext(video_path)[0]
    cands = sorted(glob.glob(glob.escape(stem) + ".*"))
    # 无语言后缀的裸字幕优先（路径更短，多数是唯一字幕轨）
    cands.sort(key=lambda p: (len(p), p))
    for p in cands:
        ext = os.path.splitext(p)[1].lower()
        if ext not in (".srt", ".vtt", ".json"):
            continue
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "rb") as f:
                blob = f.read()
            segs = (parse_srt_vtt(blob) if ext in (".srt", ".vtt")
                    else parse_caption_json(blob))
            segs = _norm(segs)
            if segs:
                return segs
        except Exception:
            continue
    return []


# ---------------- detail 共享缓存（供 AI 解析复用，避免二次请求） ----------------

def cache_detail(vid, detail):
    if vid and isinstance(detail, dict):
        _detail_cache[str(vid)] = (time.time(), detail)


def take_detail(vid):
    row = _detail_cache.get(str(vid))
    return row[1] if row and time.time() - row[0] < CACHE_TTL else None


def _extract_vid(url):
    m = re.search(r"modal_id=(\d+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/(?:video|note|slides)/(\d+)", url or "")
    return m.group(1) if m else ""


def _fetch_detail(url, vid):
    """必要时发一次短超时 detail 请求；失败计入熔断，异常一律吞掉。"""
    global _fail_streak, _circuit_until
    if time.time() < _circuit_until:
        return None
    try:
        import douyin_auto as da
        aw = da.fetch_direct_url(url, verbose=False, return_full=True,
                                 wait_secs=10)
        if isinstance(aw, dict):
            cache_detail(vid, aw)
            _fail_streak = 0
            return aw
    except Exception:
        pass
    _fail_streak += 1
    if _fail_streak >= FAIL_LIMIT:
        _circuit_until = time.time() + COOLDOWN
    return None


def probe(url, video_path=None, detail=None):
    """探测软字幕。返回 (segments 或 None, 说明文字)。

    segments 非空即表示「有软字幕，可直接替代 whisper」；None 表示走原路径。
    """
    if not ENABLED:
        return None, "探测已关闭 · 语音转写"
    vid = _extract_vid(url)
    # 本地上传 url 为空时按文件名做缓存键，避免不同本地文件串用同一条缓存
    key = vid or ("local:" + os.path.basename(video_path or ""))
    try:
        # ① 调用方已持有 detail（下载兜底 / AI 解析）
        if detail:
            cache_detail(vid, detail)
            segs = parse_detail(detail)
            if segs:
                return segs, f"✅ 官方字幕 {len(segs)} 句"
        # ② sidecar 字幕文件（yt-dlp 产物，零请求）——当前磁盘状态最权威，
        #    必须优先于任何缓存：文件被删/换过就要立刻反映出来
        segs = parse_local(video_path)
        if segs:
            return segs, f"✅ 官方字幕 {len(segs)} 句（本地字幕轨）"
        # ③ 已知该条目无软字幕（此前 detail 成功但无字幕轨）→ 直接回落，
        #    不再重复发请求。注意「探测受限」不写缓存：冷却后可能仍能拿到
        neg = _result_cache.get(key)
        if neg and time.time() - neg[0] < CACHE_TTL:
            return None, "— 无软字幕 · 语音转写"
        aw = take_detail(vid)
        if aw:
            segs = parse_detail(aw)
            if segs:
                return segs, f"✅ 官方字幕 {len(segs)} 句"
            _result_cache[key] = (time.time(), None)
            return None, "— 无软字幕 · 语音转写"
        # ④ 最后才发一次短请求（仅抖音；失败静默回落）
        if "douyin.com" not in (url or ""):
            return None, "— 无软字幕 · 语音转写"
        aw = _fetch_detail(url, vid)
        if aw is None:
            return None, "⚠ 探测受限 · 语音转写"
        segs = parse_detail(aw)
        if segs:
            return segs, f"✅ 官方字幕 {len(segs)} 句"
        _result_cache[key] = (time.time(), None)
        return None, "— 无软字幕 · 语音转写"
    except Exception:
        return None, "⚠ 探测异常 · 语音转写"
