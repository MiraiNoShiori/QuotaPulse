# QuotaPulse

<p align="center">
  <strong>面向 Antigravity 的死人开关式实时额度看门狗、软着陆停手总结与零人工自动续跑插件</strong>
</p>

<p align="center">
  <a href="https://github.com/MiraiNoShiori/QuotaPulse/actions/workflows/ci.yml">
    <img src="https://github.com/MiraiNoShiori/QuotaPulse/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/github/license/MiraiNoShiori/QuotaPulse" alt="License">
  </a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-zero%20stdlib%20only-brightgreen" alt="Zero Dependencies">
</p>

<p align="center">
  <a href="./README.md">English</a> | 简体中文 | <a href="./CHANGELOG.md">更新日志</a>
</p>

---

**QuotaPulse**（Antigravity 插件名 `quota-guard`）用于守护长时间运行的智能体任务，防止在 5 小时或周额度耗尽时中途崩溃或丢失上下文。

后台看门狗通过官方 `agy usage --json`（**0 Token 消耗**）持续获取真实剩余额度与精确重置时间，并周期性续签带 TTL 的心跳租约。一旦剩余额度跌破设定阈值，或看门狗心跳信号消失，生命周期钩子会立刻锁定高耗工具，引导智能体用最后一点缓冲额度写好断点进度总结并体面停手；随后按精确 `reset_time` 智能退避休眠，待额度恢复后自动通过 `agentapi` 唤醒原会话继续干活（上下文超过 `150,000` tokens 时自动前置 `/compact` 压缩），全程无需人工输入“继续”。

## 核心亮点

- **零 Token 真实百分比与精准重置时间**：直接解析 `agy usage --json` 返回的高精度 `remaining_fraction` 与 UTC `reset_time`，同时覆盖 `Gemini Models`（`gemini-5h` / `gemini-weekly`）与 `Claude and GPT models`（`3p-5h` / `3p-weekly`）。
- **死人开关心跳租约（Dead-Man's Switch）**：每 `120s` 续签 `~/.gemini/quota-guard/lease.json`（TTL `360s`）。额度触底或监控意外停摆时，允许工作信号自动消失。
- **两级软着陆保护（`DRAIN` -> `HARD_STOP`）**：
  - **软停阈值（`5h <= 10%` 或 `周 <= 2%`）**：`PreToolUse` 立即拦截业务代码改动、长命令与新子智能体派发，仅放行只读工具和写入 `QUOTA_RESUME_SUMMARY_<id>.md`；`PreInvocation` 给主会话最多 2 轮（子智能体 1 轮）完成进度总结并体面结束。
  - **硬停底线（`5h <= 4%` 或 `周 <= 1%`）**：`PreInvocation` 直接返回 `terminationBehavior: "terminate"` 立刻硬停，保住最后缓冲额度。
- **迟滞防抖与暂停期智能退避**：暂停后需回升至 `5h >= 25%` 且 `周 >= 10%` 才恢复，避免临界点反复横跳；暂停期内依据 `reset_time` 自动跳过探测，临近重置前 2 分钟才恢复高频检查。
- **零人工自动续跑 + 超 150k 自动 `/compact`**：恢复并确认根会话处于 `IDLE` 后，按重置周期幂等执行一次 `agentapi send-message --as-user`；当 `transcript.jsonl` 活跃上下文 `>= 150,000` tokens 时自动前置 `/compact` 单轮完成压缩与续跑。
- **纯 Python 标准库、零第三方依赖**：支持 Windows（`msvcrt`）、macOS 与 Linux（`fcntl`），内置原子安装/卸载器与隔离自检。

## 系统架构

```mermaid
flowchart LR
    AGY["agy usage --json (0 tokens)"] --> WD["quota_watchdog.py (定时 Sidecar / 守护进程)"]
    WD -->|每 120s 续签, TTL 360s| LEASE[("~/.gemini/quota-guard/lease.json")]
    LEASE --> HOOK["quota_hook.py (SessionStart / PreInvocation / PreToolUse / Stop)"]
    HOOK -->|DRAIN: 锁高耗工具, 引导写断点总结| AGENT["Antigravity 主会话与子智能体"]
    HOOK -->|Stop: 登记 PAUSED_AWAITING_RESUME| SESS[("~/.gemini/quota-guard/sessions.json")]
    SESS --> WD
    WD -->|按 reset_time 退避, 核对 IDLE 与 150k 阈值| API["agentapi send-message --as-user"]
    API -->|/compact + AUTO-RESUME| AGENT
```

## 环境要求

- 本机已安装 **Antigravity**、已登录官方 `agy` CLI（`agy usage --json` 可正常输出）及 `agentapi`。
- **Python 3.9+**（仅用标准库，无需 `pip install`）。

## 快速开始

> [!IMPORTANT]
> 为防止首次安装尚未启用后台看门狗就被 6 分钟租约误锁对话，新安装的默认状态为 **`armed = false`**。请按以下 3 步顺序开启。

### 1. 安装插件与定时看门狗配置

```bash
git clone https://github.com/MiraiNoShiori/QuotaPulse.git
cd QuotaPulse

# Windows (PowerShell)
python -X utf8 scripts/install_plugin.py

# macOS / Linux（自动检测本机 IANA 时区，也可通过 --cron-tz Asia/Shanghai 指定）
python3 -X utf8 scripts/install_plugin.py
```

脚本会原子安装插件到 `~/.gemini/config/plugins/quota-guard/`，并写入定时自动化配置 `~/.gemini/config/sidecars/quota-guard-watchdog/sidecar.json`（按 Antigravity 安全规范初始为**禁用**状态）。

### 2. 启用后台看门狗

- **推荐方式（Antigravity 定时自动化）**：在 Antigravity 的 **Automations** 面板中找到 **`Quota Guard Watchdog`** 点击 **Enable**（每 2 分钟自动执行一次）。
- **备选方式（独立前台守护进程）**：
  - Windows：`.\scripts\start_watchdog.ps1`
  - macOS / Linux：`bash scripts/start_watchdog.sh`

### 3. 武装保护并自检

确认看门狗已启用运行后，执行 `arm` 正式武装：

```powershell
# Windows (PowerShell)
python -X utf8 "$HOME\.gemini\config\plugins\quota-guard\scripts\quota_ctl.py" arm
python -X utf8 "$HOME\.gemini\config\plugins\quota-guard\scripts\quota_ctl.py" status
python -X utf8 "$HOME\.gemini\config\plugins\quota-guard\scripts\quota_ctl.py" doctor
```

macOS / Linux 将 `python` 替换为 `python3`、`"$HOME\..."` 替换为 `~/.gemini/...` 即可。

## 默认阈值与配置

运行态数据统一保存在 `~/.gemini/quota-guard/`（`config.json`、`lease.json`、`sessions.json`、`events.jsonl`、`watchdog.log`），与源码完全隔离。

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `armed` | `false` | 首次安装安全默认值，启用看门狗后执行 `quota_ctl.py arm` 开启 |
| `stop_5h_pct` | `10.0%` | 5h 额度软停阈值（进入 `DRAIN` 软着陆总结） |
| `hard_stop_5h_pct` | `4.0%` | 5h 额度硬停底线（直接 `terminationBehavior: "terminate"`） |
| `resume_5h_pct` | `25.0%` | 5h 额度迟滞恢复阈值（回升至此才自动续跑） |
| `stop_weekly_pct` | `2.0%` | 周额度软停阈值（硬停 `<= 1.0%`，恢复 `>= 10.0%`） |
| `compact_token_threshold` | `150,000` | 自动唤醒时若活跃上下文 `>= 150k` tokens，自动前置 `/compact` |
| `poll_interval_sec` | `120` | 活跃期轮询间隔（秒）；暂停期按 `reset_time` 自动退避 |
| `lease_ttl_sec` | `360` | 死人开关心跳租约有效期（秒） |

### 常用运维命令（`quota_ctl.py`）

```bash
# 查看实时剩余百分比、本地重置时间、租约 TTL 与待续跑队列
python3 -X utf8 scripts/quota_ctl.py status [--json]

# 立即手动触发一次 agy usage --json 实时探针（0 tokens）
python3 -X utf8 scripts/quota_ctl.py probe

# 开启 / 临时解除拦截（disarm 后钩子立刻静默放行）
python3 -X utf8 scripts/quota_ctl.py arm
python3 -X utf8 scripts/quota_ctl.py disarm

# 自定义阈值（支持 --group gemini|3p）
python3 -X utf8 scripts/quota_ctl.py config \
  --stop-5h 10 --hard-stop-5h 4 --resume-5h 25 \
  --stop-weekly 2 --compact-tokens 150000

# 排除单个会话的自动续跑
python3 -X utf8 scripts/quota_ctl.py watch <conversation-id> --disable

# 全链路自检（加 --offline 跳过实机 agy CLI 探测）
python3 -X utf8 scripts/quota_ctl.py doctor [--offline]
```

## 开发与测试

```bash
# 运行完整单元测试与端到端模拟套件（零外部副作用）
python3 -X utf8 -m unittest discover -s tests -v

# 运行离线钩子协议与工具门控自检
python3 -X utf8 scripts/quota_ctl.py doctor --offline
```

## 卸载

```bash
python3 -X utf8 scripts/quota_ctl.py disarm
python3 -X utf8 scripts/install_plugin.py --uninstall
```

卸载脚本会安全清理插件目录与定时 Sidecar，并保留 `~/.gemini/quota-guard/` 下的个人配置与日志（如需彻底清除可手动删除该目录）。

## 许可证

基于 MIT License 开源，详见 [LICENSE](LICENSE)。
