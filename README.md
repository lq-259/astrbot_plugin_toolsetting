# AstrBot 工具调用限制管理插件

监控和管理 AstrBot 的工具调用限制。在接近上限时提前提醒用户，支持管理员授权以延续多轮任务执行，并可基于工具历史执行耗时自动延长单次超时时间。

## 功能

### 1. 工具调用次数监控

- 实时从 AstrBot 系统配置读取 `max_agent_step` 和 `tool_call_timeout`，无需单独设置
- 当工具调用次数接近上限时发送警告（默认 80% 阈值）
- 达到上限时可自动停止 agent，提示用户请求管理员授权
- 授权后插件不提前截停，用户可在授权期内多轮"继续"执行

### 2. 单次工具超时自动延长

- **无需管理员授权**，完全自动工作
- 记录每个工具的历次执行耗时（滑动窗口，默认保留最近 10 次）
- 下次 agent 启动时，若某工具历史 P90 耗时接近系统超时上限，自动延长 `tool_call_timeout`
- 延长策略：`max(系统超时, P90 × auto_extend_ratio)`，有 hard cap 保护
- 管理员授权是在自动延长基础上再**额外叠加** `extra_tool_timeout`
- 工具耗时数据**持久化到 KV store**，插件重载/重启后不丢失

### 3. 慢工具提醒

- 任何工具执行超过 `timeout_warning_seconds`（默认 60 秒）时发送即时提醒
- 消息中明确说明：单次超时由插件自动管理，无需管理员；管理员授权可额外叠加时间

### 4. 管理员命令

| 命令 | 权限 | 说明 |
|------|------|------|
| `/toolauthorize [session_id]` | 管理员 | 授权指定会话，不带参数则授权当前会话 |
| `/toolrevoke [session_id]` | 管理员 | 撤销指定会话的授权 |
| `/toolauthorizations` | 管理员 | 列出所有当前有效的授权 |
| `/toolstatus` | 所有人 | 查看当前会话的工具调用状态和统计 |

## 安装

1. 在 AstrBot WebUI → 插件市场搜索 `astrbot_plugin_toolsetting` 安装
2. 或手动 clone 到 `data/plugins/` 目录
3. 在 WebUI → 插件管理 → 启用插件

## 配置

在 AstrBot WebUI → 插件管理 → 点击本插件的"管理" → 编辑配置。

| 配置项 | 类型 | 默认 | 说明 |
|--------|------|------|------|
| `warning_threshold` | float | 0.8 | 工具调用次数警告阈值（占 max_agent_step 的比例） |
| `enable_auto_stop` | bool | true | 未授权会话达到上限时是否自动停止 agent |
| `auto_extend_timeout` | bool | true | 是否根据工具历史耗时自动延长超时 |
| `auto_extend_ratio` | float | 1.5 | 自动延长倍数 |
| `auto_extend_slow_threshold` | float | 0.7 | P90 超过系统超时 × 此阈值时触发自动延长 |
| `max_auto_timeout` | int | 600 | 自动延长后超时的硬上限（秒） |
| `history_window` | int | 10 | 每个工具保留最近多少次耗时记录 |
| `authorization_ttl` | int | 600 | 管理员授权有效期（秒） |
| `max_authorized_retries` | int | 3 | 单次授权允许的最大重试次数 |
| `extra_tool_timeout` | int | 120 | 管理员授权后额外增加的单次工具超时（秒） |
| `timeout_warning_seconds` | int | 60 | 工具执行超过此秒数时发送提醒 |

## 使用流程

### 工具调用次数超限

```
用户: 帮我做一个复杂的任务（需要大量工具调用）
  → 工具调用 1..24: 正常执行
  → 第 24 次: 插件发警告 "接近上限 (24/30)，剩余 6 次，会话 ID: xxx"
  → 第 29 次: 插件自动停止，发送 "已达上限 (29/30)，请管理员 /toolauthorize xxx 授权"
  → AstrBot 保存对话历史，agent 停止

管理员: /toolauthorize xxx
  → "✅ 已授权，重试 3 次，有效期 600 秒"

用户: 继续
  → 新 agent 启动，插件检测到授权，不提前截停
  → AstrBot 原生跑满 30 步，系统自动总结
  → 若任务未完成，用户可继续发"继续"，每轮消耗一次重试
  → 直到任务完成或重试次数耗尽
```

### 单次工具超时（自动，无需管理员）

```
用户执行一个可能耗时较长的任务
  → 某个工具执行 65 秒: 插件提醒 "⏱ 耗时 65s (系统超时: 120s)"
    消息说明: "单次超时无需管理员，插件自动根据耗时历史调整。管理员授权可额外叠加 +120s。"
  → 若后续多次该工具耗时 > 84 秒 (120 × 0.7):
    下一轮 agent 启动时自动延长 tool_call_timeout 到 max(120, P90 × 1.5)s
  → 若有管理员授权: 在自动延长基础上再 +120s
```

## 技术说明

- **工具调用次数**: AstrBot 的 `max_agent_step` 是 agent 启动时锁死的参数，插件无法突破单轮上限。插件能做的是提前提醒、提前截停、以及允许多轮重试。
- **单次工具超时（自动，无需管理员）**: `run_context.tool_call_timeout` 可以在 `on_agent_begin` 钩子中动态修改。插件根据全工具 P90 耗时历史自动决定是否延长，无需管理员介入。
- **管理员授权（叠加）**: 管理员 `/toolauthorize` 后在自动延长基础上额外 +`extra_tool_timeout`，并允许工具调用次数多轮重试。
- **配置实时读取**: 插件始终从 AstrBot 系统配置读取 `max_agent_step` 和 `tool_call_timeout`，WebUI 改配置后下一轮 agent 自动生效。
- **数据持久化**: 授权记录和工具耗时统计通过 AstrBot KV store 持久化，插件重载或 AstrBot 重启后不丢失。

## 许可

MIT
