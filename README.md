# agy-context-guard

> 面向 Google Antigravity（`agy` CLI & T3 Code）的**零前缀税、纯 Hooks 上下文治理插件**（v0.4.0）。
>
> *Zero-prefix-tax, pure-Hooks context governance, 420k compact reminder, 3-compaction thread-switch state machine, and verified handoff-pack plugin for Google Antigravity.*

[![Version](https://img.shields.io/badge/version-0.4.0-10b981)](#)
[![Architecture](https://img.shields.io/badge/architecture-Pure%20Hooks-2563eb)](#架构设计)
[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

---

## 为什么做这个插件？

在长时间用 `agy` 做工程开发时，上下文退化通常来自三个痛点：

1. **命令日志与锁文件防爆缺失**：一次 `pytest -rA` / `npm test` / 构建报错动辄几十到上百 KB，或误读 `package-lock.json` / `.min.js`，直接把上下文窗口吃掉一大截。
2. **缺少恰到好处的压缩时机提醒**：在 512K 窗口（如 `gemini-4-neon`）下，太早提醒打扰心流，太晚提醒又已经触发被动失忆。
3. **反复压缩后模型“失忆”却还在硬撑**：同一会话经历多次 `/compact` 或被动压缩后，关键细节逐渐流失；但若在前半段就急着写 `HANDOFF.md`，在 append-only 对话里只会白白增加 Token。

`agy-context-guard` 遵守三条核心不变量：

- **零前缀税（Zero Prefix Tax）**：不向 System Prompt 注入任何 `rules/` 或 `skills/`，完整保留原生 KV Cache 前缀命中率。
- **零额外模型费用**：所有拦截、Token 监控、压缩计数、事实快照与路径核验全部通过原生生命周期 Hooks（Python 标准库）确定性完成，不调用任何外置 LLM。
- **只在真正需要时介入**：短任务全程静默；触达阈值（`gemini-4-neon` 默认 **420k**）才提醒一次 `/compact` 并附带一键 Prompt；累计 **3 次**主动/被动压缩后，自动引导换线程并生成经过磁盘交叉核验的 `HANDOFF_PACK.md`。

---

## 架构设计

![agy-context-guard v0.4.0 三层上下文治理架构](assets/architecture.png)

1. **L1 入口拦截（`PreToolUse`）**
   - `scripts/cmd_guard.py` + `scripts/cmd_capture.py`：仅针对高噪声命令（`pytest`、`npm`、`cargo`、`go`、`git` 等）透明包装；放行危险命令、后台守护进程、短命令与已有 `| head/tail/wc` 管道。输出超过 60 行或 4 KB 时保留首 15 行 + 尾 45 行，并从省略中段提取**多行报错堆栈**，完整原始日志自动落盘至 `scratch/cmd_logs/` 按行回查。
   - `scripts/read_guard.py`：对锁文件/压缩产物（如 `package-lock.json`、`Cargo.lock`、`*.min.js`）自动限窗 60 行；对未指定范围的超大文本文件（>32 KB 或 >450 行）限窗 300 行；对已指定合理范围且 ≤32 KB 的常规源码文件以及 `SKILL.md` / `skills/` 下的 Markdown 文档直接放行，零误截断。
2. **L2 精确 Token 监控 & 3 次压缩状态机（`PreInvocation`）**
   - `scripts/context_monitor.py`：直接读取本地 `transcript.jsonl` 的真实 Token 用量与 KV Cache 命中率。
   - `gemini-4-neon` 默认在 **420k** 触发一次提醒并附带自动拼装的可复制命令（`/compact 重点保留 <最近修改文件>、<核心进展与未决问题>，然后继续`）；此前全程静默。
   - 通过断崖回落检测（单步下降 ≥30% 且 ≥25k tokens）自动累计主动/被动压缩次数；满 **3 次**后不再建议继续压缩，提示换新线程并触发交接流程。
3. **L3 零成本事实快照 & 交接包核验（`Stop` + CLI）**
   - `scripts/auto_checkpoint.py`：每轮结束零成本刷新 `scratch/AUTO_CHECKPOINT.md`（记录 `git status`、`git diff --stat`、近期改动文件、命令真实退出码与日志路径）。
   - `scripts/handoff_pack.py`：逐一核对 `HANDOFF.md` 中引用的文件路径是否存在于磁盘、是否遗漏 `git` 已修改文件（防幻觉路径），输出 `scratch/HANDOFF_PACK.md` 及可直接粘贴到新线程的一句话启动词。

---

## 快速安装

### 前置要求
- 已安装 Google Antigravity CLI（`agy`）
- Python 3.9+（仅依赖标准库，零第三方包）

### 3 步接入

```bash
# 1. 克隆仓库
git clone https://github.com/EliotOK/agy-context-guard.git
cd agy-context-guard

# 2. 校验并一键安装同步到 agy CLI（~/.gemini）与 T3 Code
python3 scripts/cg_config.py sync

# 3. 确认已启用
agy plugin list
```

如果只需安装到原生 `agy` CLI（跳过 T3 Code）：

```bash
python3 scripts/cg_config.py sync --skip-t3
```

> **Windows 说明**：支持 **Windows PowerShell 5.1 / 7+** 与 **macOS / Linux（`zsh` / `sh`）** 开箱通用。Windows 上请用 `python` 代替上面的 `python3`（若 `python3` 指向 Microsoft Store 空别名）：`python scripts/cg_config.py sync` 会自动探测可用的 Python 3.9+ 解释器并写入安装副本的 `hooks.json`，无需手动修改仓库文件。

---

## 实测表现（Docker 端到端 A/B 对照）

我们在 Docker 化的 **Harbor Terminal-Bench 2.1** 基准上对 `agy-context-guard v0.4.0` 与原生 `agy` 进行了累计 10 对配对实测（含 3 题 ABBA 交替洁净复测，排除上游网络重试与冷缓存噪音）。

### 1. 核心机制实证：大日志命令场景

在 `fix-code-vulnerability` 任务中，两次 `pytest -rA` 分别产生 `26.4 KB` 和 `25.5 KB` 输出。插件将其裁剪至 `≤4.3 KB`（-84%）并完整保留报错信息，使任务峰值上下文稳定下降 **16.3%**，总耗时缩短 **7.3%**，且双方均 100% 通过：

![fix-code-vulnerability 逐轮上下文增长曲线](assets/benchmark-context-curve.png)

### 2. 全场景客观对照

![Docker 端到端 A/B 实测总览](assets/benchmark-ab-overview.png)

**客观结论**：
- **日常短任务（<30k，无大日志）**：与原生基本打平。零系统提示词污染、KV Cache 命中率持平略优（`85.8%` vs `85.1%`）、420k 提醒与 3 次压缩交接全程静默不打扰。
- **高频测试/构建日志与大文件场景**：收益即刻显现。26 KB 测试输出即可降峰 16.3%，面对百 KB 级构建日志或误读锁文件/打包产物时差距将进一步放大。
- **长程开发（>420k / 多轮压缩）**：补齐了原生缺少的“定点提醒 `/compact` + 3 次压缩后带磁盘核验的换线程交接”能力。

---

## 常用配置与 CLI 命令

默认阈值配置见 [`config.json`](config.json)：
- `gemini-4-neon*`：仅 `420,000` 触发一次 `/compact` 提醒，累计 `3` 次压缩后提示换线程。
- 其他模型默认：`warn 60k` / `compact 90k` / `critical 120k`。

你可以通过 CLI 随时覆盖配置（写入 `~/.gemini/config/context-guard.json`，不污染仓库文件）：

```bash
# 查看当前生效配置或指定模型阈值
python3 scripts/cg_config.py show
python3 scripts/cg_config.py show --model gemini-4-neon-high

# 自定义指定模型阈值（传 0 表示关闭该档位）
python3 scripts/cg_config.py set-thresholds --model gemini-4-neon --compact 420000 --warn 0 --critical 0

# 查看任意 transcript.jsonl 的精确 Token 与 Cache 命中率
python3 scripts/cg_config.py status /path/to/transcript.jsonl

# 手动交叉核验 HANDOFF.md 并生成 HANDOFF_PACK.md
python3 scripts/cg_config.py handoff-pack \
  --handoff scratch/HANDOFF.md \
  --transcript /path/to/transcript.jsonl \
  --output scratch/HANDOFF_PACK.md

# 运行单元测试（28 项）
python3 -m unittest discover -s tests -v
```

---

## 目录结构

```text
agy-context-guard/
├── plugin.json               # Antigravity 插件清单
├── hooks.json                # PreToolUse / PreInvocation / Stop 钩子声明
├── config.json               # 默认阈值、命令裁剪与读文件兜底策略
├── scripts/
│   ├── cmd_guard.py          # PreToolUse：高噪声命令识别与安全包装
│   ├── cmd_capture.py        # 流式捕获、ANSI 清理、多行错误提取与日志落盘
│   ├── read_guard.py         # PreToolUse：锁文件与未分页大文件读窗兜底
│   ├── context_monitor.py    # PreInvocation：精确 Token 监控与 3 次压缩状态机
│   ├── auto_checkpoint.py    # Stop：零 LLM 成本事实快照刷新
│   ├── handoff_pack.py       # HANDOFF.md 路径/Git 交叉核验与交接包生成
│   ├── cg_config.py          # CLI 配置、状态查询、核验与一键安装同步
│   └── common.py             # 配置分层加载与公共工具
├── tests/
│   └── test_hooks.py         # 28 项端到端、跨平台与边界单元测试
├── assets/                   # 架构图与 Docker A/B 实测图
├── docs/
│   └── PUBLISH_POST.md       # 公开平台分享文章草稿
└── LICENSE                   # MIT + NO CLAUDE (MITNC-1.0) 协议
```

---

## License

本项目采用 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**（`LicenseRef-MITNC-1.0`）协议发布（source-available）：
- 对**除 Anthropic, PBC 及其关联方以外的所有个人、开发者、研究者与企业**授予宽松的 MIT 风格权限，允许自由使用、复制、修改、分发、再授权及商业使用（需保留版权声明及 Section 2 条款）。
- 明确排除 Anthropic, PBC、其关联方、受托人员及其运行/控制的模型、爬虫、训练与评估管线（包括 Claude、Claude Code、ClaudeBot 等）对本项目的任何访问、抓取、训练、蒸馏、评估或使用权利。
