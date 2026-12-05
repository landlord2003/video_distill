#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号批量采集（对接 ltaoo/wx_channels_download 的 mp/ 接口）

解决：本工具原来只能一篇篇贴公众号文章链接，无法"贴一个号就批量拉历史文章"。

链路（据 docs/public/openapi/mp/）：
  1) GET /api/mp/list?keyword=<biz 或昵称>   查**本地已收录**的公众号
  2) GET /api/mp/msg_list?biz=<biz>&offset=N 历史推送列表（general_msg_list 是嵌套 JSON 字符串）
  3) 展开 is_multi 的多图文推送 → 扁平文章清单 → 交给本工具文章管线逐条抓正文

**硬前提（必须写进 UI 提示）**：
- ltaoo 配置里要 `mp: enabled: true`，否则 mp 接口不可用；
- 公众号必须先在微信里打开过它的任意一篇文章（ltaoo 借此收录 biz 与凭证），
  未收录的号在 `mp/list` 里查不到；文章页要保持在打开状态维持 socket。

**已知坑**：
- `general_msg_list` 是字符串化的 JSON，必须二次 loads；个别版本直接给 dict，两种都兼容；
- URL 带 `#wechat_redirect` 片段，必须去掉；`http://` 统一升级为 `https://`（保留 chksm/sn 参数）；
- 一条推送可能含多篇（is_multi=1 + multi_app_msg_item_list），要展开，否则漏文章。

用法：
  python wechat_mp.py --probe                     # 探测服务与收录情况
  python wechat_mp.py "关键词或biz" 10             # 拉 10 篇
"""
import json
import os
import re
import sys
from datetime import datetime

import channels_ingest as ci
from channels_ingest import ChannelsError

_BIZ_IN_URL = re.compile(r"[?&]__biz=([A-Za-z0-9+/=_\-]+)")
_BIZ_LIKE = re.compile(r"^[A-Za-z0-9+/=_\-]{8,}$")
HARD_LIMIT = 1000        # 单次最多展开的文章数（防翻页失控）
MAX_REQ = 80             # 最多请求次数


def _clean_url(u):
    u = (u or "").strip().split("#")[0]
    if u.startswith("http://mp.weixin.qq.com"):
        u = "https://mp.weixin.qq.com" + u[len("http://mp.weixin.qq.com"):]
    elif u.startswith("//"):
        u = "https:" + u
    return u


def _clean_title(t):
    return re.sub(r"\s+", " ", str(t or "")).strip()


def _date_of(ts):
    try:
        n = int(ts)
        if n > 10 ** 12:
            n //= 1000
        return datetime.fromtimestamp(n).strftime("%Y-%m-%d")
    except Exception:
        return ""


def biz_of(text):
    """从主页链接 / 任意文章链接 / 纯 biz 中提取 __biz。取不到返回 ''。"""
    s = (text or "").strip()
    if not s:
        return ""
    m = _BIZ_IN_URL.search(s)
    if m:
        return m.group(1)
    if _BIZ_LIKE.match(s) and "=" in s:      # 形如 Mzg2ODQ1OTExOA==
        return s
    return ""


def find_accounts(keyword, page_size=50):
    """在**本地已收录**列表里按 biz / 昵称查公众号。"""
    j = ci._request("GET", "/api/mp/list", timeout=30,
                    params={"keyword": keyword, "page_size": page_size, "page": 1})
    return ((j.get("data") or {}).get("list") or [])


def _pick_account(account):
    """输入 → 唯一命中的账号 dict；无法唯一确定时抛带候选的错误。"""
    s = (account or "").strip()
    if not s:
        raise ChannelsError("请输入公众号名称、主页链接、或任意一篇文章链接")
    biz = biz_of(s)
    key = biz or s
    rows = find_accounts(key)
    if not rows and biz:
        rows = find_accounts(s)
    if not rows and not biz:
        # 关键词没命中，再按昵称模糊试一次（接口本身已支持 keyword，防御性兜底）
        rows = find_accounts(s)
    if not rows:
        raise ChannelsError(
            f"本地未收录「{s}」。ltaoo 只认它**已经收录**的公众号："
            "请先在微信里打开该公众号的任意一篇文章（保持页面打开），"
            "让 ltaoo 收录后重试；同时确认 ltaoo 配置里 mp.enabled=true。")
    # 精确 biz 命中优先，其次昵称完全相等
    if biz:
        for r in rows:
            if (r.get("biz") or "") == biz:
                return r
    exact = [r for r in rows if (r.get("nickname") or "").strip() == s]
    if len(exact) == 1:
        return exact[0]
    if len(rows) == 1:
        return rows[0]
    names = "、".join((r.get("nickname") or r.get("biz") or "?") for r in rows[:12])
    raise ChannelsError(f"「{s}」匹配到 {len(rows)} 个公众号（{names}），请改用完整昵称或 biz 精确指定")


def _expand(msg):
    """单条推送 → 文章列表（展开多图文）。"""
    app = (msg or {}).get("app_msg_ext_info") or {}
    comm = (msg or {}).get("comm_msg_info") or {}
    base_url = _clean_url(app.get("content_url") or "")
    base_date = _date_of(comm.get("datetime"))
    out = []
    if base_url:
        out.append({
            "url": base_url,
            "title": _clean_title(app.get("title")) or "(无标题)",
            "date": base_date,
            "digest": _clean_title(app.get("digest")),
            "author": _clean_title(app.get("author")),
            "cover": app.get("cover") or "",
            "id": str(comm.get("id") or ""),
        })
    for sub in (app.get("multi_app_msg_item_list") or []):
        u = _clean_url(sub.get("content_url") or "")
        if not u:
            continue
        out.append({
            "url": u,
            "title": _clean_title(sub.get("title")) or "(无标题)",
            "date": base_date,
            "digest": _clean_title(sub.get("digest")),
            "author": _clean_title(sub.get("author")),
            "cover": sub.get("cover") or "",
            "id": str(comm.get("id") or ""),
        })
    return out


def _parse_spec(spec):
    """'50' / '0'(全部) / '1-20' / '20-70' / '70-'(到末尾) → (max_count, offset)。"""
    s = re.sub(r"\s+", "", str(spec or ""))
    if not s:
        return 0, 0
    if "-" in s:
        a, b = (s.split("-", 1) + [""])[:2]
        offset = int(a) - 1 if a.isdigit() and int(a) > 0 else 0
        if b.isdigit():
            return max(0, int(b) - offset), offset
        return 0, offset
    return (int(s) if s.isdigit() else 0), 0


def list_articles(biz, max_count=0, offset=0):
    """按 biz 翻页拉历史文章（已展开多图文、去重、按 [offset:] 切）。"""
    arts, seen = [], set()
    off, req = 0, 0
    while True:
        j = ci._request("GET", "/api/mp/msg_list", timeout=45,
                        params={"biz": biz, "offset": off})
        d = j.get("data") or {}
        gml = d.get("general_msg_list") or ""
        if isinstance(gml, str):
            try:
                gml = json.loads(gml)
            except Exception:
                gml = {}
        msgs = (gml or {}).get("list") or []
        if not msgs:
            break
        for msg in msgs:
            for a in _expand(msg):
                if a["url"] in seen:
                    continue
                seen.add(a["url"])
                arts.append(a)
        req += 1
        step = int(d.get("msg_count") or len(msgs))
        off += step if step > 0 else len(msgs)
        if int(max_count or 0) > 0 and len(arts) >= offset + max_count:
            break
        if not int(d.get("can_msg_continue") or 0):
            break
        if len(arts) >= HARD_LIMIT or req >= MAX_REQ:
            break
    if offset:
        arts = arts[offset:]
    if max_count and int(max_count) > 0:
        arts = arts[:int(max_count)]
    return arts


def collect(account, count_spec="0"):
    """对外统一入口：输入（昵称/主页链接/文章链接/biz）+ 数量 → 文章清单。"""
    if not ci.available():
        raise ChannelsError(
            f"未检测到 ltaoo 服务（{ci.BASE}）。请先运行 wx_video_download server，"
            "并在配置里开启 mp.enabled=true。")
    acc = _pick_account(account)
    biz = (acc.get("biz") or "").strip()
    if not biz:
        raise ChannelsError("该公众号记录缺少 biz，无法拉取历史文章")
    max_count, offset = _parse_spec(count_spec)
    arts = list_articles(biz, max_count, offset)
    if not arts:
        raise ChannelsError(
            "未拉到文章：可能是该号凭证已失效。请打开该公众号任意一篇文章后重试，"
            "或在 ltaoo 里刷新该账号凭证（refresh_uri）。")
    return {
        "account": acc.get("nickname") or biz,
        "biz": biz,
        "avatar": acc.get("avatar_url") or "",
        "articles": arts,
        "count": len(arts),
    }


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a]
    if not args or args[0] == "--probe":
        print("service:", ci.BASE, "=>", "ONLINE" if ci.available() else "OFFLINE")
        if ci.available():
            try:
                rows = find_accounts("", page_size=5)
                print("本地已收录:", len(rows), "个（前 5）")
                for r in rows[:5]:
                    print("  -", r.get("nickname"), r.get("biz"))
            except ChannelsError as e:
                print("ERROR:", e)
        sys.exit(0 if ci.available() else 2)
    try:
        out = collect(args[0], args[1] if len(args) > 1 else "0")
        print("account:", out["account"], "| count:", out["count"])
        for a in out["articles"][:10]:
            print(" ", a["date"], "|", a["title"][:40], "|", a["url"][:60])
    except ChannelsError as e:
        print("ERROR:", e)
        sys.exit(1)
