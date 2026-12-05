#!/usr/bin/env python3
"""本地图片文字识别（Ollama 视觉模型，零 API 费用）。

用途：小红书等平台的图片型笔记（正文全在图里，desc 为空），
抓取后逐图 OCR 拼成文字段，让三步流水线的「要点解析」有文字可用。

────────────────────────────────────────────────────────────────────────
2026-11-08 全面实测后重写调用方式（同一张《全球资产与A股传导/关系图》）：

  模型                    端点     耗时    字数   判定
  qwen3-vl:8b（原默认）   generate  60s      0     空响应，100% 失败
  gemma4:e4b              generate   6s    822     有字，但「全环资产与A股参与/关系图」
  gemma3:4b               generate   4s    902     「预金金通」「美保实现利率」——乱码级
  qwen3.5-heretic-vl:9b   chat      22s   ~800     逐行照抄可用

结论：原默认模型在本机已彻底不可用，兜底的 gemma 只是"有字"但读错到无法使用，
所以过去这个 OCR 段实际一直是**空的或垃圾**（app.py 见空就静默跳过）。
三条修正：① 默认换 heretic；② 提示词改成强约束"只照抄不许分析"
（否则 heretic 会输出 3610 字的结构分析）；③ 补回退链，不再静默返回空串。
────────────────────────────────────────────────────────────────────────
"""

import base64
import json
import os
import urllib.request

OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
MODEL = os.environ.get("OCR_MODEL", "qwen3.5-heretic-vl:9b")
FALLBACKS = ["qwen3-vl:8b", "gemma3:4b"]

# 强约束版提示词。heretic 系面对"请转录"的软指令会自作主张改成结构分析，
# 必须显式列禁止项，否则一段 OCR 会变成 3000 字分析报告污染正文。
_PROMPT = (
    "只做一件事：把图中出现的文字逐行照抄下来。\n"
    "严禁：不要描述画面、不要解释含义、不要分析结构、不要加编号或小标题、不要评论。\n"
    "按图里从上到下、从左到右的顺序原样输出文字，图里没有文字就输出「无文字」。"
)

# 实测：temperature=0 会让 qwen3-vl 对部分图片陷入空响应（稳定复现），
# 低温但非零反而正常；空响应时再重试一次兜底偶发失败


def _one(path_b64: str, model: str, timeout: int, retries: int) -> str:
    for _ in range(retries + 1):
        try:
            # 统一走 chat 端点：实测 /api/generate 对 qwen3-vl 系退化更严重
            req = urllib.request.Request(
                OLLAMA.rstrip("/") + "/api/chat",
                data=json.dumps({
                    "model": model,
                    "stream": False,
                    "messages": [{"role": "user", "content": _PROMPT,
                                  "images": [path_b64]}],
                    "options": {"temperature": 0.2, "num_predict": 2048},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            t = ((d.get("message") or {}).get("content") or "").strip()
            if t:
                return t
        except Exception:
            pass
    return ""


def ocr_image(path: str, timeout: int = 300, retries: int = 1) -> str:
    """单图 OCR，返回识别文字（全部模型失败才返回空串）。"""
    try:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
    except Exception:
        return ""
    for model in [MODEL] + FALLBACKS:
        t = _one(b64, model, timeout, retries)
        if t:
            return t
    return ""


def ocr_images(paths, progress=None):
    """批量 OCR，返回与输入等长的文字列表（失败项为空串）。"""
    out = []
    for i, p in enumerate(paths, 1):
        if progress:
            try:
                progress(i, len(paths))
            except Exception:
                pass
        out.append(ocr_image(p) if p and os.path.isfile(p) else "")
    return out
