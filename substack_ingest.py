#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Substack 文章采集 → Markdown。

- 国内不可直连，复用 twitter_ingest 的代理链（proxy.txt > 环境变量 > 直连）。
- Substack 的 ?format=json 已失效，直接从 SSR HTML 的 div.available-content 提取正文。
- 图片先本地化到 <vault>/images/substack/，笔记内写相对路径（Obsidian 与记录中心都能显示）。
"""
import os
import re
import sys
import hashlib
import urllib.request
from html import unescape

from bs4 import BeautifulSoup, NavigableString, Tag

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 正文里 Substack 注入的锚点按钮/分享控件，一律剔除
_SKIP_CLS = ("pencraft", "header-anchor", "iconbutton", "subscribe", "share",
             "comment", "footer", "navigation", "post-type")
_SKIP_TAG = {"script", "style", "svg", "button", "form", "nav", "footer",
             "noscript", "iframe", "header", "aside"}


def is_substack(url: str) -> bool:
    u = (url or "").strip().lower()
    m = re.match(r"https?://([^/?#]+)", u)
    if not m:
        return False
    host = m.group(1).split(":")[0]
    return host == "substack.com" or host.endswith(".substack.com")


def _proxy_candidates():
    """与 twitter_ingest 一致：项目 proxy.txt > 环境变量 > 直连。"""
    cands = []
    pf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy.txt")
    try:
        with open(pf, "r", encoding="utf-8") as f:
            line = (f.read().strip().splitlines() or [""])[0].strip()
        if line:
            cands.append(line)
    except OSError:
        pass
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        v = (os.environ.get(k) or "").strip()
        if v and v not in cands:
            cands.append(v)
    cands.append("")
    return cands


def _get(url, timeout=30):
    h = {"User-Agent": UA,
         "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
         "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    errs = []
    for p in _proxy_candidates():
        req = urllib.request.Request(url, headers=h)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": p, "https": p} if p else {}))
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            errs.append("%s:%s" % (p or "direct", type(e).__name__))
    raise RuntimeError("Substack 网络不可达（" + "; ".join(errs) + "）")


def _skip(node) -> bool:
    if not isinstance(node, Tag):
        return False
    name = (node.name or "").lower()
    # 标题自身 class 常含 header-anchor-post（Substack 给锚点按钮用的），
    # 不能因控件类名把整个标题吞掉；标题内部的按钮 div 仍会被过滤。
    if re.fullmatch(r"h[1-6]", name):
        return False
    if name in _SKIP_TAG:
        return True
    cls = " ".join(node.get("class") or []).lower()
    return any(k in cls for k in _SKIP_CLS)


def _inline(node) -> str:
    """行内内容 → Markdown，跳过控件节点。"""
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag) or _skip(node):
        return ""
    parts = []
    for c in node.children:
        if isinstance(c, NavigableString):
            parts.append(str(c))
        elif isinstance(c, Tag):
            if _skip(c):
                continue
            parts.append(_md(c))
    return unescape("".join(parts)).strip()


def _md(node) -> str:
    """DOM 节点 → Markdown（块级 + 行内）。"""
    if isinstance(node, NavigableString):
        return re.sub(r"[ \t\r\f\v]+", " ", str(node))
    if not isinstance(node, Tag) or _skip(node):
        return ""
    name = (node.name or "").lower()
    if re.fullmatch(r"h[1-6]", name):
        t = _inline(node)
        return "\n\n%s %s\n\n" % ("#" * int(name[1]), t) if t else ""
    if name == "p":
        t = _inline(node)
        return "\n\n%s\n\n" % t if t else ""
    if name == "blockquote":
        inner = "".join(_md(c) for c in node.children).strip()
        lines = [x.strip() for x in inner.split("\n") if x.strip()]
        return "\n\n%s\n\n" % "\n".join("> " + x for x in lines) if lines else ""
    if name in ("ul", "ol"):
        ordered = name == "ol"
        items = []
        for li in node.find_all("li", recursive=False):
            t = _inline(li)
            if t:
                items.append(("%d. " % len(items) if ordered else "- ") + t)
        return "\n\n%s\n\n" % "\n".join(items) if items else ""
    if name == "pre":
        t = unescape(node.get_text()).strip()
        return "\n\n```\n%s\n```\n\n" % t if t else ""
    if name == "img":
        src = (node.get("data-src") or node.get("src") or "").strip()
        if not src or src.startswith("data:") or "1x1" in src:
            return ""
        alt = (node.get("alt") or "").strip()
        return "\n\n![%s](%s)\n\n" % (alt, src)
    if name == "figure":
        parts = "".join(_md(c) for c in node.children)
        cap = node.find("figcaption")
        if cap and not _skip(cap):
            t = _inline(cap)
            if t:
                parts += "\n\n*" + t + "*\n\n"
        return parts
    if name == "br":
        return "\n"
    if name == "hr":
        return "\n\n---\n\n"
    if name == "a":
        href = (node.get("href") or "").strip()
        t = _inline(node)
        if not t:
            return ""
        return "[%s](%s)" % (t, href) if href else t
    if name in ("strong", "b"):
        t = _inline(node)
        return "**%s**" % t if t else ""
    if name in ("em", "i"):
        t = _inline(node)
        return "*%s*" % t if t else ""
    if name == "code":
        t = node.get_text().strip()
        return "`%s`" % t if t else ""
    return "".join(_md(c) for c in node.children)


def _localize_images(md, img_dir):
    """下载 Substack 图片到 img_dir，替换 md 引用为相对路径。返回 (md, 张数)。"""
    if not md or not img_dir:
        return md, 0
    try:
        os.makedirs(img_dir, exist_ok=True)
    except OSError:
        return md, 0
    base = os.path.dirname(os.path.dirname(img_dir))  # <vault> 根
    n = 0

    def _dl(m):
        nonlocal n
        alt, url = m.group(1), m.group(2)
        if not url.startswith("http") or "substack" not in url and "substackcdn" not in url:
            return m.group(0)
        try:
            data = _get(url, timeout=40)
            if len(data) < 1000:
                return m.group(0)
            if data[:8].startswith(b"\x89PNG"):
                ext = ".png"
            elif data[:3] == b"GIF":
                ext = ".gif"
            elif data[8:12] == b"WEBP":
                ext = ".webp"
            else:
                ext = ".jpg"
            name = "substack-" + hashlib.md5(url.encode("utf-8")).hexdigest()[:16] + ext
            dest = os.path.join(img_dir, name)
            if not os.path.exists(dest):
                with open(dest, "wb") as f:
                    f.write(data)
            n += 1
            return "![%s](%s)" % (alt, os.path.relpath(dest, base).replace("\\", "/"))
        except Exception:
            return m.group(0)

    return re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _dl, md), n


def _meta(soup, attr, value):
    tag = soup.find("meta", attrs={attr: value})
    return (tag.get("content") or "").strip() if tag else ""


def _clean_url(url):
    """去掉 utm/r 等跟踪参数，避免同一篇反复入库。"""
    p = url.split("?", 1)[0].split("#", 1)[0]
    return p


def ingest(url: str, img_dir: str = None) -> dict:
    url = (url or "").strip()
    if not is_substack(url):
        raise RuntimeError("Substack 适配仅支持 *.substack.com/p/<slug> 文章链接")
    clean = _clean_url(url)
    html = _get(url, timeout=45).decode("utf-8", "replace")
    soup = BeautifulSoup(html, "lxml")
    title = (_meta(soup, "property", "og:title")
             or _meta(soup, "name", "twitter:title")
             or (soup.title.get_text(strip=True) if soup.title else "")
             or "Substack 文章")
    subtitle = (_meta(soup, "property", "og:description")
                or _meta(soup, "name", "description"))
    author = (_meta(soup, "name", "author")
              or _meta(soup, "property", "article:author")
              or "")
    if not author:
        a = soup.select_one("a.author") or soup.select_one(".author-name")
        author = a.get_text(strip=True) if a else ""
    date = (_meta(soup, "property", "article:published_time")
            or _meta(soup, "name", "pubdate"))
    if not date:
        t = soup.select_one("time")
        date = (t.get("datetime") or t.get_text(strip=True)) if t else ""

    body = (soup.select_one("div.available-content div.body.markup")
            or soup.select_one("div.available-content")
            or soup.select_one("div.dt-post-body")
            or soup.find("article"))
    if body is None:
        raise RuntimeError("未找到 Substack 正文（div.available-content），可能是付费墙或页面结构变化")
    md = re.sub(r"\n{3,}", "\n\n", _md(body)).strip()
    if len(md) < 80:
        raise RuntimeError("Substack 正文过短（%d 字），可能被付费墙拦截" % len(md))

    n_img = 0
    if img_dir:
        md, n_img = _localize_images(md, img_dir)
    head = ["# " + re.sub(r"\s+", " ", title).strip(), ""]
    sub = []
    if author:
        sub.append("作者：" + author)
    if date:
        sub.append("发布：" + date[:10])
    if subtitle:
        sub.append("副标题：" + re.sub(r"\s+", " ", subtitle).strip()[:200])
    sub.append("链接：" + clean)
    head.append(" | ".join(sub))
    head += ["", md]
    if n_img:
        head += ["", "> 图片已本地化 %d 张" % n_img]
    return {"platform": "substack", "title": re.sub(r"\s+", " ", title).strip(),
            "md": "\n".join(head), "author": author, "url": clean,
            "images": n_img}


if __name__ == "__main__":
    import sys
    out = ingest(sys.argv[1], img_dir=sys.argv[2] if len(sys.argv) > 2 else None)
    print("title:", out["title"])
    print("md len:", len(out["md"]), "| images:", out["images"])
    print("--- head ---")
    print(out["md"][:600])
