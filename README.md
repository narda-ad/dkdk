# Puffing Billy 余票监控（GitHub Actions）

这个版本每 10 分钟在 GitHub Actions 云端运行一次；电脑可以关机。工作流只检查余票，不会进入购物车或付款步骤。

## 设置

1. 在 GitHub 新建公开仓库，把本目录所有文件上传，尤其是 `.github/workflows/monitor.yml`。
2. 手机上安装 ntfy，订阅一个随机且只有你知道的主题名。
3. 在仓库的 `Settings → Secrets and variables → Actions` 添加 `NTFY_TOPIC`。
4. 可选地添加 `SMTP_USER`、`SMTP_PASS`、`NOTIFY_EMAIL` 作为邮件备用通知。不要把它们写入 `config.json`。
5. 在 Actions 中启用 `Puffing Billy monitor`，先手动点一次 `Run workflow` 测试。

通知状态会使用 Actions cache 保存，避免同一批余票每 10 分钟重复推送。GitHub 定时任务可能延迟几分钟。

要改日期或票数，编辑 `config.json` 后提交即可。当前日期和票数已按本次提供的配置填写。
