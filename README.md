# home-tv-sources

家庭自用订阅源自动巡检空壳仓库（零外部依赖，仅用 Python 标准库 + GitHub Actions）。

## 功能
- **多仓点播自动测活**：汇总 `sources.json` 中的单仓与上游多仓链接，去重、剔除失效地址，输出 `public/dc.json`。
  - 测活会校验返回内容是否为合法 TVBox 配置（宽松 JSON：容忍 BOM、`//` 注释行与字符串内控制字符），返回网页、图片、停放页等一律判失效。
  - 多仓会自动展开成其中的单仓，`dc.json` 只包含可直接打开的单仓，按响应速度从快到慢排序。
- **新源自动发现（`discover.py`）**：每天北京时间 03:00 自动发现新订阅源并进入候选池，渠道有三类：
  1. 递归展开 `sources.json` 中的多仓（最多 3 层），差集出新子仓；
  2. 轮询已知聚合仓的 `output/` 目录；
  3. GitHub 搜索最近 14 天更新的 tvbox 相关仓库，抓取其中配置 json。
  - 候选需通过格式与质量校验（单仓 ≥10 站点、多仓 ≥3 子仓、spider 不得为裸 IP），**连续 3 次通过且跨至少 2 个自然日**才自动晋升进 `sources.json`；连续 5 次失败转入退役池，后续仍会复测，恢复后自动回归。
  - 与已收录源或更快候选内容指纹相同的镜像仓自动去重，不会重复晋升。
  - 完整历史记录在 `state.json`，概览见 `candidates.json`。
- **直播源自动测活**：支持拉取 `.m3u` 与 `.txt` 格式直播列表，去重、测流连通性、剔除失效频道，输出 `public/live.m3u` 与 `public/live.txt`。
- **免测白名单（`pinned`）**：针对国内限定 IP、IPv6 或局域网 IPTV（如央视/卫视源），跳过海外 GitHub Actions 测活直接保留，防止误杀。
- **自动巡检**：每天北京时间 04:00 自动运行；每次修改 `sources.json` 后也会立刻触发更新。

## `sources.json` 配置说明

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
    "https://你的国内央视卫视列表.m3u"
  ],
  "pinned_live_channels": [
    { "group": "家里IPTV", "name": "CCTV-1", "url": "http://192.168.1.1:4022/rtp/239.x.x.x:5140" }
  ],
  "live_sources": [
    "https://需要自动筛选剔除黑屏台的直播列表.m3u"
  ],
  "live_channels": [
    { "group": "待测频道", "name": "示例卫视", "url": "http://待测流地址.m3u8" }
  ]
}
```

* **`pinned_*`（免测区）**：只做拉取/合并/去重，不测流，排在最前面，绝不被海外服务器误删。
* **普通区（`urls` / `upstream_multi` / `live_sources` / `live_channels`）**：自动测通断与延迟，剔除失效链接。

## 使用方法
1. 编辑 `sources.json`，填入你自己的点播/直播源地址。
2. 确认仓库中已存在 `.github/workflows/update.yml`，提交 `sources.json` 后会自动触发 GitHub Actions 更新 `public/` 下的成品文件。
3. 将本仓库绑定到 **Cloudflare Pages**（构建命令留空，输出目录填 `public`），获得稳定国内访问链接：
   - 多仓配置：`https://<你的域名>.pages.dev/dc.json`
   - 直播源（M3U）：`https://<你的域名>.pages.dev/live.m3u`
   - 直播源（TXT）：`https://<你的域名>.pages.dev/live.txt`
   - 体检报告：`https://<你的域名>.pages.dev/report.json`
