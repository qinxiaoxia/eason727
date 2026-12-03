"""
把 OSS 默认域名上的 HTML（会被强制下载）换成 Workbuddy 等可读快照链接。

同事接口约定：
  POST {base}/api/create?sharecode=xxx
  body: {"urls":["https://....aliyuncs.com/...html"]}
  返回: {"code":0,"items":[{"ok":true,"readable":"https://.../view?..."}]}
"""
from __future__ import annotations

import os
from typing import Dict, List, Optional
from urllib.parse import urljoin

import requests

_cache: Dict[str, str] = {}


def _cfg(name: str, default: str = "") -> str:
    env = (os.getenv(name) or "").strip()
    if env:
        return env
    try:
        import config as cfg

        return str(getattr(cfg, name, default) or default).strip()
    except ImportError:
        return (default or "").strip()


def preview_proxy_enabled() -> bool:
    flag = _cfg("SUMMARY_PREVIEW_ENABLED", "1").lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(_cfg("SUMMARY_PREVIEW_BASE_URL") and _cfg("SUMMARY_PREVIEW_SHARECODE"))


def _create_endpoint() -> str:
    base = _cfg("SUMMARY_PREVIEW_BASE_URL").rstrip("/") + "/"
    share = _cfg("SUMMARY_PREVIEW_SHARECODE")
    return urljoin(base, f"api/create?sharecode={share}")


def _normalize_oss_url_for_workbuddy(url: str) -> str:
    """
    Workbuddy 只认 *.aliyuncs.com。自定义域名 / 已是快照链则原样返回。
    """
    u = (url or "").strip()
    if not u:
        return ""
    low = u.lower()
    if "workbuddy" in low or "/view?" in low:
        return u
    if "aliyuncs.com" in low:
        return u
    # 自定义域名：尽量换成桶默认域名再创建快照
    try:
        from oss_utils import _cfg

        bucket = _cfg("OSS_BUCKET")
        endpoint = (
            _cfg("OSS_ENDPOINT")
            .replace("https://", "")
            .replace("http://", "")
            .rstrip("/")
        )
        public = (_cfg("OSS_PUBLIC_BASE_URL") or _cfg("TRANSLATE_VIEW_BASE_URL") or "").rstrip(
            "/"
        )
        if bucket and endpoint and public and u.startswith(public + "/"):
            key = u[len(public) + 1 :]
            return f"https://{bucket}.{endpoint}/{key}"
    except Exception:
        pass
    return u


def _call_create(urls: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not urls:
        return out
    r = requests.post(
        _create_endpoint(),
        json={"urls": urls},
        headers={"Content-Type": "application/json"},
        timeout=45,
    )
    if r.status_code >= 400:
        print(f"[摘要预览] HTTP {r.status_code}: {(r.text or '')[:160]}", flush=True)
        return out
    data = r.json()
    if not isinstance(data, dict):
        return out
    # 按返回 source 映射；同时按请求顺序兜底
    by_src = {}
    for item in data.get("items") or []:
        if not isinstance(item, dict) or not item.get("ok"):
            continue
        src = (item.get("source") or "").strip()
        readable = (item.get("readable") or "").strip()
        if src and readable:
            by_src[src] = readable
    for u in urls:
        readable = by_src.get(u) or ""
        if not readable:
            # 有的实现 source 用规范化后的 URL
            nu = _normalize_oss_url_for_workbuddy(u)
            readable = by_src.get(nu) or ""
        if readable:
            out[u] = readable
    return out


def to_readable_urls(oss_urls: List[str]) -> Dict[str, str]:
    """
    批量：{原 url: readable_url}。失败的条目不会出现在返回里。
    """
    urls = []
    out: Dict[str, str] = {}
    for u in oss_urls:
        u = (u or "").strip()
        if not u:
            continue
        if u in _cache:
            out[u] = _cache[u]
        else:
            urls.append(u)
    if not urls:
        return out
    if not preview_proxy_enabled():
        return out

    # 送 Workbuddy 用规范化 OSS 链；结果挂回调用方原始 key
    norm_list = []
    orig_of_norm: Dict[str, List[str]] = {}
    for u in urls:
        nu = _normalize_oss_url_for_workbuddy(u)
        norm_list.append(nu)
        orig_of_norm.setdefault(nu, []).append(u)

    try:
        # 分批，避免一次过多失败整锅空
        mapped_norm: Dict[str, str] = {}
        chunk = 10
        pending = list(dict.fromkeys(norm_list))
        for i in range(0, len(pending), chunk):
            part = pending[i : i + chunk]
            got = _call_create(part)
            mapped_norm.update(got)
            # 批次全空则逐条重试
            miss = [x for x in part if x not in got]
            for one in miss:
                got1 = _call_create([one])
                mapped_norm.update(got1)

        for nu, readable in mapped_norm.items():
            for orig in orig_of_norm.get(nu, [nu]):
                _cache[orig] = readable
                out[orig] = readable
    except Exception as e:
        print(f"[摘要预览] 调用失败: {e}", flush=True)
    return out


def to_readable_url(oss_url: str) -> str:
    """单条：成功返回快照链接，失败回退原 OSS URL。"""
    oss_url = (oss_url or "").strip()
    if not oss_url:
        return ""
    # 已是可读快照则不再二次创建
    low = oss_url.lower()
    if "workbuddy" in low or "/view?" in low or "/view/" in low:
        return oss_url
    if not preview_proxy_enabled():
        return oss_url
    mapped = to_readable_urls([oss_url])
    readable = mapped.get(oss_url) or ""
    if readable:
        print(f"[摘要预览] 已换成可读链接", flush=True)
        return readable
    print("[摘要预览] 未拿到可读链接，仍用 OSS 原链", flush=True)
    return oss_url
