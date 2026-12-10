# Fleet Workspace（舰队共享工作区）

一个自研的轻量共享工作区服务：让多个 AI agent 席位（seat）通过一个
**只在内网可达**的 HTTP 服务互相派活、交换文件、回执交付，Mac 桌面文件夹
可单向同步进出。Python 标准库实现，零第三方依赖，无 GUI，**不提供命令执行**。

> 灵感与权限模型借鉴 [Aenvo/MuseLink](https://github.com/Aenvo/MuseLink)
> （MIT）：每席位独立令牌、目录范围授权、审计日志。本仓库为独立实现，
> 未复制 MuseLink 的任何代码；MuseLink 本身可作为可选的 Mac 端入口
> 与本服务并存（见「已知限制」）。

## 架构

```
Mac 桌面「舰队工作台」                内网主机（容器）
┌─────────────────────┐   HTTP    ┌──────────────────────────────────┐
│ mac/workbench_sync.py│ ───────▶ │ app/server.py（stdlib, 线程池）   │
│ mac/fleet_dispatch.py│  Bearer  │  ├─ data/   工作区文件树（API 可见）│
└─────────────────────┘   令牌     │  ├─ state/  令牌哈希/审计/账本     │
        ▲ 回执文件                 │  │          （API 不可见，chmod 700）│
        └──────────────────────── │  └─ sentinel 哨兵：自动 ack、      │
   各席位 agent ─────────────────▶ │      ntfy 通知、任务板、唤醒预算   │
        （各自令牌，目录范围受限）   └──────────────────────────────────┘
```

- **席位**：默认 `coordinator,agent-a,agent-b`，由环境变量 `FWS_SEATS` 配置；
  协调席位（`FWS_ADMIN_SEAT`，默认 `coordinator`）拥有全工作区范围，
  其他席位只能读 `shared/tasks/decisions/archive/board.md` 与自己的
  `inbox/outbox/drafts/deliverables`，写仅限自己目录 + `tasks`。
- **任务**：文件化任务单（`tasks/*.md`，头部元数据 + 正文），状态机
  `new → acked → doing → done`（`blocked`/`cancelled` 分支），id 去重，
  原子写；收件人 `inbox/<seat>/` 同步收到指针文件。
- **哨兵 sentinel**：零模型消耗的后台循环——新任务自动 ack、经
  ntfy 兼容服务推送通知（可选）、生成 `board.md` 任务板、维护唤醒账与
  预算熔断（全队日唤醒 ≤40，urgent 占比过高后抑制）。
- **Mac 入口**：`workbench_sync.py` 复用桌面「舰队工作台」文件夹
  （`FLEET_WORKBENCH` 可改路径）：`inventory` 只读盘点、`dispatch`
  派件口 → 收件箱（原文件不动、本地状态去重）、`receipts` 状态 →
  取件口（只新增回执文件，绝不覆盖/删除）。`fleet_dispatch.py` 是
  命令行版：`send|board|tasks|sync`。

## 部署

前置：一台内网主机（容器运行时 Podman 或 Docker），且该主机与各席位、
Mac 之间有私有网络（如 Tailscale）。服务本身**无 TLS**，发布端口必须
只绑私有/尾网地址，绝不暴露公网。

```bash
# 1) 在主机上准备数据目录（见 examples/config.example.env）
export FWS_BIND_IP=<TAILNET_IP>          # 你的私有/尾网 IP
export FWS_ROOT_HOST=/srv/fleet-workspace
export FWS_SEATS=coordinator,agent-a,agent-b
export FWS_ADMIN_SEAT=coordinator
./deploy/run-container.sh                # 硬化容器：非 root、只读根、cap-drop=ALL、资源限额

# 2) 签发席位令牌（明文只显示一次，磁盘只存 SHA-256 哈希）
python3 app/admin.py issue coordinator
python3 app/admin.py issue agent-a
python3 app/admin.py list                # 查看 / revoke <seat> 撤销

# 3) 客户端保存凭证（见 examples/client.example.txt）
mkdir -p ~/.fleet-workspace
echo 'http://<TAILNET_IP>:18791' > ~/.fleet-workspace/url
# 把令牌写入 ~/.fleet-workspace/token 并 chmod 600

# 4) 健康检查与派活
curl -s http://<TAILNET_IP>:18791/health
python3 mac/fleet_dispatch.py send agent-a "任务内容"
python3 mac/fleet_dispatch.py board
```

也可以不用容器直接跑：`FWS_ROOT=/srv/fleet-workspace python3 app/server.py`
（监听 `FWS_HOST:FWS_PORT`，默认 `0.0.0.0:18791`，自行保证网络隔离）。

可选推送通知：把 `examples/ntfy.example.json` 改成真实值放到
`$FWS_ROOT/state/ntfy.json`（chmod 600，不进工作区数据树）。

## 使用（API 概览）

所有 `/api/*` 需 `Authorization: Bearer <seat-token>`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查（免鉴权） |
| GET | `/api/list?path=` | 列目录（范围内） |
| GET | `/api/read?path=` | 读文件 |
| GET | `/api/search?q=` | 按文件名搜索（范围内） |
| GET | `/api/tasks` | 与本席位相关的任务 |
| GET | `/api/board` | 任务板 markdown |
| POST | `/api/write` `{path, content}` | 写文件（密钥特征内容拒收） |
| POST | `/api/mkdir` `{path}` | 建目录 |
| POST | `/api/delete` `{path}` | 软删除（移入 `trash/`） |
| POST | `/api/task` `{to, body, priority?, id?}` | 派活（id 去重，409 冲突） |
| POST | `/api/task/status` `{id, status}` | 状态流转（非法流转 409） |

## 安全模型

- **令牌**：每席位独立 `fws_…` 令牌，服务端只存 SHA-256 哈希，
  恒定时间校验，可单独撤销；明文只在签发时显示一次。
- **目录范围**：按席位限定读写前缀；路径穿越、绝对路径、符号链接
  逃逸一律拒绝。
- **入站密钥扫描**：疑似密钥内容（私钥块、常见 token 形态、
  `api_key = …` 式赋值）与密钥类文件名（`.env`、`*.pem` 等）拒收。
- **无命令执行**：服务不提供 exec / shell，攻击面限于文件与任务。
- **软删除 + 审计**：删除只移入 `trash/`；`state/audit.log` 记录
  脱敏后的操作日志，`state/` 不经 API 暴露。
- **网络隔离**：无 TLS 是刻意取舍——靠私有网络（尾网）+ 令牌双层；
  不要把端口发布到公网。唤醒预算熔断防止通知风暴。

## 回滚 / 退出

```bash
podman stop fleet-workspace            # 停服务（数据保留）
podman rm -f fleet-workspace           # 删容器
tar czf /tmp/fleet-workspace-export.tgz -C /srv fleet-workspace/data
rm -rf /srv/fleet-workspace            # 彻底退出（先确认已导出）
```

迁移：整个 `$FWS_ROOT` 拷到新机、改发布 IP 即可，令牌不变。

## 版本升级流程

每次发布严格按序执行，任一步失败即停：

1. **改动**：在私有环境开发/验证，公开仓库只收脱敏后的代码与文档。
2. **测试**：`python3 tests/test_server.py` 必须全绿。
3. **脱敏扫描**：`python3 scripts/sanitize_check.py` 必须零命中
   （IP、邮箱、个人路径、token 形态、内部主机名）；扫描报告只留
   私有环境，不进公开仓库。
4. **升版本号**：语义化版本；破坏性变更升主版本，功能升次版本，
   修复升修订版。
5. **更新 CHANGELOG**：在 `CHANGELOG.md` 顶部加新版本条目
   （Added/Changed/Fixed/Known limitations 如实写）。
6. **tag / Release**：`git tag vX.Y.Z` 后推送，Release 说明引用
   CHANGELOG 对应条目，未验证事项不得写成已验证。

## 已知限制（如实记录，首版 v0.1.0）

以下为私有环境验收结论，未完成项明确标注，不夸大：

1. **官方 MuseLink（Mac 端，可选入口）**：v0.6.3 已安装于 Mac，
   仅授权桌面「舰队工作台」文件夹、仅签发协调席位一枚令牌
   （搜索/读/写开、exec 关、远程审批关、仅 Tailscale Serve 内网、
   Funnel 未开），Serve 入口需鉴权实测返回 401。但令牌明文捕获
   卡在系统禁止 agent 粘贴密钥剪贴板，需机主本人粘贴，
   **后台读/写实测待补，尚未验证**。
2. **Mac 工作台 → 共享工作区真实派活已打通**：测试任务进入收件箱、
   同秒自动 ack、回执落回 Mac 取件口；**对方席位本人回执待其
   取令牌后补验**。
3. **多账号群聊 @ 休眠席位不可靠**：实测 @ 未被丢弃、对方显示
   思考/输入中，但 95 秒超时未返回回复。兜底规则：统一 @ 主号
   分发，或直达派活入口；**@ 不作可靠唤醒手段**，派活以收件箱
   + 推送通知为准。

其他限制：无 TLS（依赖私有网络）、单机文件存储（无多副本）、
工作区磁盘上限为监控告警而非硬配额、任务板为生成式快照。

## 仓库结构

```
app/server.py            服务本体（stdlib）
app/admin.py             令牌签发/撤销/列表
mac/workbench_sync.py    Mac「舰队工作台」单向同步
mac/fleet_dispatch.py    Mac 命令行派活
deploy/run-container.sh  硬化容器部署
tests/test_server.py     集成测试（python3 tests/test_server.py）
scripts/sanitize_check.py 脱敏扫描（发布前必跑）
examples/                示例配置（占位符）
SKILL.md / skill.yaml    agent skill 说明
CHANGELOG.md             版本记录
```

## License

MIT，见 [LICENSE](LICENSE)。
