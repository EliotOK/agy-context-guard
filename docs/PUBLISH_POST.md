# 我给 Google Antigravity (`agy`) 写了一个零前缀税的上下文治理插件：实测大日志降峰 16.3%，KV Cache 零损耗

> 项目地址：`https://github.com/EliotOK/agy-context-guard`（协议：MIT + NO CLAUDE / `MITNC-1.0`）

如果你日常重度使用 Google Antigravity（`agy` CLI 或 T3 Code）跑长程 Coding 任务，大概率踩过这三个坑：

1. **一条命令把上下文吃爆**：跑一次 `pytest -rA`、`npm test` 或编译报错，几十上百 KB 的日志原封不动灌进对话；或者 Agent 顺手读了个 `package-lock.json` / `.min.js`，直接吃掉几万 Token。
2. **大窗口下压缩时机不好拿捏**：在 512K 窗口（比如 `gemini-4-neon`）下，太早提醒压缩很烦人，一直不管又容易在临界点被动失忆。
3. **反复压缩后模型越来越糊涂**：同一个对话连续压缩三四次以后，早期决策和文件细节逐渐失真；但如果在前半程就让模型反复写 `HANDOFF.md`，在 append-only 的对话结构里反而只会白占 Token。

为了解决这三个问题，我写了一个纯 Hooks 插件 **`agy-context-guard`（v0.4.0）**，并在 Docker 环境里基于 **Harbor Terminal-Bench 2.1** 和原生 `agy` 做了完整的端到端 A/B 实测。

---

## 设计原则：不碰 System Prompt，不挂外置 LLM

市面上很多上下文管理方案喜欢往 System Prompt 里塞一大堆 Rules/Skills，或者在后台再调一次小模型做摘要。但这在 Coding Agent 里有两个硬伤：一是会直接破坏前缀 KV Cache（响应变慢、费用暴涨），二是引入额外的延迟和不确定性。

所以 `agy-context-guard` 从一开始就定死了三条底线：

- **纯 Hooks，零前缀税**：不注入任何 `rules/` 或 `skills/`，不改写原生系统提示词。
- **全本地确定性逻辑**：纯 Python 标准库实现，零第三方依赖，零额外 LLM 调用费用。
- **低打扰**：短任务全程静默，只在真正踩到大日志、大文件、420k 阈值或累计 3 次压缩时才精准出手。

![三层上下文治理架构](../assets/architecture.png)

### 三层机制拆解

1. **L1 入口防爆（`PreToolUse`）**
   - **高噪声命令裁剪**：只包装 `pytest`、`npm`、`cargo`、`go`、`git` 等容易刷屏的命令，直接放行危险命令、后台进程、简单短命令和已有 `| head/tail/wc` 的管道。输出超过 60 行或 4 KB 时，保留首尾并从被省略的中段**自动提取多行报错堆栈**；完整原始日志自动落盘到 `scratch/cmd_logs/`，Agent 需要时可以按行精确回查。
   - **大文件读窗兜底**：遇到锁文件或打包压缩产物自动限 60 行；未指定行范围的超大文件限 300 行；对 Agent 已明确指定合理范围且 ≤32 KB 的常规源码直接放行，绝不误截。

2. **L2 精确监控 & 3 次压缩状态机（`PreInvocation`）**
   - 直接读取本地 `transcript.jsonl` 里的精确 Token 用量（不做粗糙字符估算）。
   - `gemini-4-neon` 在抵达 **420k** 之前完全静默；触达 420k 后仅提醒一次，并自动根据当前改动文件拼好一句可直接复制的 `/compact` Prompt。
   - 通过上下文断崖回落（单步下降 ≥30% 且 ≥25k）自动识别**主动或被动压缩**。累计达到 **3 次压缩**后，不再建议继续硬压，而是提示换新线程交接。

3. **L3 零成本事实快照 & 防幻觉交接包（`Stop` + CLI）**
   - 每轮结束自动刷新 `AUTO_CHECKPOINT.md`（记录 `git status`、`git diff --stat`、近期改动文件和命令真实退出码）。
   - 换线程交接时，脚本会逐一核验 `HANDOFF.md` 中提到的文件路径是否真实存在、有没有遗漏 `git` 里已改动的文件，最终生成 `HANDOFF_PACK.md` 和一段可直接粘贴到新线程的启动词。

---

## 真机 Docker A/B 实测：不吹不黑，看真实数据

为了让结论站得住脚，我在 Docker 容器里用 **Harbor Terminal-Bench 2.1** 对原生 `agy` 和加载插件的 `agy` 跑了累计 10 对配对实测，并在修复了首轮发现的 `read_guard` 中等文件误截问题后，做了 **ABBA 交替洁净复测**（排除了上游 API 超时和服务端冷缓存干扰）。

### 核心实证：跑两次 `pytest`，峰值上下文直降 16.3%

在 `fix-code-vulnerability` 任务中，两次 `pytest -rA` 各自吐出了 `26.4 KB` 和 `25.5 KB` 的测试日志。插件把注入对话的日志压到 `≤4.3 KB`（-84%），同时保留了完整报错上下文：

- **峰值上下文**：`21,635 → 18,100 tokens`（**-16.3%**，两轮独立实测分别为 -16.0% 和 -16.3%，非常稳定）
- **端到端耗时**：`88.5s → 82.0s`（**-7.3%**）
- **任务通过率**：双方均 **100%** 一次通过

![fix-code-vulnerability 逐轮上下文增长曲线](../assets/benchmark-context-curve.png)

### 全场景客观对比：何时打平，何时明显占优？

![Docker 端到端 A/B 实测总览](../assets/benchmark-ab-overview.png)

客观来说，这套插件并不是“所有场景都能魔法提速 50%”，它的真实表现非常符合直觉：

- **短任务（<30k，没有大日志）**：基本和原生打平。纯净组通过率 `3/3 vs 3/3`，KV Cache 命中率均值 `85.8%` vs 原生 `85.1%`（**零前缀损耗**），420k 提醒和 3 压交接全程静默 0 误报。
- **高日志 / 锁文件场景**：立刻见效。26 KB 单测输出就能压下 16.3% 峰值，到了真实项目里动辄几百 KB 的编译/单测输出或误读 lockfile 时，省下的上下文会非常可观。
- **长程开发（>420k / 多轮压缩）**：把“什么时候该 `/compact`、什么时候该停下来换线程、怎么避免交接写错路径”做成确定性工作流，省心很多。

---

## 3 条命令安装体验

```bash
git clone https://github.com/EliotOK/agy-context-guard.git
cd agy-context-guard
python3 scripts/cg_config.py sync
```

同步脚本会自动跑 `agy plugin validate --strict`，并同时安装启用到原生 `agy` CLI（`~/.gemini`）和 T3 Code 的 Antigravity Provider 目录。

项目以 **MIT + NO CLAUDE (`MITNC-1.0`)** 协议发布，欢迎试用、提 Issue 或交流你在长程 Coding Agent 上下文管理上的实践！
