# home-tv-sources

家庭自用订阅源自动巡检空壳仓库（零外部依赖，仅用 Python 标准库 + GitHub Actions）。

## 功能
- **多仓点播自动测活**：汇总 `sources.json` 中的单仓与上游多仓链接，去重、剔除失效地址、按响应速度排序，输出 `public/dc.json`。
- **直播源自动测活**：支持拉取 `.m3u` 与 `.txt` 格式直播列表，去重、测流连通性、剔除失效频道，输出 `public/live.m3u` 与 `public/live.txt`。
- **自动巡检**：每天北京时间 04:00 自动运行；每次修改 `sources.json` 后也会立刻触发更新。

## 使用方法
1. 编辑 `sources.json`，把示例链接替换为你自己的候选点播/直播源地址。
2. 提交后会自动触发 GitHub Actions 更新 `public/` 下的成品文件（也可在 **Actions → Auto Check Sources → Run workflow** 手动运行）。
3. 推荐将本仓库绑定到 **Cloudflare Pages**（构建命令留空，输出目录填 `public`），获得稳定国内访问链接：
   - 多仓配置：`https://<你的域名>.pages.dev/dc.json`
   - 直播源（M3U）：`https://<你的域名>.pages.dev/live.m3u`
   - 直播源（TXT）：`https://<你的域名>.pages.dev/live.txt`
   - 体检报告：`https://<你的域名>.pages.dev/report.json`
