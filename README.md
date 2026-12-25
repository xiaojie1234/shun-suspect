# shun-suspect worker

定时统计目标拼车网站“车找人”发布人手机号的去重发帖次数，把超阈值的疑似号码发布为公开 JSON，供 App 端下载匹配。

- 定时运行：北京时间每天 09:05 与 21:05（GitHub Actions cron `"5 1,13 * * *"`，避开整点高峰）。
- 入库与统计口径：入库只按“出发时间在请求后未来 24 小时内”筛选（按出发时间，不按发布时间），按 `pc_id` 主键去重永久入库；统计 `count` 为该手机号累计入库的去重帖子数（不再按发布时间二次过滤，`last` 为最近一次发布时间），避免“早发布晚出发”的帖子因发布时间被滤掉。
- 判定规则：`累计入库次数 count >= YEAR_THRESHOLD`（默认 `YEAR_THRESHOLD = "1"`，即 ≥1 次都写入 JSON 方便查看分布；改 workflow 顶部 `env.YEAR_THRESHOLD` 后下一次运行自动刷新 JSON）。
- 手动触发：在 GitHub Actions 的 `suspect-scan` 工作流点 `Run workflow`，可用 `force` 强制重算上传 JSON、`year_threshold` 临时指定阈值试跑。
- 匿名下载地址：`https://github.com/xiaojie1234/shun-suspect/releases/download/latest/suspect.json`。
- 首次部署：把本目录推送到公开 GitHub 仓 `main` 分支后，可在 Actions 页面手动运行 `suspect-scan`（或执行 `gh workflow run suspect.yml -f force=true`）触发首轮抓取，结果附件位于同一仓库的 `latest` Release。
