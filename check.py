import concurrent.futures
import json
import re
import ssl
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

TIMEOUT = 10
LIVE_TIMEOUT = 6
MAX_WORKERS = 10
LIVE_WORKERS = 20
HEADERS = {"User-Agent": "okhttp/3.15"}
SSL_CTX = ssl._create_unverified_context()


def fetch_bytes(url: str, max_bytes: int = 256 * 1024, timeout: int = TIMEOUT) -> tuple[int, bytes, int]:
    start = time.monotonic()
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        status = getattr(resp, "status", 200)
        data = resp.read(max_bytes)
    latency_ms = int((time.monotonic() - start) * 1000)
    return status, data, latency_ms


def parse_loose_json(raw: bytes) -> dict:
    text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    return json.loads(text)


# ---------------- 1. 点播多仓逻辑 ----------------

def load_vod_candidates(cfg: dict) -> list[dict]:
    merged: dict[str, str] = {}

    for item in cfg.get("urls", []):
        url = (item.get("url") or "").strip()
        name = (item.get("name") or url).strip()
        if url.startswith(("http://", "https://")):
            merged.setdefault(url, name)

    for multi_url in cfg.get("upstream_multi", []):
        multi_url = (multi_url or "").strip()
        if not multi_url.startswith(("http://", "https://")):
            continue
        try:
            status, raw, _ = fetch_bytes(multi_url, max_bytes=1024 * 1024)
            if status != 200:
                continue
            data = parse_loose_json(raw)
            for item in data.get("urls", []):
                url = (item.get("url") or "").strip()
                name = (item.get("name") or url).strip()
                if url.startswith(("http://", "https://")):
                    merged.setdefault(url, name)
        except Exception as e:
            print(f"[跳过上游多仓] {multi_url} -> {e}")

    return [{"name": name, "url": url} for url, name in merged.items()]


def check_vod(item: dict) -> dict:
    url = item["url"]
    try:
        status, data, latency = fetch_bytes(url)
        head = data[:256].lstrip().lower()
        is_html = head.startswith((b"<!doctype html", b"<html"))
        if status == 200 and len(data) > 20 and not is_html:
            return {**item, "ok": True, "latency": latency}
        return {**item, "ok": False, "reason": f"status={status}, size={len(data)}, html={is_html}"}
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
        elif not line.startswith("#") and line.startswith(("http://", "https://")):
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
                if u.startswith(("http://", "https://")):
                    channels.append({"group": current_group, "name": name, "logo": "", "url": u})
    return channels


def load_live_candidates(cfg: dict) -> list[dict]:
    merged: dict[str, dict] = {}

    for ch in cfg.get("live_channels", []):
        url = (ch.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            merged.setdefault(url, {
                "group": (ch.get("group") or "默认分组").strip(),
                "name": (ch.get("name") or "未命名").strip(),
                "logo": (ch.get("logo") or "").strip(),
                "url": url,
            })

    for src_url in cfg.get("live_sources", []):
        src_url = (src_url or "").strip()
        if not src_url.startswith(("http://", "https://")):
            continue
        try:
            status, raw, _ = fetch_bytes(src_url, max_bytes=5 * 1024 * 1024)
            if status != 200:
                continue
            text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
            items = parse_m3u(text) if "#EXTM3U" in text[:200] or "#EXTINF:" in text else parse_txt(text)
            for item in items:
                merged.setdefault(item["url"], item)
        except Exception as e:
            print(f"[跳过直播源列表] {src_url} -> {e}")

    return list(merged.values())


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


def write_live_files(out_dir: Path, alive_live: list[dict]):
    groups: dict[str, list[dict]] = defaultdict(list)
    for ch in alive_live:
        groups[ch["group"]].append(ch)

    m3u_lines = ['#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml"']
    txt_lines = []

    for group_name, items in groups.items():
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

    # 1. 检测点播多仓
    vod_candidates = load_vod_candidates(cfg)
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        vod_results = list(pool.map(check_vod, vod_candidates))
    vod_alive = sorted((r for r in vod_results if r["ok"]), key=lambda x: x["latency"])
    vod_dead = [r for r in vod_results if not r["ok"]]

    (out_dir / "dc.json").write_text(
        json.dumps({"urls": [{"name": r["name"], "url": r["url"]} for r in vod_alive]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2. 检测直播源
    live_candidates = load_live_candidates(cfg)
    with concurrent.futures.ThreadPoolExecutor(max_workers=LIVE_WORKERS) as pool:
        live_results = list(pool.map(check_live, live_candidates))
    live_alive = [r for r in live_results if r["ok"]]
    live_dead = [r for r in live_results if not r["ok"]]

    write_live_files(out_dir, live_alive)

    # 3. 写体检报告
    tz_cn = timezone(timedelta(hours=8))
    report = {
        "updated_at": datetime.now(tz_cn).strftime("%Y-%m-%d %H:%M:%S"),
        "vod": {
            "total": len(vod_results),
            "alive": len(vod_alive),
            "dead": len(vod_dead),
            "dead_list": [{"name": r["name"], "url": r["url"], "reason": r["reason"]} for r in vod_dead],
        },
        "live": {
            "total": len(live_results),
            "alive": len(live_alive),
            "dead": len(live_dead),
        },
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"点播仓：共 {len(vod_results)}，可用 {len(vod_alive)}，失效 {len(vod_dead)}")
    print(f"直播台：共 {len(live_results)}，可用 {len(live_alive)}，失效 {len(live_dead)}")


if __name__ == "__main__":
    main()
