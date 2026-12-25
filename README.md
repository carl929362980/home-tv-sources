# home-tv-sources

家庭自用订阅源自动巡检仓库（零外部依赖，仅用 Python 标准库 + GitHub Actions）。

它**不会上网自动搜集新的订阅源**。你把自有或已获授权的地址写进 `sources.json` 后，脚本会定时拉取、测活，丢掉无效项，再生成影视仓可订阅的成品。

## 功能
- **多仓点播自动测活**：汇总 `sources.json` 中的单仓与上游多仓链接，去重、剔除失效地址、按响应速度排序，输出 `public/dc.json`。
- **直播源自动测活**：支持拉取 `.m3u` 与 `.txt` 格式直播列表，去重、测流连通性、剔除失效频道，输出 `public/live.m3u` 与 `public/live.txt`。
- **免测白名单（`pinned`）**：针对国内限定 IP、IPv6 或局域网 IPTV，跳过海外 GitHub Actions 测活直接保留，防止误杀。
- **失败保护**：配置损坏、上游列表拉取失败、或本次结果为空但上一份成品仍有内容时，任务失败并保留上一份 `dc.json` / 直播文件，避免订阅被清空。
- **自动巡检**：每天北京时间 04:00 自动运行；修改 `sources.json`、`check.py` 或本工作流后也会立刻触发更新。也可在 **Actions → Auto Check Sources → Run workflow** 手动运行。

当前仓库里，点播多仓仍是空的（`public/dc.json` 的 `urls` 为空）。直播成品来自 `sources.json` 里已配置的直播列表，经测活后只保留本次探测可用的频道。

## 影视仓怎么订阅

在影视仓中分开填写。优先用 Cloudflare Pages：

| 用途 | 填哪个文件 | 订阅地址 |
| --- | --- | --- |
| 点播 / 多仓 | `dc.json` | https://carl-home-tv.pages.dev/dc.json |
| 直播（推荐 TXT） | `live.txt` | https://carl-home-tv.pages.dev/live.txt |
| 直播（M3U） | `live.m3u` | https://carl-home-tv.pages.dev/live.m3u |

备用地址：

- jsDelivr 多仓：https://cdn.jsdelivr.net/gh/carl929362980/home-tv-sources@main/public/dc.json
- jsDelivr 直播 TXT：https://cdn.jsdelivr.net/gh/carl929362980/home-tv-sources@main/public/live.txt
- jsDelivr 直播 M3U：https://cdn.jsdelivr.net/gh/carl929362980/home-tv-sources@main/public/live.m3u
- GitHub raw 多仓：https://raw.githubusercontent.com/carl929362980/home-tv-sources/main/public/dc.json
- GitHub raw 直播 TXT：https://raw.githubusercontent.com/carl929362980/home-tv-sources/main/public/live.txt
- GitHub raw 直播 M3U：https://raw.githubusercontent.com/carl929362980/home-tv-sources/main/public/live.m3u

体检报告不必填进客户端：https://carl-home-tv.pages.dev/report.json  
它只显示最近一次更新时间、可用数量和失效原因。

## `sources.json` 配置说明

只填写你自己有权使用的地址。点播字段目前为空，需要点播时再自行补上。

```json
{
  "pinned_urls": [
    { "name": "国内直连主仓（免测）", "url": "https://你的国内稳定单仓.json" }
  ],
  "urls": [
    { "name": "待测单仓A", "url": "https://你的待测单仓.json" }
  ],
  "upstream_multi": [
    "https://你的上游多仓.json"
  ],
  "pinned_live_sources": [
    "https://你的国内直播列表.m3u"
  ],
  "pinned_live_channels": [
    { "group": "家里IPTV", "name": "CCTV-1", "url": "http://192.168.1.1:4022/rtp/239.x.x.x:5140" }
  ],
  "live_sources": [
    "https://需要自动筛选剔除失效台的直播列表.m3u"
  ],
  "live_channels": [
    { "group": "待测频道", "name": "示例频道", "url": "https://待测流地址.m3u8" }
  ]
}
```

* **`pinned_*`（免测区）**：只做拉取/合并/去重，不测流，排在最前面，避免被海外服务器误删。
* **普通区（`urls` / `upstream_multi` / `live_sources` / `live_channels`）**：自动测通断与延迟，剔除失效链接。
* 点播测活要求响应能解析成 JSON 对象或数组；直播列表拉取失败不会用空文件覆盖旧订阅。

国内或局域网地址请放到 `pinned_*`，否则海外巡检可能把它们判为失效。

## 本地运行

```bash
python -m unittest discover -s tests -v
python check.py
```

成功时更新 `public/` 下的成品；失败时退出码为 `1`，并尽量保留上一份订阅文件。
