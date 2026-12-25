import concurrent.futures
import json
import re
import ssl
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlsplit, urlunsplit

TIMEOUT = 10
LIVE_TIMEOUT = 6
MAX_WORKERS = 10
LIVE_WORKERS = 20
HEADERS = {"User-Agent": "okhttp/3.15"}
SSL_CTX = ssl.create_default_context()
ROOT = Path(__file__).resolve().parent

LIST_KEYS = (
    "pinned_urls",
    "urls",
    "upstream_multi",
    "pinned_live_sources",
    "pinned_live_channels",
    "live_sources",
    "live_channels",
)
NAMED_URL_KEYS = ("pinned_urls", "urls")
LIVE_CHANNEL_KEYS = ("pinned_live_channels", "live_channels")
STRING_LIST_KEYS = ("upstream_multi", "pinned_live_sources", "live_sources")


def encode_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        encoded_host = f"[{host}]"
    else:
        encoded_host = host.encode("idna").decode("ascii") if host else ""

    auth = ""
    if parts.username is not None:
        auth = quote(parts.username, safe="")
        if parts.password is not None:
            auth += ":" + quote(parts.password, safe="")
        auth += "@"

    port = f":{parts.port}" if parts.port is not None else ""
    netloc = f"{auth}{encoded_host}{port}"
    path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    query = quote(parts.query, safe="=&/:@!$'()*+,;?-._~%")
    fragment = quote(parts.fragment, safe="/:@!$&'()*+,;=-._~%")
    return urlunsplit((parts.scheme, netloc, path, query, fragment))


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, encode_url(newurl))


OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=SSL_CTX),
    SafeRedirectHandler(),
)


def is_valid_url(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    return host not in ("", "example.com", "www.example.com")


def dedup_key(url: str) -> str:
    """按规范化后的地址去重，忽略查询参数顺序差异。"""
    parts = urlsplit(url.strip())
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    host = (parts.hostname or "").lower()
    netloc = host
    if parts.port is not None:
        netloc = f"{host}:{parts.port}"
    if parts.username is not None:
        auth = parts.username
        if parts.password is not None:
            auth += f":{parts.password}"
        netloc = f"{auth}@{netloc}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, query, ""))


def fetch_bytes(url: str, max_bytes: int = 256 * 1024, timeout: int = TIMEOUT) -> tuple[int, bytes, int]:
    start = time.monotonic()
    req = urllib.request.Request(encode_url(url), headers=HEADERS)
    with OPENER.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        data = resp.read(max_bytes)
    latency_ms = int((time.monotonic() - start) * 1000)
    return status, data, latency_ms


def parse_loose_json(raw: bytes):
    text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    return json.loads(text)


def looks_like_html(data: bytes) -> bool:
    head = data[:256].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html"))


def validate_config(cfg) -> dict:
    """校验 sources.json 结构，缺省字段补空列表。"""
    if not isinstance(cfg, dict):
        raise ValueError("sources.json 必须是 JSON 对象")

    normalized = dict(cfg)
    for key in LIST_KEYS:
        value = normalized.get(key, [])
        if not isinstance(value, list):
            raise ValueError(f"{key} 必须是数组")
        normalized[key] = value

    for key in NAMED_URL_KEYS:
        for index, item in enumerate(normalized[key]):
            if not isinstance(item, dict):
                raise ValueError(f"{key}[{index}] 必须是对象")
            if not str(item.get("url") or "").strip():
                raise ValueError(f"{key}[{index}] 缺少 url")

    for key in LIVE_CHANNEL_KEYS:
        for index, item in enumerate(normalized[key]):
            if not isinstance(item, dict):
                raise ValueError(f"{key}[{index}] 必须是对象")
            if not str(item.get("url") or "").strip():
                raise ValueError(f"{key}[{index}] 缺少 url")

    for key in STRING_LIST_KEYS:
        for index, item in enumerate(normalized[key]):
            if not isinstance(item, str):
                raise ValueError(f"{key}[{index}] 必须是字符串")

    return normalized


def write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def count_live_channels(path: Path) -> int:
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8", errors="ignore")
    if path.suffix == ".m3u":
        return text.count("#EXTINF:")
    count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and ",#genre#" not in stripped and "," in stripped:
            count += 1
    return count


def count_vod_urls(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    urls = data.get("urls") if isinstance(data, dict) else None
    return len(urls) if isinstance(urls, list) else 0


# ---------------- 1. 点播多仓逻辑 ----------------

def load_vod_sources(cfg: dict) -> tuple[list[dict], list[dict], list[dict]]:
    pinned_map: dict[str, dict] = {}
    for item in cfg.get("pinned_urls", []):
        url = (item.get("url") or "").strip()
        name = (item.get("name") or url).strip()
        if is_valid_url(url):
            pinned_map.setdefault(dedup_key(url), {"name": name, "url": url, "pinned": True})

    candidate_map: dict[str, dict] = {}
    errors: list[dict] = []
    for item in cfg.get("urls", []):
        url = (item.get("url") or "").strip()
        name = (item.get("name") or url).strip()
        key = dedup_key(url) if is_valid_url(url) else ""
        if key and key not in pinned_map:
            candidate_map.setdefault(key, {"name": name, "url": url, "pinned": False})

    for multi_url in cfg.get("upstream_multi", []):
        multi_url = (multi_url or "").strip()
        if not is_valid_url(multi_url):
            continue
        try:
            status, raw, _ = fetch_bytes(multi_url, max_bytes=1024 * 1024)
            if status != 200:
                raise RuntimeError(f"status={status}")
            data = parse_loose_json(raw)
            if not isinstance(data, dict):
                raise RuntimeError("上游多仓不是 JSON 对象")
            for item in data.get("urls", []):
                if not isinstance(item, dict):
                    continue
                url = (item.get("url") or "").strip()
                name = (item.get("name") or url).strip()
                key = dedup_key(url) if is_valid_url(url) else ""
                if key and key not in pinned_map:
                    candidate_map.setdefault(key, {"name": name, "url": url, "pinned": False})
        except Exception as e:
            errors.append({"name": multi_url, "url": multi_url, "reason": str(e)})
            print(f"[上游多仓失败] {multi_url} -> {e}")

    return list(pinned_map.values()), list(candidate_map.values()), errors


def check_vod(item: dict) -> dict:
    url = item["url"]
    try:
        status, data, latency = fetch_bytes(url)
        if status != 200 or len(data) <= 20 or looks_like_html(data):
            return {**item, "ok": False, "reason": f"status={status}, size={len(data)}, html={looks_like_html(data)}"}
        parsed = parse_loose_json(data)
        if not isinstance(parsed, (dict, list)):
            return {**item, "ok": False, "reason": "响应不是 JSON 对象或数组"}
        return {**item, "ok": True, "latency": latency}
    except Exception as e:
        return {**item, "ok": False, "reason": str(e)}


# ---------------- 2. 直播源逻辑 ----------------

def parse_m3u(text: str) -> list[dict]:
    channels = []
    meta = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            group_m = re.search(r'group-title="([^"]*)"', line)
            logo_m = re.search(r'tvg-logo="([^"]*)"', line)
            tvg_m = re.search(r'tvg-id="([^"]*)"', line)
            name = line.rsplit(",", 1)[-1].strip() if "," in line else "未命名"
            meta = {
                "group": (group_m.group(1).strip() if group_m and group_m.group(1).strip() else "默认分组"),
                "name": name or "未命名",
                "logo": logo_m.group(1).strip() if logo_m else "",
                "tvg_id": tvg_m.group(1).strip() if tvg_m else "",
            }
        elif not line.startswith("#") and is_valid_url(line):
            info = meta or {"group": "默认分组", "name": "未命名", "logo": "", "tvg_id": ""}
            channels.append({**info, "url": line})
            meta = None
    return channels


def parse_txt(text: str) -> list[dict]:
    channels = []
    current_group = "默认分组"
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ",#genre#" in line:
            current_group = line.split(",", 1)[0].strip() or "默认分组"
            continue
        if "," in line:
            name, urls_part = line.split(",", 1)
            name = name.strip() or "未命名"
            for u in urls_part.split("#"):
                u = u.strip()
                if is_valid_url(u):
                    channels.append({"group": current_group, "name": name, "logo": "", "tvg_id": "", "url": u})
    return channels


def fetch_live_list(src_url: str) -> list[dict]:
    status, raw, _ = fetch_bytes(src_url, max_bytes=5 * 1024 * 1024)
    if status != 200:
        raise RuntimeError(f"status={status}")
    if looks_like_html(raw):
        raise RuntimeError("直播列表返回了 HTML")
    text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
    channels = parse_m3u(text) if "#EXTM3U" in text[:200] or "#EXTINF:" in text else parse_txt(text)
    if not channels:
        raise RuntimeError("直播列表为空或无法解析")
    return channels


def _live_channel_record(ch: dict, pinned: bool) -> dict:
    return {
        "group": (ch.get("group") or "默认分组").strip(),
        "name": (ch.get("name") or "未命名").strip(),
        "logo": (ch.get("logo") or "").strip(),
        "tvg_id": (ch.get("tvg_id") or "").strip(),
        "url": (ch.get("url") or "").strip(),
        "pinned": pinned,
        "latency": -1 if pinned else 0,
    }


def load_live_sources(cfg: dict) -> tuple[list[dict], list[dict], list[dict]]:
    pinned_map: dict[str, dict] = {}
    errors: list[dict] = []

    for ch in cfg.get("pinned_live_channels", []):
        url = (ch.get("url") or "").strip()
        if is_valid_url(url):
            pinned_map.setdefault(dedup_key(url), _live_channel_record(ch, pinned=True))

    for src_url in cfg.get("pinned_live_sources", []):
        src_url = (src_url or "").strip()
        if not is_valid_url(src_url):
            continue
        try:
            for item in fetch_live_list(src_url):
                pinned_map.setdefault(dedup_key(item["url"]), {**item, "pinned": True, "latency": -1})
        except Exception as e:
            errors.append({"name": src_url, "url": src_url, "reason": str(e)})
            print(f"[免测直播源列表失败] {src_url} -> {e}")

    candidate_map: dict[str, dict] = {}

    for ch in cfg.get("live_channels", []):
        url = (ch.get("url") or "").strip()
        key = dedup_key(url) if is_valid_url(url) else ""
        if key and key not in pinned_map:
            candidate_map.setdefault(key, _live_channel_record(ch, pinned=False))

    for src_url in cfg.get("live_sources", []):
        src_url = (src_url or "").strip()
        if not is_valid_url(src_url):
            continue
        try:
            for item in fetch_live_list(src_url):
                key = dedup_key(item["url"])
                if key not in pinned_map:
                    candidate_map.setdefault(key, {**item, "pinned": False})
        except Exception as e:
            errors.append({"name": src_url, "url": src_url, "reason": str(e)})
            print(f"[待测直播源列表失败] {src_url} -> {e}")

    return list(pinned_map.values()), list(candidate_map.values()), errors


def check_live(ch: dict) -> dict:
    url = ch["url"]
    try:
        # 只读前 4KB，防止连续视频流（如 .ts / flv）卡死不结束
        status, data, latency = fetch_bytes(url, max_bytes=4096, timeout=LIVE_TIMEOUT)
        if status in (200, 206) and len(data) > 0 and not looks_like_html(data):
            return {**ch, "ok": True, "latency": latency}
        return {**ch, "ok": False, "reason": f"status={status}, size={len(data)}, html={looks_like_html(data)}"}
    except Exception as e:
        return {**ch, "ok": False, "reason": str(e)}


def write_live_files(out_dir: Path, final_live: list[dict]):
    groups: dict[str, list[dict]] = defaultdict(list)
    for ch in final_live:
        groups[ch["group"]].append(ch)

    m3u_lines = ['#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml"']
    txt_lines = []

    for group_name, items in groups.items():
        # 同频道内：免测（latency=-1）优先，其余按延迟从小到大排序
        items.sort(key=lambda x: (x["name"], x.get("latency", 0)))
        txt_lines.append(f"{group_name},#genre#")
        for ch in items:
            attrs = [f'group-title="{group_name}"']
            if ch.get("tvg_id"):
                attrs.insert(0, f'tvg-id="{ch["tvg_id"]}"')
            if ch.get("logo"):
                attrs.append(f'tvg-logo="{ch["logo"]}"')
            m3u_lines.append(f'#EXTINF:-1 {" ".join(attrs)},{ch["name"]}')
            m3u_lines.append(ch["url"])
            txt_lines.append(f'{ch["name"]},{ch["url"]}')
        txt_lines.append("")

    (out_dir / "live.m3u").write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")
    (out_dir / "live.txt").write_text("\n".join(txt_lines), encoding="utf-8")


def has_vod_inputs(cfg: dict) -> bool:
    return bool(cfg.get("pinned_urls") or cfg.get("urls") or cfg.get("upstream_multi"))


def has_live_inputs(cfg: dict) -> bool:
    return bool(
        cfg.get("pinned_live_sources")
        or cfg.get("pinned_live_channels")
        or cfg.get("live_sources")
        or cfg.get("live_channels")
    )


# ---------------- 主流程 ----------------

def main() -> int:
    out_dir = ROOT / "public"
    out_dir.mkdir(exist_ok=True)
    sources_path = ROOT / "sources.json"

    try:
        cfg = validate_config(json.loads(sources_path.read_text(encoding="utf-8")))
    except Exception as e:
        print(f"[配置错误] {e}")
        return 1

    # 1. 点播多仓（免测优先排在最前，其余测活后按延迟排序）
    vod_pinned, vod_candidates, vod_load_errors = load_vod_sources(cfg)
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        vod_results = list(pool.map(check_vod, vod_candidates))
    vod_alive = sorted((r for r in vod_results if r["ok"]), key=lambda x: x["latency"])
    vod_dead = [r for r in vod_results if not r["ok"]]
    vod_final = vod_pinned + vod_alive

    # 2. 直播源（免测保留 + 待测过滤）
    live_pinned, live_candidates, live_load_errors = load_live_sources(cfg)
    with concurrent.futures.ThreadPoolExecutor(max_workers=LIVE_WORKERS) as pool:
        live_results = list(pool.map(check_live, live_candidates))
    live_alive = [r for r in live_results if r["ok"]]
    live_dead = [r for r in live_results if not r["ok"]]
    live_final = live_pinned + live_alive

    tz_cn = timezone(timedelta(hours=8))
    report = {
        "updated_at": datetime.now(tz_cn).strftime("%Y-%m-%d %H:%M:%S"),
        "ok": True,
        "errors": vod_load_errors + live_load_errors,
        "vod": {
            "pinned": len(vod_pinned),
            "checked_total": len(vod_results),
            "checked_alive": len(vod_alive),
            "checked_dead": len(vod_dead),
            "dead_list": [{"name": r["name"], "url": r["url"], "reason": r["reason"]} for r in vod_dead],
        },
        "live": {
            "pinned": len(live_pinned),
            "checked_total": len(live_results),
            "checked_alive": len(live_alive),
            "checked_dead": len(live_dead),
            "dead_list": [{"name": r["name"], "url": r["url"], "reason": r["reason"]} for r in live_dead],
        },
    }

    # 列表拉取失败时保留上一份成品，避免定时任务把订阅清空
    if vod_load_errors or live_load_errors:
        report["ok"] = False
        write_json(out_dir / "report.json", report)
        print("拉取上游列表失败，已保留上一份点播/直播成品")
        return 1

    previous_vod = count_vod_urls(out_dir / "dc.json")
    previous_live = count_live_channels(out_dir / "live.m3u")
    if has_vod_inputs(cfg) and previous_vod > 0 and not vod_final:
        report["ok"] = False
        report["errors"].append({"name": "vod", "url": "", "reason": "本次点播结果为空，已保留上一份 dc.json"})
        write_json(out_dir / "report.json", report)
        print("本次点播结果为空，已保留上一份 dc.json")
        return 1
    if has_live_inputs(cfg) and previous_live > 0 and not live_final:
        report["ok"] = False
        report["errors"].append({"name": "live", "url": "", "reason": "本次直播结果为空，已保留上一份直播成品"})
        write_json(out_dir / "report.json", report)
        print("本次直播结果为空，已保留上一份直播成品")
        return 1

    write_json(
        out_dir / "dc.json",
        {"urls": [{"name": r["name"], "url": r["url"]} for r in vod_final]},
    )
    write_live_files(out_dir, live_final)
    write_json(out_dir / "report.json", report)

    print(f"点播仓：免测保留 {len(vod_pinned)}，待测 {len(vod_results)}（可用 {len(vod_alive)}，失效 {len(vod_dead)}）")
    print(f"直播台：免测保留 {len(live_pinned)}，待测 {len(live_results)}（可用 {len(live_alive)}，失效 {len(live_dead)}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
