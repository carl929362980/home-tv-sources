import concurrent.futures
import json
import re
import ssl
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

TIMEOUT = 10
LIVE_TIMEOUT = 6
MAX_WORKERS = 10
LIVE_WORKERS = 20
HEADERS = {"User-Agent": "okhttp/3.15"}
SSL_CTX = ssl._create_unverified_context()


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
    query = quote(parts.query, safe="=&/:@!$'*+,;?-._~%")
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
    # strict=False 容忍字符串内的原始控制字符（部分国内配置含未转义换行）
    return json.loads(text, strict=False)


def classify_config(raw: bytes) -> tuple[str, dict] | None:
    """识别点播配置类型：multi=多仓（含 urls 列表），single=单仓（含 sites 列表）。"""
    try:
        data = parse_loose_json(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    urls = data.get("urls")
    if isinstance(urls, list) and urls:
        return "multi", data
    sites = data.get("sites")
    if isinstance(sites, list) and sites:
        return "single", data
    return None


# ---------------- 1. 点播多仓逻辑 ----------------

def load_vod_sources(cfg: dict) -> tuple[list[dict], list[dict]]:
    pinned_map: dict[str, str] = {}
    for item in cfg.get("pinned_urls", []):
        url = (item.get("url") or "").strip()
        name = (item.get("name") or url).strip()
        if is_valid_url(url):
            pinned_map.setdefault(url, name)

    candidate_map: dict[str, str] = {}
    for item in cfg.get("urls", []):
        url = (item.get("url") or "").strip()
        name = (item.get("name") or url).strip()
        if is_valid_url(url) and url not in pinned_map:
            candidate_map.setdefault(url, name)

    for multi_url in cfg.get("upstream_multi", []):
        multi_url = (multi_url or "").strip()
        if not is_valid_url(multi_url):
            continue
        try:
            status, raw, _ = fetch_bytes(multi_url, max_bytes=1024 * 1024)
            if status != 200:
                continue
            data = parse_loose_json(raw)
            for item in data.get("urls", []):
                url = (item.get("url") or "").strip()
                name = (item.get("name") or url).strip()
                if is_valid_url(url) and url not in pinned_map:
                    candidate_map.setdefault(url, name)
        except Exception as e:
            print(f"[跳过上游多仓] {multi_url} -> {e}")

    pinned = [{"name": name, "url": url, "pinned": True} for url, name in pinned_map.items()]
    candidates = [{"name": name, "url": url, "pinned": False} for url, name in candidate_map.items()]
    return pinned, candidates


def check_vod(item: dict) -> dict:
    url = item["url"]
    try:
        status, data, latency = fetch_bytes(url, max_bytes=512 * 1024)
        if status != 200:
            return {**item, "ok": False, "reason": f"status={status}"}
        head = data[:256].lstrip().lower()
        if head.startswith((b"<!doctype html", b"<html")):
            return {**item, "ok": False, "reason": f"html page, size={len(data)}"}
        parsed = classify_config(data)
        if not parsed:
            return {**item, "ok": False, "reason": f"not a tvbox config, size={len(data)}, head={data[:16]!r}"}
        kind, cfg = parsed
        count = len(cfg.get("urls", [])) if kind == "multi" else len(cfg.get("sites", []))
        result = {**item, "ok": True, "latency": latency, "kind": kind, "count": count}
        if kind == "multi":
            result["sub_urls"] = cfg.get("urls", [])
        return result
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
            name = line.rsplit(",", 1)[-1].strip() if "," in line else "未命名"
            meta = {
                "group": (group_m.group(1).strip() if group_m and group_m.group(1).strip() else "默认分组"),
                "name": name or "未命名",
                "logo": logo_m.group(1).strip() if logo_m else "",
            }
        elif not line.startswith("#") and is_valid_url(line):
            info = meta or {"group": "默认分组", "name": "未命名", "logo": ""}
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
                    channels.append({"group": current_group, "name": name, "logo": "", "url": u})
    return channels


def fetch_live_list(src_url: str) -> list[dict]:
    status, raw, _ = fetch_bytes(src_url, max_bytes=5 * 1024 * 1024)
    if status != 200:
        return []
    text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
    return parse_m3u(text) if "#EXTM3U" in text[:200] or "#EXTINF:" in text else parse_txt(text)


def load_live_sources(cfg: dict) -> tuple[list[dict], list[dict]]:
    pinned_map: dict[str, dict] = {}

    for ch in cfg.get("pinned_live_channels", []):
        url = (ch.get("url") or "").strip()
        if is_valid_url(url):
            pinned_map.setdefault(url, {
                "group": (ch.get("group") or "默认分组").strip(),
                "name": (ch.get("name") or "未命名").strip(),
                "logo": (ch.get("logo") or "").strip(),
                "url": url,
                "pinned": True,
                "latency": -1,
            })

    for src_url in cfg.get("pinned_live_sources", []):
        src_url = (src_url or "").strip()
        if not is_valid_url(src_url):
            continue
        try:
            for item in fetch_live_list(src_url):
                pinned_map.setdefault(item["url"], {**item, "pinned": True, "latency": -1})
        except Exception as e:
            print(f"[跳过免测直播源列表] {src_url} -> {e}")

    candidate_map: dict[str, dict] = {}

    for ch in cfg.get("live_channels", []):
        url = (ch.get("url") or "").strip()
        if is_valid_url(url) and url not in pinned_map:
            candidate_map.setdefault(url, {
                "group": (ch.get("group") or "默认分组").strip(),
                "name": (ch.get("name") or "未命名").strip(),
                "logo": (ch.get("logo") or "").strip(),
                "url": url,
                "pinned": False,
            })

    for src_url in cfg.get("live_sources", []):
        src_url = (src_url or "").strip()
        if not is_valid_url(src_url):
            continue
        try:
            for item in fetch_live_list(src_url):
                if item["url"] not in pinned_map:
                    candidate_map.setdefault(item["url"], {**item, "pinned": False})
        except Exception as e:
            print(f"[跳过待测直播源列表] {src_url} -> {e}")

    return list(pinned_map.values()), list(candidate_map.values())


def check_live(ch: dict) -> dict:
    url = ch["url"]
    try:
        # 只读前 4KB，防止连续视频流（如 .ts / flv）卡死不结束
        status, data, latency = fetch_bytes(url, max_bytes=4096, timeout=LIVE_TIMEOUT)
        head = data[:256].lstrip().lower()
        is_html = head.startswith((b"<!doctype html", b"<html"))
        if status in (200, 206) and len(data) > 0 and not is_html:
            return {**ch, "ok": True, "latency": latency}
        return {**ch, "ok": False, "reason": f"status={status}, size={len(data)}, html={is_html}"}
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
        items.sort(key=lambda x: (x["name"], x["latency"]))
        txt_lines.append(f"{group_name},#genre#")
        for ch in items:
            logo_attr = f' tvg-logo="{ch["logo"]}"' if ch["logo"] else ""
            m3u_lines.append(f'#EXTINF:-1 group-title="{group_name}"{logo_attr},{ch["name"]}')
            m3u_lines.append(ch["url"])
            txt_lines.append(f'{ch["name"]},{ch["url"]}')
        txt_lines.append("")

    (out_dir / "live.m3u").write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")
    (out_dir / "live.txt").write_text("\n".join(txt_lines), encoding="utf-8")


# ---------------- 主流程 ----------------

def main():
    cfg = json.loads(Path("sources.json").read_text(encoding="utf-8"))
    out_dir = Path("public")
    out_dir.mkdir(exist_ok=True)

    # 1. 点播多仓（自动展开多仓内的单仓，只把可直接打开的单仓写入 dc.json，按延迟从快到慢排序）
    vod_pinned, vod_candidates = load_vod_sources(cfg)
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        first_results = list(pool.map(check_vod, vod_candidates))

    seen_urls = {r["url"] for r in vod_pinned} | {r["url"] for r in vod_candidates}
    expanded_candidates: list[dict] = []
    expanded_multi_count = 0
    for r in first_results:
        if r["ok"] and r.get("kind") == "multi":
            expanded_multi_count += 1
            for sub in r.get("sub_urls", []):
                if not isinstance(sub, dict):
                    continue
                sub_url = (sub.get("url") or "").strip()
                sub_name = (sub.get("name") or sub_url).strip()
                if is_valid_url(sub_url) and sub_url not in seen_urls:
                    seen_urls.add(sub_url)
                    expanded_candidates.append({"name": sub_name, "url": sub_url, "pinned": False})

    extra_results: list[dict] = []
    if expanded_candidates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            extra_results = list(pool.map(check_vod, expanded_candidates))

    vod_results = first_results + extra_results
    vod_alive = sorted(
        (r for r in vod_results if r["ok"] and r.get("kind") == "single"),
        key=lambda x: x["latency"],
    )
    vod_dead = [r for r in vod_results if not r["ok"]]
    vod_final = vod_pinned + vod_alive

    (out_dir / "dc.json").write_text(
        json.dumps({"urls": [{"name": r["name"], "url": r["url"]} for r in vod_final]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2. 直播源（免测保留 + 待测过滤）
    live_pinned, live_candidates = load_live_sources(cfg)
    with concurrent.futures.ThreadPoolExecutor(max_workers=LIVE_WORKERS) as pool:
        live_results = list(pool.map(check_live, live_candidates))
    live_alive = [r for r in live_results if r["ok"]]
    live_dead = [r for r in live_results if not r["ok"]]
    live_final = live_pinned + live_alive

    write_live_files(out_dir, live_final)

    # 3. 写体检报告
    tz_cn = timezone(timedelta(hours=8))
    report = {
        "updated_at": datetime.now(tz_cn).strftime("%Y-%m-%d %H:%M:%S"),
        "vod": {
            "pinned": len(vod_pinned),
            "expanded_multi": expanded_multi_count,
            "checked_total": len(vod_results),
            "checked_alive": len(vod_alive),
            "checked_dead": len(vod_dead),
            "alive_single": len(vod_alive),
            "alive_list": [
                {"name": r["name"], "url": r["url"], "kind": r.get("kind"), "count": r.get("count"), "latency": r["latency"]}
                for r in vod_alive
            ],
            "dead_list": [{"name": r["name"], "url": r["url"], "reason": r["reason"]} for r in vod_dead],
        },
        "live": {
            "pinned": len(live_pinned),
            "checked_total": len(live_results),
            "checked_alive": len(live_alive),
            "checked_dead": len(live_dead),
        },
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"点播仓：免测保留 {len(vod_pinned)}，待测 {len(vod_results)}（可用 {len(vod_alive)}，失效 {len(vod_dead)}）")
    print(f"直播台：免测保留 {len(live_pinned)}，待测 {len(live_results)}（可用 {len(live_alive)}，失效 {len(live_dead)}）")


if __name__ == "__main__":
    main()
