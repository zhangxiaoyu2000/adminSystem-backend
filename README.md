# Server Monitor API v3.2

云服务器状态采集 + **多级免费模型**智能分析（智谱 GLM → 硅基流动 → 本地规则）+ FastAPI 接口 + SSE 实时告警 + **登录 JWT Token 鉴权** + **MySQL RBAC** + **IP 限流黑名单** + 提示词防注入 + 全量数据落库。

## 架构

```
REST 请求 → FastAPI (app/main.py)
              ├─ IP 限流/黑名单中间件（滑动窗口）
              ├─ 登录 JWT 鉴权（POST /login → Bearer Token，含 uid/roles/perms）
              ├─ /analyze → 输入过滤 → LLM 多级降级 → 落库 analysis_records → JSON
              │             ① 智谱 glm-4.7-flash（OpenAI 兼容直连）
              │             ② 硅基流动 Qwen/Qwen3-8B（OpenAI 兼容直连）
              │             ③ 本地规则引擎（兜底，永远可用）
              └─ /events  → SSE 订阅（状态 + 告警）→ 告警落库 sse_messages

后台监控器 (app/monitor/) 每 2 秒采样 + 每 5 秒推送状态
  → 突变检测（CPU/内存/80&8000端口流量/磁盘占用与inode，绝对阈值+相对突变+连续确认+冷却期）
  → 抓时刻快照（基础状态+top CPU/内存进程+突增进程+可删除文件候选+端口明细+趋势+日志）
  → 只读 opencode 分析（后台异步执行不阻塞采样；超时整组kill+额度耗尽降级+熔断）
  → 事件总线广播 → 所有 SSE 客户端

告警内容：触发原因（含"是哪个进程突增"）+ 占比最高进程表 + 突增进程表
         + 磁盘告警时附可删除文件清单（只列出不删除，标注安全等级）+ AI 分析与建议
```

## 部署信息

- 服务器目录：`/opt/server-monitor/`
- 服务：`0.0.0.0:8000`（nohup 启动，重启用 `bash /opt/server-monitor/start.sh`）
- 数据库：MariaDB 5.5，库 `server_monitor`，账号 `smapp`（密码见 config.json）
- 本地源码副本：`C:\Users\Administrator\WorkBuddy\2026-11-28-01-16-59\server-monitor\`

## Web 控制台
- 地址：`http://111.228.53.38:8000/web/`（同源托管，无需跨域）
- 源码：`web/index.html`，单文件、无第三方依赖，也可本地直接打开（后端已开启 CORS）
- 功能：用户名密码登录、健康检查、一键智能分析；连接 SSE 后服务器状态每 5 秒自动刷新，事件区只记录告警与系统消息（无 /status 拉取接口）
- 默认管理员：`admin` / `Monitor@2026`（**上线后请立即改密码**）；登录成功后 Token 存在浏览器 localStorage，支持登出和过期自动失效
- 后端 CORS 为 `allow_origins=*`，鉴权由 `Authorization: Bearer <JWT>` 负责，不依赖 Cookie

## opencode 免费模型方案（重要）

系统**完全依赖免费模型**，无需任何订阅或 API Key。经排查确定了一套可用的组合：

- **二进制**：opencode **V1.19.6**（从国内 npm 镜像 `opencode-linux-x64@1.19.6` 安装的独立二进制），位于 `/opt/opencode-v1/opencode-v1`
  - V2（2.4.2）的 CLI 在本服务器会永久卡死在 `serve --stdio`，已弃用
- **模型**：`opencode/deepseek-v4.1-flash-free`（config.json 的 `opencode.model` 可切换到 `mimo-v2.6-flash-free` 等其他 free 模型）
- **数据目录**：`/opt/opencode-v1/data`（XDG 隔离，避免与 V2 的 DB schema 冲突）

### 调用时的三个关键坑（均已固化在 app/services/opencode.py 的 run_opencode 中）

1. **必须用 shell 启动**：Bun 编译的 V1 二进制经 Python `create_subprocess_exec` 直接 exec 会挂起，改用 `create_subprocess_shell` + `shlex.quote(prompt)` 后正常
2. **cwd 必须是 `/tmp`**：在含大量文件的目录（如 `/opt/server-monitor`）会因文件扫描挂起
3. **不能加载任何权限配置**：`OPENCODE_CONFIG` / `OPENCODE_PERMISSION` 均会让 V1 挂起，故不设置；安全性改由 prompt 层保证（`build_safe_prompt` 明确禁止工具调用 + 数据区隔离）

### 网络前提

服务器 IPv6 不通但 DNS 优先返回 IPv6，会导致连接挂起。已在 `/etc/hosts` 中将 `opencode.ai` / `api.opencode.ai` 强制指向 IPv4（104.18.10.66 / 104.18.11.66）。重装系统后需重新添加。

### 实测效果

`/analyze` 端到端 11~16 秒返回，`source=opencode`（真实模型分析），能识别出 SSH 暴力破解等风险。

### 当前额度状态（2026-11-28 12:40 确认）

**OpenCode 免费额度已耗尽。** 服务器日志 `/opt/opencode-v1/data/data/opencode/log/opencode.log` 中反复出现：

```
level=ERROR message="stream error" providerID=opencode modelID=deepseek-v4.1-flash-free
error.error="AI_APICallError: Free usage limit reached. Free models work in OpenCode (...); subscribe to OpenCode Go ..."
```

关键行为：**V1 在额度耗尽时不会输出任何错误，而是静默挂起**（V2 才会立即报错）。所以先前看到的是 `timeout: 分析超时`，实际是额度问题。且**额度跨所有免费模型共享**，换 `mimo-v2.6-flash-free` 同样无效；官方未公布重置时间。

程序已做适配：超时后读取 opencode 日志新增部分，若发现 `Free usage limit reached` 则归类为 `quota_exhausted`，前端明确显示"免费额度已耗尽"，并触发 300 秒熔断避免反复空等。分析自动降级为本地规则引擎，`health/collect/SSE/告警/落库` 全部照常工作，只是没有 AI 文字分析。

> 排查命令：`grep "Free usage limit" /opt/opencode-v1/data/data/opencode/log/opencode.log | tail -5`

## 多级免费模型降级链（替代 OpenCode 的方案）

OpenCode 额度耗尽后，程序已改为**直连第三方免费模型的 OpenAI 兼容接口**，不再依赖 opencode CLI。链路见架构图。

### 配置 Key（两步）

两家都是**永久免费模型**（不是限时额度），需注册账号拿 Key，国内直连、无需外币卡：

1. **智谱 GLM**：注册 [bigmodel.cn](https://bigmodel.cn) → 实名认证 → API Key 管理页创建 Key。免费模型 `glm-4.7-flash`（200K 上下文）。
2. **硅基流动**：注册 [siliconflow.cn](https://siliconflow.cn) → 实名认证 → API 密钥页创建 Key。免费模型 `Qwen/Qwen3-8B`。

编辑服务器 `/opt/server-monitor/config.json` 的 `llm.providers`，把对应 `api_key` 填进去：

```bash
cd /opt/server-monitor
python3 - <<'PY'
import json
p='config.json'; d=json.load(open(p))
d['llm']['providers'][0]['api_key'] = '你的智谱Key'    # glm-4.7-flash
d['llm']['providers'][1]['api_key'] = '你的硅基Key'    # qwen3-8b
json.dump(d,open(p,'w'),ensure_ascii=False,indent=2)
PY
chmod 600 config.json
bash start.sh
```

填完即可生效，无需改代码。运行逻辑：
- 按顺序尝试每个 provider（单个超时 25 秒），第一个返回合法分析 JSON 就采用，`source` 字段会显示实际模型名（如 `glm-4.7-flash`）
- 全部失败（Key 错误 / 限流 / 网络异常）→ 自动降级到本地规则引擎
- `llm.opencode_fallback` 默认 `false`（避免 opencode 额度耗尽时再空等 45 秒）；如需把 opencode 作为第 4 级可改为 `true`
- 想临时关闭模型链只走本地规则：把 `llm.enabled` 设为 `false`

**实测**：Key 未填时 `/analyze` 2 秒返回本地规则结果（此前走 opencode 需 46 秒空等）；模型输出已通过本地模拟验证能正确解析为分析 JSON。

**注意**：智谱免费 Flash 模型并发限制较低（约 1 并发），告警密集时可能限流——这时会自动降级到硅基流动，再不行才本地规则，不影响服务可用性。

## 文件清单（目录结构）

```
adminSystem-backend/
├── app/                          # FastAPI 后端应用包（入口：uvicorn app.main:app）
│   ├── main.py                   # 应用入口：FastAPI 实例、CORS、生命周期、路由挂载
│   ├── core/                     # 核心层
│   │   ├── config.py             # 统一配置：项目根路径 + config.json 读取
│   │   ├── auth.py               # 认证：PBKDF2 密码哈希 + HS256 JWT（零第三方依赖）
│   │   └── security.py           # 安全：JWT 鉴权依赖、IP 限流/黑名单、输入过滤、提示词防注入
│   ├── api/                      # 路由层（参数校验 + 鉴权 + 调用服务）
│   │   ├── deps.py               # 公共依赖导出（require_* / check_rate_limit）
│   │   └── v1/
│   │       ├── router.py         # 路由汇总（路径与旧版一致，无 /v1 前缀）
│   │       ├── info.py           # GET / 、GET /health
│   │       ├── auth.py           # POST /login、GET /me
│   │       ├── analyze.py        # GET/POST /analyze
│   │       ├── admin.py          # GET /config、/users、/blacklist
│   │       ├── events.py         # GET /events（SSE 实时推送）
│   │       └── web.py            # GET /web（静态控制台托管）
│   ├── models/schemas.py         # Pydantic 请求/响应模型
│   ├── services/                 # 业务服务层
│   │   ├── collector.py          # collect.sh 状态采集（API 与监控器共用）
│   │   ├── analysis.py           # 分析编排：多级降级调度、结果规范化、落库
│   │   ├── opencode.py           # opencode 只读调用、输出解析、错误分类、熔断
│   │   └── llm_client.py         # 多级降级 LLM 客户端（智谱→硅基，urllib 零依赖）
│   ├── db/database.py            # 数据访问层：连接、RBAC、记录写入、限流计数
│   └── monitor/                  # 后台监控器
│       ├── bus.py                # 事件总线（SSE 订阅者广播）
│       ├── sampler.py            # 进程/端口/网卡/日志采样
│       ├── service.py            # 监控主循环：突变检测、快照、5 秒状态推送、告警
│       └── disk_cleanup.py       # 磁盘可删除文件候选扫描（只列出不删除）
├── web/index.html                # 单页控制台前端（同源托管）
├── config.json                   # 阈值/限流/数据库/LLM Key/opencode 路径等配置
├── schema.sql                    # 10 张表建表 SQL + RBAC 初始数据
├── collect.sh                    # 状态采集脚本
├── start.sh                      # 启动/重启脚本（uvicorn app.main:app）
├── install_db.sh / check_env.sh / restart_verify.sh
├── migrate_auth.py               # 一次性迁移：users 表加 password_hash 并初始化密码
├── opencode.json                 # V1 只读权限配置模板（保留备查）
├── api_keys.json                 # 旧版静态密钥文件（已弃用）
└── README.md / SYSTEM_DESIGN.md  # 项目文档
```

| 路径 | 说明 |
|---|---|
| `app/main.py` | FastAPI 入口：应用实例、CORS、生命周期（启动监控与清理任务）、路由挂载 |
| `app/core/config.py` | 统一配置入口：项目根路径常量 + config.json 读取 |
| `app/core/auth.py` | 认证模块：PBKDF2 密码哈希 + HS256 JWT 签发/解析（零第三方依赖） |
| `app/core/security.py` | 安全模块：JWT 鉴权依赖、IP 限流/黑名单、输入过滤、提示词防注入 |
| `app/api/deps.py` + `app/api/v1/*` | 路由层：鉴权依赖复用与各业务接口（info/auth/analyze/admin/events/web） |
| `app/models/schemas.py` | Pydantic 请求/响应模型（Issue/Analysis/AnalyzeResponse/LoginRequest/HealthResponse） |
| `app/services/collector.py` | 状态采集：执行 collect.sh 并解析 JSON |
| `app/services/analysis.py` | 分析编排：多级降级调度、结果规范化、落库 |
| `app/services/opencode.py` | opencode 只读调用（超时 kill、错误分类、额度熔断）与输出解析 |
| `app/services/llm_client.py` | 多级降级 LLM 客户端：OpenAI 兼容直连（标准库 urllib，零依赖），按配置顺序尝试智谱/硅基，含 JSON 提取与错误分类 |
| `app/db/database.py` | 数据库访问层：连接、登录查询、角色权限查询、三类记录写入、限流计数 |
| `app/monitor/bus.py` | 内存事件总线：SSE 订阅者队列广播 |
| `app/monitor/sampler.py` | 采样工具：进程表、端口连接、网卡流量、最近日志 |
| `app/monitor/service.py` | 后台监控器：2 秒采样、突变检测（含磁盘）、突增进程识别（低水位基线）、快照、5 秒状态推送、告警异步分析 |
| `app/monitor/disk_cleanup.py` | 磁盘告警时扫描可删除文件候选（日志/缓存/临时文件，只列出不删除，标注安全等级） |
| `web/index.html` | 单页控制台前端：登录、状态、分析、SSE 告警，无第三方依赖 |
| `migrate_auth.py` | 一次性迁移：users 表加 password_hash 列并初始化密码 |
| `collect.sh` | 状态采集脚本（host/cpu/memory/disk/network/进程/服务/loadavg/security） |
| `opencode.json` | V1 只读权限配置模板（保留备查；实际调用因 V1 兼容问题不加载，靠 prompt 层隔离） |
| `config.json` | 阈值/限流/数据库/opencode 二进制路径、free 模型、超时与熔断配置 |
| `schema.sql` | 10 张表的建表 SQL + RBAC 初始数据 |
| `install_db.sh` | 数据库安装脚本 |
| `api_keys.json` | 旧版静态密钥文件（已弃用，鉴权改用 Token） |
| `start.sh` | 服务启动/重启脚本 |

## 数据库表（10 张）

| 表 | 用途 |
|---|---|
| `users` / `roles` / `permissions` | RBAC 三主表 |
| `user_roles` / `role_permissions` | 用户-角色、角色-权限关联表 |
| `collect_records` | 服务器状态采集数据 |
| `analysis_records` | opencode 分析记录（含 error 分类、prompt_sha） |
| `sse_messages` | SSE 推送消息（含 client_key 脱敏、关联 analysis_id） |
| `ip_requests` | IP 请求流水（滑动窗口限流判断） |
| `ip_blacklist` | IP 黑名单（自动解封时间） |

初始账户（用户名/密码，**初始密码统一为 `Monitor@2026`，上线后立即修改**）：
- `admin` → admin 角色，拥有全部权限（含未来新增权限，代码层强制放行）
- `viewer` → 只读，可订阅 SSE 持续接收状态推送（events 权限）
- `analyst` → 可订阅状态推送并调用分析（analyze + events）

修改密码（PBKDF2 哈希）：
```bash
cd /opt/server-monitor && python3 -c "from app.core import auth; from app.db import database as db; c=db.get_conn(); cur=c.cursor(); cur.execute('UPDATE users SET password_hash=%s WHERE username=%s',(auth.hash_password('新密码'),'admin')); c.commit(); c.close()"
```

新增用户/改权限直接改数据库（新 Token 登录时会读取最新角色权限），例：
```sql
INSERT INTO users(username, password_hash, status) VALUES('bob','<用 auth.hash_password 生成>',1);
INSERT INTO user_roles(user_id, role_id) SELECT id, 3 FROM users WHERE username='bob';  -- 3=analyst
```

## 接口

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/web/`、`/web` | 无 | 单页控制台前端页面 |
| POST | `/login` | 无 | 用户名密码登录，返回 JWT（含 uid/roles/perms）和有效期 |
| GET | `/me` | 有效 Token | 查看当前用户、角色、权限 |
| GET | `/health` | 无 | 健康检查（含 database_ok） |
| GET | `/analyze?extra=` | analyze | 采集+只读分析（GET） |
| POST | `/analyze` | analyze | 采集+只读分析（POST，body `{"extra":"..."}`） |
| GET | `/events?token=` | events | SSE 订阅：每 5 秒 `type=status` 状态推送 + 突变告警（EventSource 用 query token） |
| GET | `/config` | config | 查看配置（数据库密码脱敏） |
| GET | `/users` | config | 用户列表 |
| GET | `/blacklist` | config | IP 黑名单 |

鉴权：先 `POST /login` 拿 `access_token`，后续请求带 `Authorization: Bearer <token>`；SSE 的 EventSource 无法设头，用 `?token=<token>` 查询参数。Token 有效期 24 小时（config.json 的 `auth.token_ttl_sec`），内含用户 ID、用户名、角色、权限和过期时间。

## 安全设计

### 1. 登录 JWT + RBAC（MySQL 驱动）
- `POST /login` 校验用户名密码（PBKDF2-SHA256，12 万轮随机盐），签发 HS256 JWT。
- Token payload 含 `uid`（用户 ID）、`sub`（用户名）、`roles`、`perms`、`exp`；无状态校验，不查库。
- 用户/角色/权限存在 MySQL；**admin 角色在代码层强制拥有全部权限**，不依赖 role_permissions 配置。
- `status` 权限标识保留在权限表中但已无对应接口；服务器状态改由 `events` 权限下的 SSE 推送下发。
- 无 Token / Token 无效或过期 → 401，角色权限不足 → 403；`/login` 单独限流 20 次/60 秒防暴破。

### 2. opencode 只读模式（防工具滥用）
- `opencode.json` 显式 `deny` 所有 action（shell/edit/read/glob/grep/webfetch/websearch/skill/subagent/question/execute/external_directory）。
- 调用时**不加 `--auto`**，避免自动批准任何权限请求。
- 提示词明确声明"无工具权限，只基于数据区推理"，用户输入放进 `<untrusted_data>` 隔离区。
- 输入过滤：长度限制、危险模式黑名单、零宽/双向控制字符清除、Unicode 归一化。

### 3. opencode 超时/异常降级 + 熔断
所有失败都归为明确类型并落库，接口始终返回有效 JSON：

| 场景 | source | 处理 |
|---|---|---|
| 免费额度耗尽 / 启动失败 | `quota_exhausted` | 快速降级 + 5 分钟熔断（期间直接降级，不再卡等） |
| 分析超时（工具卡死/网络慢） | `timeout` | kill 整个进程组（含 shell+opencode 孙进程）+ 降级 + 熔断 |
| 网络异常 | `network_error` | 降级 |
| 工具被拒 | `tool_blocked` | 降级 |
| 正常但解析失败 | `fallback` | 本地规则分析 |

> 最终方案已切到 V1 + 免费模型 `opencode/deepseek-v4.1-flash-free`，实测 `/analyze` 返回 `source=opencode` 的真实 AI 分析。若将来再次遇到额度耗尽或启动失败，会自动降级并标注 `quota_exhausted`，接口始终可用。

### 5. 多级免费模型降级链（当前主链路）
- 链路：`llm.providers` 顺序调用 →（可选）opencode → 本地规则分析。`opencode_fallback=false`，避免免费额度耗尽后空等。
- 主模型：智谱 `glm-4.7-flash`（OpenAI 兼容接口，`thinking` 已关闭），正常单次要 3~7 秒。
- 备模型：硅基流动 `Qwen/Qwen3-8B`（`enable_thinking=false`），偶发 5~30 秒。
- 限流应对：HTTP 429 自动等待 1.5 秒重试一次；仍失败立即降级下一级。
- 超时：智谱 15 秒 / 硅基 30 秒；两级都失败时回退本地规则分析，接口始终可用。
- 实测（8 次连续调用）：7 次拿到真实模型 JSON（智谱 3 次 + 硅基 4 次），1 次双超时走本地兜底；智谱约 40% 概率触发免费额度 429，属平台限流而非 Key 失效。
- 两个 Key 已写入 `config.json` 的 `llm.providers[].api_key`（文件权限 600），未在日志与前端回显。

### 6. IP 限流黑名单（防 DDoS）
- 内存滑动窗口（主判断）+ `ip_requests` 表留痕（审计）。
- 默认阈值（避免误伤正常请求）：60 秒窗口内 `/config` 等普通接口 120 次、`/analyze` 30 次、`/events` 20 次、`/login` 20 次；超限封禁 300 秒并写入 `ip_blacklist`，到期自动解封。
- 127.0.0.1 等在白名单。
- 实测：连续请求在第 6 次触发 429→403，解封后恢复 200。

## 突变检测阈值（config.json thresholds）
| 指标 | 阈值 | 说明 |
|---|---|---|
| cpu | 瞬时 ≥80% 且较基线涨 30 点；或 ≥90% 持续 3 次 | 双条件触发 |
| memory | 1 分钟涨 15 个百分点；或可用内存 <10% | 相对突变 |
| port_traffic | 80/8000 连接数涨 2 倍且 ≥100；或网卡流量增 ≥1MB 且 ≥100 连接 | 端口异常 |
| disk | 挂载点使用率 ≥85%；或 inode 使用率 ≥85% | 新增，触发时附可删除文件候选 |

- 连续确认 2 次（debounce）+ 冷却期 300 秒防抖动；配置文件变更自动热加载，调阈值无需重启。
- 突增进程用"低水位基线"识别：每个 PID 记录近期最小 cpu/rss，突增=当前-基线，新进程基线为 0；基线每 180 秒重置，避免陈旧误报。
- 磁盘可删除文件由 `app/monitor/disk_cleanup.py` 扫描 /var/log、/tmp、/var/tmp、/var/cache 等，标注 safe/review 安全等级，**只列出不删除**，清理前需人工确认。

## 验证结果（v3.2）
- 登录 Token：admin 登录成功、JWT 含 uid=1/roles=[admin]/4 项权限、错误密码 401、无 Token 401 ✅
- RBAC：admin 调 `/config` 200、viewer 调 `/analyze` 403 ✅
- 状态推送：`/status` 已移除（404），SSE 每 5 秒收到 `type=status` 事件（13 秒 3 条），落库 `collect_records.source=sse` 间隔严格 5 秒，状态流不写 `sse_messages` ✅
- SSE：Bearer Token 换成 `?token=` 后连接成功并收到 connected 事件 ✅
- 前端：登录表单、Token 恢复、登出、401 自动失效均已接入 ✅
- 输入过滤：注入语句 400 ✅
- opencode 只读：额度耗尽场景 3 秒识别降级 + 熔断 1 秒降级，均落库 ✅
- 三张表落库：collect_records / analysis_records / sse_messages 均正常写入 ✅
- IP 限流：阈值触发 429/403 + 自动解封 ✅
- SSE：鉴权 401/200、connected 消息落库、client_key 脱敏 ✅
- 并发采集：修复 `set -euo pipefail` 导致的 SIGPIPE 误判（8 并发全部 rc=0）✅
- 磁盘告警：临时调低阈值触发，`sse_messages` 收到 `metrics=[disk]`，快照含 3 个可删除文件（77MB）清单 + AI 建议 ✅
- CPU/内存告警：4 个 yes + 2.5GB 压测，告警快照 `surging_processes` 正确点名 yes 进程（+97 点）与 python3（+2565MB）突增 ✅
- 告警异步化：修复 opencode 挂起阻塞采样循环的缺陷（AI 改后台任务 + 进程组 kill），修复后连续 5 次告警稳定触发 ✅
- 免费模型链路：智谱 Key 直连成功（约 2 秒返回中文 JSON）；模拟主模型 401 后自动降级到硅基流动成功；端到端 `/analyze` 落库 `source=glm-4.7-flash` 与 `source=qwen3-8b-siliconflow` 均为真实模型输出 ✅

## 待办 / 建议
- **上线后立即修改三个默认账户的密码**（初始统一 `Monitor@2026`）。
- `auth.secret` 存在 config.json（权限 600），泄露即可伪造 Token；生产建议换强随机值并妥善保管，修改后所有旧 Token 立即失效。
- 数据库密码当前明文存 config.json，生产建议用环境变量。
- 服务为 nohup 启动，服务器重启后需手动 `bash start.sh`；如需开机自启可配 systemd。
- Token 无状态，改密码后旧 Token 仍有效至过期（24 小时）；需立即失效可修改 `auth.secret`。
