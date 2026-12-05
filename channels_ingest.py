#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信视频号采集适配层（对接 ltaoo/wx_channels_download 本地服务）

设计要点（勿改）：
- 只做"分享链接 → 本地 mp4"这一跳，转写/蒸馏仍走本工具原视频管线；
- ltaoo 服务默认 http://127.0.0.1:2022，可用环境变量 WXCD_BASE 覆盖；
- **纯本地服务，必须绕开系统代理**（企业内网/外网代理会把 127.0.0.1 也带走）；
- 字段全容错：ltaoo 周更、字段易漂移，任何一层取不到就抛出带可操作提示的
  ChannelsError，由上层转成记录里的 error，绝不静默返回半成品；
- 硬前提：feed/profile 需要"已打开的视频号页面"维持 socket，未就绪时服务端返回
  code=400 "请先初始化客户端 socket 连接"，这里翻译成用户能照做的中文。

接口链路（据 docs/public/openapi）：
  1) GET  /api/channels/feed/profile?url=<分享链接>   → object.id(objectId) + 文案 + 账号
  2) POST /api/v1/download_task/create                → platform=wxchannels, content={id:objectId}
  3) GET  /api/v1/download_task/detail?id=<task_id>   → data.files[].status="finished" + local_path

用法：
  python channels_ingest.py <分享链接>            # 解析 + 下载到 _channels_out/
  python channels_ingest.py --probe               # 探测本地服务是否在线
"""
import os
import re
import socket
import sys
import time
from urllib.parse import quote, urlparse

import requests

BASE = (os.environ.get("WXCD_BASE") or "http://127.0.0.1:2022").rstrip("/")
DEFAULT_TIMEOUT = int(os.environ.get("WXCD_TIMEOUT") or 900)   # 单条下载最长等待秒
POLL_INTERVAL = float(os.environ.get("WXCD_POLL") or 2.0)

# 分享链接 / 页面链接特征（视频号，非公众号图文）
_SHARE_RE = re.compile(
    r"(weixin\.qq\.com/sph/|channels\.weixin\.qq\.com|finder-preview/pages/sph)", re.I)


class ChannelsError(RuntimeError):
    """视频号采集失败（消息已面向用户，可直接入记录 error 字段）。"""


# ---------------------------------------------------------------- 基础请求
def _session():
    s = requests.Session()
    s.trust_env = False          # 关键：不吃 HTTP_PROXY 等环境代理
    s.proxies = {"http": None, "https": None}
    return s


def _friendly(msg, code=None):
    """把服务端原始错误翻译成可操作提示。"""
    raw = str(msg or "")
    if "socket" in raw.lower() or "初始化" in raw:
        return ("视频号客户端未就绪：请先在本机打开任一视频号页面"
                "（微信 → 发现 → 视频号 → 随便点开一个视频），保持页面打开后重试；"
                "若已打开，刷新该页面一次。")
    if code == 400 and not raw:
        return "ltaoo 服务返回 400：参数未被接受（可能是链接格式或字段版本变化）"
    return raw or f"ltaoo 服务返回异常（code={code}）"


def available(timeout=1.5):
    """本地 ltaoo 服务是否在监听（TCP 探测，零副作用）。"""
    p = urlparse(BASE)
    host = p.hostname or "127.0.0.1"
    port = p.port or 2022
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _request(method, path, timeout=30, **kw):
    url = BASE + path
    try:
        r = _session().request(method, url, timeout=timeout, **kw)
    except requests.exceptions.ConnectionError:
        raise ChannelsError(
            f"未检测到 ltaoo 视频号服务（{BASE}）。请先启动："
            f"wx_video_download server  （默认监听 2022 端口）")
    except requests.exceptions.Timeout:
        raise ChannelsError(f"ltaoo 服务响应超时（{path}）")
    try:
        j = r.json()
    except Exception:
        raise ChannelsError(f"ltaoo 返回非 JSON（HTTP {r.status_code}）：{str(r.text)[:120]}")
    if isinstance(j, dict) and j.get("code") not in (0, None):
        raise ChannelsError(_friendly(j.get("msg"), j.get("code")))
    return j


# ---------------------------------------------------------------- 1) 解析
def resolve(share_url):
    """分享链接 → 视频信息。

    返回 {oid, title, author, cover, video_url, decode_key, duration, createtime}
    任一关键字段（oid）缺失即视为失败。
    """
    u = (share_url or "").strip()
    if not u:
        raise ChannelsError("链接为空")
    j = _request("GET", "/api/channels/feed/profile", timeout=45,
                 params={"url": u})
    d = (j.get("data") or {})
    inner = d.get("data") or {}
    obj = inner.get("object") or {}
    oid = str(obj.get("id") or obj.get("objectId") or "").strip()
    if not oid:
        raise ChannelsError("解析失败：未取到视频 objectId（链接可能已失效、或该链接不是视频号内容）")

    desc = obj.get("objectDesc") or {}
    media_list = desc.get("media") or []
    media = media_list[0] if media_list else {}
    contact = obj.get("contact") or {}
    duration = media.get("videoPlayLen") or 0
    if not duration:
        specs = media.get("spec") or []
        if specs and specs[0].get("durationMs"):
            duration = int(specs[0]["durationMs"]) / 1000.0

    return {
        "oid": oid,
        "title": (desc.get("description") or "").strip(),
        "author": (contact.get("nickname") or "").strip(),
        "cover": media.get("coverUrl") or "",
        "video_url": media.get("url") or "",
        "decode_key": str(media.get("decodeKey") or ""),
        "duration": float(duration or 0),
        "createtime": obj.get("createtime") or 0,
    }


# ---------------------------------------------------------------- 2) 建任务
def _clean_filename(name, fallback="channels"):
    """文件名清洗（项目红线）：压空白 → 去非法字符 → 去空格 → strip(' .')。"""
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "", s)
    s = s.replace(" ", "")
    s = s.strip(" .")
    return (s[:80] or fallback)


def _create_task(info, out_dir):
    body = {
        "objects": [{
            "platform": "wxchannels",
            "content": {"id": info["oid"]},
            "download_dir": os.path.abspath(out_dir),
            "filename": _clean_filename(info.get("title"), "channels_" + info["oid"]),
            "auto_start": True,
            "config": {
                "existing_action": "duplicate",   # 同一条重复抓时保留新文件，避免静默空手
                "download_cover": False,
            },
        }]
    }
    j = _request("POST", "/api/v1/download_task/create", timeout=60, json=body)
    tasks = ((j.get("data") or {}).get("tasks") or [])
    if not tasks:
        raise ChannelsError("创建下载任务失败：服务端未返回 tasks")
    t0 = tasks[0] or {}
    if t0.get("code") not in (0, None):
        raise ChannelsError(_friendly(t0.get("msg"), t0.get("code")))
    inner = t0.get("data") or {}
    tid = inner.get("id") or inner.get("task_id")
    if not tid:
        raise ChannelsError("创建下载任务失败：未取到 task id")
    return int(tid)


# ---------------------------------------------------------------- 3) 等完成
def _scan_files(detail):
    """从 detail 里挑出已完成的视频文件本地路径。"""
    files = detail.get("files") or []
    for f in files:
        if not isinstance(f, dict):
            continue
        st = str(f.get("status") or "").lower()
        lp = f.get("local_path") or f.get("file_path") or ""
        if st == "finished" and lp and f.get("exists", True):
            ftype = str(f.get("file_type") or f.get("kind") or "").lower()
            if "image" in ftype or ftype.endswith((".jpg", ".jpeg", ".png")):
                continue        # 封面图不算视频
            if re.search(r"\.(mp4|mov|m4v|ts|flv|mkv)$", lp, re.I) or "video" in ftype:
                return lp
    return ""


def _wait_task(task_id, timeout):
    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        j = _request("GET", "/api/v1/download_task/detail", timeout=30,
                     params={"id": task_id})
        d = j.get("data") or {}
        last_err = str(d.get("error") or "").strip() or last_err
        got = _scan_files(d)
        if got:
            return got
        st = d.get("status")
        # 状态语义以 files[].status 为准；task 侧用 error 字段判死
        if last_err and d.get("progress") in (0, None) and not (d.get("files") or []):
            raise ChannelsError(f"下载任务失败：{last_err}")
        time.sleep(POLL_INTERVAL)
    raise ChannelsError(
        f"下载超时（>{timeout} 秒，task={task_id}）"
        + (f"：{last_err}" if last_err else "；视频较大时可调大 WXCD_TIMEOUT"))


# ---------------------------------------------------------------- 对外
def download(share_url, out_dir):
    """分享链接 → 本地 mp4 绝对路径。"""
    if not available():
        raise ChannelsError(
            f"未检测到 ltaoo 视频号服务（{BASE}）。启用步骤："
            "① 运行 wx_video_download server；② 保持微信视频号页面打开；再重试。")
    info = resolve(share_url)
    os.makedirs(out_dir, exist_ok=True)
    task_id = _create_task(info, out_dir)
    return _wait_task(task_id, DEFAULT_TIMEOUT)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a]
    if not args or args[0] == "--probe":
        print("ltaoo service:", BASE, "=>", "ONLINE" if available() else "OFFLINE")
        sys.exit(0 if available() else 2)
    try:
        info = resolve(args[0])
        print("oid      :", info["oid"])
        print("title    :", info["title"][:80])
        print("author   :", info["author"])
        print("duration :", info["duration"], "s")
        print("decodeKey:", info["decode_key"][:20] or "-")
        out = download(args[0], os.path.join(os.path.dirname(__file__), "_channels_out"))
        print("saved    :", out, os.path.getsize(out), "bytes")
    except ChannelsError as e:
        print("ERROR:", e)
        sys.exit(1)
