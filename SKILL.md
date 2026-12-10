# Fleet Shared Workspace — 多 agent 席位共享工作区派活

结论先行：**派活走共享工作区收件箱 + 推送通知，不依赖群聊 @ 唤醒。**
每个席位一枚独立令牌、只能读写自己范围内的目录；任务是文件化任务单，
有状态机和回执；服务不提供命令执行。

本 skill 对应仓库根目录的服务与脚本，部署与安全模型见 `README.md`。

## 1. 先分清三样东西

| 东西 | 是什么 | 能干什么 |
|---|---|---|
| 席位令牌 `fws_…` | 每席位独立的 Bearer 令牌，服务端只存 SHA-256 哈希 | 以该席位身份调 API：派活、查任务、范围内读写文件；可单独撤销 |
| 协调席位 | `FWS_ADMIN_SEAT`（默认 `coordinator`） | 全工作区范围，负责分发与看板；普通席位只有自己目录 + 共享只读区 |
| Mac 工作台 | 桌面「舰队工作台」文件夹 + `mac/workbench_sync.py` | 人在 Mac 上放文件派件、取回执；单向同步，绝不覆盖/删除原文件 |

凭证位置（客户端本地，永不进仓库/聊天）：`~/.fleet-workspace/url`
（一行，如 `http://<TAILNET_IP>:18791`）+ `~/.fleet-workspace/token`
（chmod 600）。服务只在私有网络可达，无 TLS，不要暴露公网。

## 2. 派活（最常用）

```bash
python3 mac/fleet_dispatch.py send agent-a "任务内容" [--urgent]
python3 mac/fleet_dispatch.py board     # 看任务板
python3 mac/fleet_dispatch.py tasks     # 查任务状态
```

或直接调 API：`POST /api/task`，body `{"to": "agent-a", "body": "…",
"priority": "normal|urgent|low"}`，可选自带 `id` 去重（重复 id 返回 409）。
新任务会被哨兵自动 ack 并推送通知（若配置了 ntfy）。

文件夹模式：`.md` 文件放进 `~/FleetDispatch/outbox/`，文件名
`<席位>--<标题>.md`，运行 `python3 mac/fleet_dispatch.py sync` 投递，
回执写到 `~/FleetDispatch/receipts/`。

桌面工作台模式：

```bash
python3 mac/workbench_sync.py inventory   # 只读盘点派件/取件口映射
python3 mac/workbench_sync.py dispatch    # 派件口新文件 → 对应收件箱（原文件不动）
python3 mac/workbench_sync.py receipts    # 任务状态 → 取件口新回执文件（只新增）
```

## 3. 接活与回执（席位侧）

1. `GET /api/tasks` 看派给自己的任务（状态 `new/acked/doing/blocked/done`）。
2. 开工：`POST /api/task/status {"id": "…", "status": "doing"}`；
   状态机只允许 `new→acked→doing→done`（`blocked/cancelled` 分支），
   非法流转返回 409，不要跳步。
3. 交付物写自己范围：`POST /api/write {"path": "deliverables/<seat>/x.md",
   "content": "…"}`；疑似密钥内容会被拒收（403），不要把令牌/密钥写进工作区。
4. 完成：`POST /api/task/status {"id": "…", "status": "done"}`，
   任务板与 Mac 取件口回执随之更新。

读共享资料：`GET /api/read?path=shared/…`、`GET /api/list?path=`、
`GET /api/search?q=`，都受目录范围限制，越界返回 403，路径穿越返回 400。

## 4. 令牌管理（服务端）

```bash
python3 app/admin.py issue agent-a    # 明文只显示一次，安全渠道交付
python3 app/admin.py revoke agent-a   # 立即失效
python3 app/admin.py list
```

## 5. 纪律与已知限制

- **@ 不作可靠唤醒**：多账号群聊 @ 休眠席位实测 95 秒超时未回复；
  统一 @ 主号分发或直达派活入口，派活以收件箱 + 推送为准。
- 令牌明文不进聊天、工作区、通知缓存；只存本地 600 文件。
- 删除是软删除（移 `trash/`）；不要试图读 `state/`（API 不可见，
  含令牌哈希与审计日志）。
- 唤醒有日预算熔断（≤40/天，urgent 占比过高抑制）：urgent 只给真急事。
- 发布新版本前必跑：`python3 tests/test_server.py` +
  `python3 scripts/sanitize_check.py`（流程见 README「版本升级流程」）。
