# 回响数据新问卷监控

每 10 分钟自动检测 [回响数据](https://www.huixiangdata.com/dataUniverse) 的在架问卷，
发现新上线问卷就发邮件提醒。跑在 GitHub Actions 上，不依赖任何常驻服务器。

## 原理

- 抓取公开接口：`POST https://www.huixiangdata.com/questionnaire/api/v1/paper/market`（无需登录）
- 与新问卷 ID 基线文件 `monitor_state.json` 比对，没见过的即为新增
- 有新问卷 → 发邮件（含问卷名、单价、总预算、份数、预计时长、截止时间、上线时间、答题链接），并把状态提交回仓库
- 无新增 → 不发任何邮件，也不提交，仓库历史保持干净

## 配置

敏感信息放在仓库 Secrets 里，不写进代码：

| Secret 名称 | 说明 |
| --- | --- |
| `MAIL_PASSWORD` | 发件邮箱的 SMTP 授权码 |
| `MAIL_USER` | 发件邮箱地址 |
| `MAIL_TO` | 收件邮箱，多个用英文逗号分隔 |

仓库里的 `monitor_config.json` 中 `email.user` / `email.password` 故意留空，
真实值全部由上面三个 Secrets 在运行时注入，因此邮箱和授权码不会出现在代码里。

筛选条件、通知渠道在 `monitor_config.json` 里调（价格下限、关键词、排除词等）。

## 手动触发

仓库 → Actions → 「回响数据新问卷监控」→ Run workflow。

## 本地运行

```bash
export MAIL_PASSWORD='你的授权码'
python3 huixiang_monitor.py            # 检查一次
python3 huixiang_monitor.py --dry-run  # 只看结果，不推送不写状态
python3 huixiang_monitor.py --init     # 重建基线
```

## 注意

- GitHub Actions 的 schedule 在高峰期可能有几分钟延迟，属于平台行为。
- 仓库如果连续 60 天没有任何提交活动，schedule 会被 GitHub 自动暂停。本仓库只在出现新问卷时提交，因此额外加了保活逻辑：距上次提交超过 30 天会自动补一次提交。若仍被暂停，点一次 Run workflow 即可恢复。
