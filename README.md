# shun-suspect worker

定时统计目标拼车网站“车找人”发布人手机号在近一年内的发帖次数，把超阈值的疑似号码发布为公开 JSON，供 App 端下载匹配。

- 定时运行：北京时间每天 09:05 与 21:05（GitHub Actions cron `"5 1,13 * * *"`，避开整点高峰）。
- 判定规则：`近 365 天发布次数 count >= YEAR_THRESHOLD`（默认 `YEAR_THRESHOLD = "1"`，即一年 ≥1 次都写入 JSON 方便查看分布；改 workflow 顶部 `env.YEAR_THRESHOLD` 后下一次运行自动刷新 JSON）。
- 手动触发：在 GitHub Actions 的 `suspect-scan` 工作流点 `Run workflow`，可用 `force` 强制重算上传 JSON、`year_threshold` 临时指定阈值试跑。
- 匿名下载地址：`https://github.com/xiaojie1234/shun-suspect/releases/download/latest/suspect.json`。
- 首次部署：把本目录推送到公开 GitHub 仓 `main` 分支后，可在 Actions 页面手动运行 `suspect-scan`（或执行 `gh workflow run suspect.yml -f force=true`）触发首轮抓取，结果附件位于同一仓库的 `latest` Release。
