#!/usr/bin/env python3
"""自动发现新的 TVBox 订阅源。

发现渠道：
  1. 多仓递归展开：从 sources.json 里的多仓出发，沿 urls 递归展开（最多 3 层）；
  2. GitHub 聚合仓轮询：列出已知聚合仓 output/ 目录下的 json；
  3. GitHub 仓库搜索：搜最近更新的 tvbox 相关仓库，抓其中的配置 json。

所有新地址进入候选池，连续多次测活通过且跨天稳定后才自动晋升进 sources.json；
连续失败达阈值则转入退役池，后续仍会复测，恢复后自动回归。
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote

import check

SOURCES_FILE = Path("sources.json")
STATE_FILE = Path("state.json")
CANDIDATES_FILE = Path("candidates.json")

TZ_CN = timezone(timedelta(hours=8))
TIMEOUT = 12
MAX_DEPTH = 3
MAX_BYTES = 1024 * 1024
WORKERS = 8

MIN_SITES = 10          # 单仓至少站点数
MIN_MULTI_URLS = 3      # 多仓至少子仓数
PROMOTE_STREAK = 3      # 连续通过次数
PROMOTE_DAYS = 2        # 至少跨几个自然日
PROMOTE_PER_RUN = 5     # 每次最多晋升几个，防刷屏
RETIRE_FAILS = 5        # 连续失败次数 -> 退役
DEMOTE_FAILS = 10       # 自动晋升源连续失败次数 -> 降级移出 sources.json
PRUNE_FAILS = 15        # 退役源连续失败次数 -> 从 state.json 彻底清理
DUPLICATE_KEEP_DAYS = 14  # duplicate 记录保留天数
HISTORY_KEEP = 10       # 每个候选保留最近 N 条记录
MAX_CANDIDATES = 400    # 活跃候选池（watching/retired）上限

SEARCH_QUERIES = [
    "tvbox in:name,description",
    "tvbox-config in:name,description",
    "tvbox 多仓 in:name,description,readme",
]
SEARCH_PER_PAGE = 15
RECENT_DAYS = 14
MAX_JSON_PER_REPO = 6
AGGREGATOR_REPOS = ["Lightconer/tvbox-ysc-config"]
AGGREGATOR_DIRS = ["output"]

DATE_FMT = "%Y-%m-%d"


def now_cn() -> datetime:
    return datetime.now(TZ_CN)


def canon(url: str) -> str:
    try:
        return check.encode_url(url.strip())
    except Exception:
        return url.strip()


# ---------------- GitHub API ----------------


def gh_get(url: str):
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "home-tv-sources-discover",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with check.OPENER.open(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read(2 * MAX_BYTES).decode("utf-8", "ignore"))


def is_recent(iso: str, days: int) -> bool:
    try:
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return False
    return (datetime.now(timezone.utc) - dt).days <= days


# ---------------- 发现渠道 ----------------


def discover_from_multis(seeds: dict[str, str], known: set[str]) -> dict[str, dict]:
    """BFS 递归展开多仓。seeds: {url: name}，known: 规范化后的已收录 url 集合。"""
    found: dict[str, dict] = {}
    queue: list[tuple[str, str, int, str]] = [(u, n, 0, f"多仓:{n}") for u, n in seeds.items()]
    visited: set[str] = set()
    while queue:
        url, name, depth, origin = queue.pop(0)
        key = canon(url)
        if key in visited or depth > MAX_DEPTH:
            continue
        visited.add(key)
        try:
            status, raw, _ = check.fetch_bytes(url, max_bytes=MAX_BYTES, timeout=TIMEOUT)
            if status != 200:
                continue
            parsed = check.classify_config(raw)
        except Exception as e:
            print(f"[多仓展开失败] {url} -> {e}")
            continue
        if not parsed or parsed[0] != "multi":
            continue
        for item in parsed[1].get("urls", []):
            child = (item.get("url") or "").strip()
            cname = (item.get("name") or child).strip()
            if not check.is_valid_url(child):
                continue
            ckey = canon(child)
            if ckey in known:
                continue
            if ckey not in found:
                found[ckey] = {"name": cname, "url": child, "origin": f"{origin} > {cname}" if depth else origin}
            if depth + 1 <= MAX_DEPTH:
                queue.append((child, cname, depth + 1, f"{origin} > {cname}"))
    return found


def discover_from_github(known: set[str]) -> dict[str, dict]:
    found: dict[str, dict] = {}

    def add(url: str, name: str, origin: str):
        key = canon(url)
        if key in known or key in found:
            return
        found[key] = {"name": name, "url": url, "origin": origin}

    # 1) 已知聚合仓的 output 目录
    for repo in AGGREGATOR_REPOS:
        for d in AGGREGATOR_DIRS:
            try:
                items = gh_get(f"https://api.github.com/repos/{repo}/contents/{d}")
            except Exception as e:
                print(f"[聚合仓跳过] {repo}/{d} -> {e}")
                continue
            for it in items if isinstance(items, list) else []:
                if it.get("type") == "file" and it.get("name", "").endswith(".json"):
                    dl = it.get("download_url") or ""
                    if check.is_valid_url(dl):
                        add(dl, Path(it["name"]).stem, f"聚合仓:{repo}/{d}")

    # 2) 仓库搜索
    self_repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip().lower()
    seen_repos: set[str] = set()
    for q in SEARCH_QUERIES:
        api = (
            "https://api.github.com/search/repositories?q="
            + quote(q)
            + f"&sort=updated&order=desc&per_page={SEARCH_PER_PAGE}"
        )
        try:
            data = gh_get(api)
        except Exception as e:
            print(f"[仓库搜索跳过] {q} -> {e}")
            continue
        for repo in data.get("items", []):
            full = repo.get("full_name") or ""
            if not full or full in seen_repos or full.lower() == self_repo or repo.get("archived") or repo.get("fork"):
                continue
            seen_repos.add(full)
            if not is_recent(repo.get("pushed_at") or "", RECENT_DAYS):
                continue
            branch = repo.get("default_branch") or "main"
            try:
                tree = gh_get(f"https://api.github.com/repos/{full}/git/trees/{branch}?recursive=1")
            except Exception:
                continue
            count = 0
            for node in tree.get("tree", []):
                if node.get("type") != "blob":
                    continue
                path = node.get("path") or ""
                low = path.lower()
                if not low.endswith(".json") or node.get("size", 0) > 512 * 1024:
                    continue
                if not ("多仓" in path or "订阅" in path or "output/" in low or "multi" in low or "仓库" in path):
                    continue
                raw_url = canon(f"https://raw.githubusercontent.com/{full}/{branch}/{quote(path, safe='/')}")
                add(raw_url, Path(path).stem, f"GitHub:{full}")
                count += 1
                if count >= MAX_JSON_PER_REPO:
                    break
    return found


# ---------------- 测活与升降级 ----------------


def config_signature(kind: str, cfg: dict) -> str:
    """内容指纹：镜像/代理转发同一份配置时指纹相同，用于去重。"""
    if kind == "multi":
        parts = sorted(
            canon(u.get("url", "")) if isinstance(u, dict) else canon(str(u))
            for u in (cfg.get("urls") or [])
        )
        basis = "multi|" + "|".join(p for p in parts if p)
    else:
        keys = sorted(str(s.get("key", "")) for s in cfg.get("sites", []) or [] if isinstance(s, dict))
        basis = "single|" + str(cfg.get("spider", "")) + "|" + ",".join(keys)
    return hashlib.md5(basis.encode("utf-8", "ignore")).hexdigest()


def clean_name(name: str) -> str:
    name = re.sub(r"📚在线\s*$", "", name or "").strip()
    return name or "未命名"


def vet(entry: dict) -> dict:
    url = entry["url"]
    try:
        status, raw, latency = check.fetch_bytes(url, max_bytes=512 * 1024, timeout=TIMEOUT)
        if status != 200:
            return {"ok": False, "reason": f"status={status}"}
        head = raw[:200].lstrip().lower()
        if head.startswith((b"<!doctype html", b"<html")):
            return {"ok": False, "reason": "html page"}
        parsed = check.classify_config(raw)
        if not parsed:
            return {"ok": False, "reason": "not a tvbox config"}
        kind, cfg = parsed
        if kind == "single":
            n = len(cfg.get("sites") or [])
            if n < MIN_SITES:
                return {"ok": False, "reason": f"too few sites ({n})"}
            spider = str(cfg.get("spider") or "")
            m = re.search(r"https?://(\d{1,3}(?:\.\d{1,3}){3})", spider)
            if m:
                return {"ok": False, "reason": f"spider on bare ip {m.group(1)}"}
        else:
            n = len(cfg.get("urls") or [])
            if n < MIN_MULTI_URLS:
                return {"ok": False, "reason": f"too few urls ({n})"}
        return {"ok": True, "kind": kind, "count": n, "latency": latency, "sig": config_signature(kind, cfg)}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:200]}


def active_signatures(cfg: dict) -> set[str]:
    """当前 sources.json 已收录源的内容指纹。"""
    urls = []
    for field in ("pinned_urls", "urls"):
        for item in cfg.get(field, []) or []:
            u = (item.get("url") or "").strip()
            if check.is_valid_url(u):
                urls.append(u)

    def sig_of(u: str):
        try:
            st, raw, _ = check.fetch_bytes(u, max_bytes=512 * 1024, timeout=TIMEOUT)
            if st != 200:
                return None
            parsed = check.classify_config(raw)
            return config_signature(parsed[0], parsed[1]) if parsed else None
        except Exception:
            return None

    sigs: set[str] = set()
    if urls:
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for s in pool.map(sig_of, urls):
                if s:
                    sigs.add(s)
    return sigs


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def unique_name(base: str, taken: set[str]) -> str:
    base = (base or "未命名").strip()[:40] or "未命名"
    if base not in taken:
        return base
    for i in range(2, 50):
        cand = f"{base}-{i}"
        if cand not in taken:
            return cand
    return f"{base}-{int(time.time())}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-github", action="store_true", help="跳过 GitHub 发现渠道")
    ap.add_argument("--no-multi", action="store_true", help="跳过多仓递归展开")
    ap.add_argument("--dry-run", action="store_true", help="只测活打印，不写任何文件")
    args = ap.parse_args()

    cfg = load_json(SOURCES_FILE, {})
    state = load_json(STATE_FILE, {"candidates": {}})
    candidates: dict[str, dict] = state.setdefault("candidates", {})
    today = now_cn().strftime(DATE_FMT)

    # 已收录（只读 sources.json 的 url 列表字段）
    known: set[str] = set()
    for field in ("pinned_urls", "urls"):
        for item in cfg.get(field, []) or []:
            u = (item.get("url") or "").strip()
            if check.is_valid_url(u):
                known.add(canon(u))
    for u in cfg.get("upstream_multi", []) or []:
        if check.is_valid_url((u or "").strip()):
            known.add(canon(u.strip()))

    # 已在 sources.json 里但与 state 状态不一致的（如手动加入）直接标记 promoted
    for key, entry in candidates.items():
        if key in known and entry.get("status") != "promoted":
            entry["status"] = "promoted"

    # ---- 发现 ----
    discovered: dict[str, dict] = {}
    if not args.no_multi:
        seeds = {}
        for field in ("pinned_urls", "urls"):
            for item in cfg.get(field, []) or []:
                u = (item.get("url") or "").strip()
                if check.is_valid_url(u):
                    seeds[u] = (item.get("name") or u).strip()
        for u in cfg.get("upstream_multi", []) or []:
            if check.is_valid_url((u or "").strip()):
                seeds[u.strip()] = u.strip()
        discovered |= discover_from_multis(seeds, known)
    if not args.no_github:
        discovered |= discover_from_github(known)

    # 清理长期退役或过期的 duplicate 记录，避免候选池被僵尸条目占满
    today_dt = now_cn().date()
    pruned = 0
    for key in list(candidates.keys()):
        entry = candidates[key]
        st = entry.get("status")
        if st == "retired" and entry.get("streak_fail", 0) >= PRUNE_FAILS:
            del candidates[key]
            pruned += 1
        elif st == "duplicate":
            ref_date_str = (entry.get("history") or [{}])[-1].get("date") or entry.get("first_seen") or ""
            try:
                ref_dt = datetime.strptime(ref_date_str, DATE_FMT).date()
                if (today_dt - ref_dt).days >= DUPLICATE_KEEP_DAYS:
                    del candidates[key]
                    pruned += 1
            except Exception:
                pass

    active_pool_count = sum(1 for e in candidates.values() if e.get("status") in ("watching", "retired"))
    new_count = 0
    for key, info in discovered.items():
        if key in candidates or active_pool_count >= MAX_CANDIDATES:
            continue
        candidates[key] = {
            "name": clean_name(info["name"]),
            "url": info["url"],
            "origin": info["origin"],
            "first_seen": today,
            "status": "watching",
            "streak_pass": 0,
            "streak_fail": 0,
            "days_ok": [],
            "history": [],
        }
        active_pool_count += 1
        new_count += 1

    print(f"发现新候选 {new_count} 个，清理过期/死链 {pruned} 个，活跃候选 {active_pool_count} 个，总记录 {len(candidates)} 个")

    # ---- 测活（watching / retired + 自动晋升且未置顶的 promoted 源） ----
    pinned_keys = {
        canon(item.get("url") or "")
        for item in (cfg.get("pinned_urls") or [])
        if check.is_valid_url((item.get("url") or "").strip())
    }
    to_vet = {
        k: v for k, v in candidates.items()
        if v.get("status") in ("watching", "retired")
        or (v.get("status") == "promoted" and v.get("promoted_at") and k not in pinned_keys)
    }
    results: dict[str, dict] = {}
    if to_vet:
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(vet, e): k for k, e in to_vet.items()}
            for fut in concurrent.futures.as_completed(futs):
                results[futs[fut]] = fut.result()

    demoted_now: list[str] = []
    demoted_keys: set[str] = set()
    for key, r in results.items():
        entry = candidates[key]
        entry["name"] = clean_name(entry.get("name") or "")
        entry["history"].append({
            "date": today,
            "ok": r["ok"],
            **({"kind": r["kind"], "count": r["count"], "latency": r["latency"]} if r["ok"] else {"reason": r["reason"]}),
        })
        entry["history"] = entry["history"][-HISTORY_KEEP:]
        if r["ok"]:
            entry["streak_pass"] = entry.get("streak_pass", 0) + 1
            entry["streak_fail"] = 0
            entry["sig"] = r["sig"]
            days = entry.get("days_ok", [])
            if today not in days:
                days.append(today)
            entry["days_ok"] = days[-PROMOTE_DAYS:]
            if entry["status"] == "retired" and entry["streak_pass"] >= PROMOTE_STREAK and len(entry["days_ok"]) >= PROMOTE_DAYS:
                entry["status"] = "watching"
            if entry["name"] == entry["url"] or not entry.get("name"):
                entry["name"] = Path(key.split("/")[-1]).stem or "未命名"
        else:
            entry["streak_pass"] = 0
            entry["streak_fail"] = entry.get("streak_fail", 0) + 1
            entry["days_ok"] = []
            if entry.get("status") == "promoted" and entry.get("promoted_at") and entry["streak_fail"] >= DEMOTE_FAILS:
                entry["status"] = "retired"
                demoted_keys.add(key)
                demoted_now.append(f"{entry.get('name')} <{entry['url']}>")
            elif entry.get("status") != "promoted" and entry["streak_fail"] >= RETIRE_FAILS:
                entry["status"] = "retired"

    if demoted_keys and not args.dry_run:
        cfg["urls"] = [
            it for it in (cfg.get("urls") or [])
            if canon((it.get("url") or "").strip()) not in demoted_keys
        ]
        known -= demoted_keys

    # ---- 内容去重：与已收录源或更快候选同指纹的标记 duplicate，冻结不再晋升 ----
    active_sigs = active_signatures(cfg)
    seen_sigs = set(active_sigs)
    alive_watching = [
        (k, e) for k, e in candidates.items()
        if e.get("status") == "watching" and e.get("history") and e["history"][-1].get("ok")
    ]
    alive_watching.sort(key=lambda kv: kv[1]["history"][-1].get("latency", 10 ** 9))
    dup_now = 0
    for _k, e in alive_watching:
        sig = e.get("sig")
        if not sig:
            continue
        if sig in seen_sigs:
            e["status"] = "duplicate"
            dup_now += 1
        else:
            seen_sigs.add(sig)

    # ---- 晋升 ----
    promoted_now: list[str] = []
    taken_names = {(it.get("name") or "").strip() for it in cfg.get("urls", []) or []}
    for key, entry in sorted(candidates.items()):
        if len(promoted_now) >= PROMOTE_PER_RUN:
            break
        if entry.get("status") != "watching":
            continue
        if entry.get("streak_pass", 0) < PROMOTE_STREAK or len(entry.get("days_ok", [])) < PROMOTE_DAYS:
            continue
        if key in known:
            entry["status"] = "promoted"
            continue
        name = unique_name(clean_name(entry.get("name") or "未命名"), taken_names)
        taken_names.add(name)
        promoted_now.append(f"{name} <{entry['url']}>  [{entry.get('origin')}]")
        if not args.dry_run:
            cfg.setdefault("urls", []).append({"name": name, "url": entry["url"]})
        entry["status"] = "promoted"
        entry["promoted_at"] = today
        known.add(key)

    # ---- 输出 ----
    if not args.dry_run:
        state["updated_at"] = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        save_json(STATE_FILE, state)
        save_json(SOURCES_FILE, cfg)
        summary = {"updated_at": state["updated_at"], "watching": [], "promoted": [], "retired": []}
        for key, e in sorted(candidates.items()):
            last = e["history"][-1] if e.get("history") else {}
            row = {
                "name": e.get("name"),
                "url": e.get("url"),
                "origin": e.get("origin"),
                "streak_pass": e.get("streak_pass", 0),
                "streak_fail": e.get("streak_fail", 0),
                "days_ok": e.get("days_ok", []),
                "last": last,
            }
            summary.setdefault(e.get("status", "watching"), []).append(row)
        save_json(CANDIDATES_FILE, summary)

    print(f"测活 {len(results)} 个：通过 {sum(1 for r in results.values() if r['ok'])}，失败 {sum(1 for r in results.values() if not r['ok'])}，本次内容去重 {dup_now} 个")
    print(f"本次晋升 {len(promoted_now)} 个：" + ("；".join(promoted_now) if promoted_now else "无"))
    if demoted_now:
        print(f"本次降级移出 {len(demoted_now)} 个：" + "；".join(demoted_now))
    # 打印当前池内状态概览
    for status in ("watching", "retired"):
        rows = [f"  {e.get('name')}({e.get('streak_pass', 0)}/3) {e['url']}" for k, e in sorted(candidates.items()) if e.get("status") == status]
        if rows:
            print(f"[{status}] {len(rows)} 个：")
            print("\n".join(rows))
    counts: dict[str, int] = {}
    for e in candidates.values():
        counts[e.get("status", "?")] = counts.get(e.get("status", "?"), 0) + 1
    print("候选池状态：" + "，".join(f"{k}={v}" for k, v in sorted(counts.items())))


if __name__ == "__main__":
    main()
