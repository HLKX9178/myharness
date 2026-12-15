# myharness

一个用 Python 编写的命令行 Agent 运行框架。用户指定工作目录和目标，模型决定下一步调用哪个工具。框架负责检查权限、执行工具、把结果交回模型，并保存对话，方便下次继续。

[快速开始](#快速开始) · [运行流程](#架构) · [定时任务](#定时任务) · [评测与回归](#评测与回归) · [能力边界](#能力边界)

## 从一次任务看框架

假设你希望模型在一个已有仓库中定位某次测试失败。可以先要求它阅读测试文件并解释失败条件，再让它修改实现并复查。下面几处代码分别决定了这次操作能做什么、何时结束，以及事后如何核对。

| 关注点 | 运行时行为 | 代码入口 |
| --- | --- | --- |
| 切换模型 | 将 Anthropic 和 OpenAI 兼容接口转换成统一的消息、工具调用和用量结构 | [providers](myharness/providers/) |
| 工具与权限 | 工具调用进入统一分发入口，先检查权限和重复调用，再记录执行结果 | [dispatch.py](myharness/dispatch.py) · [bootstrap.py](myharness/bootstrap.py) |
| 循环终止 | 跟踪轮数、Token 预算、连续错误和无进展状态，保留停止原因 | [loop.py](myharness/loop.py) · [guards.py](myharness/guards.py) |
| 会话恢复 | 持久化消息，压缩上下文时保留工具调用和结果的配对关系 | [session.py](myharness/session.py) · [context.py](myharness/context.py) |
| 定时执行 | 按 cron 推进触发时间，跨进程更新同一份调度文件 | [scheduler.py](myharness/runtime/scheduler.py) |
| 评测 | 在独立目录核验工具回执与文件产物，按模型统计用量 | [eval.py](myharness/eval.py) · [任务集](myharness/eval_tasks.py) |

## 环境要求

使用 Python 3.12 或更高版本，并准备一个 Anthropic 或 OpenAI 兼容端点的模型 ID 和 API Key。依赖见 [requirements.txt](requirements.txt)。首次试用建议指定一个独立的练习目录，避免操作重要文件。

## 快速开始

### 1. 安装

```bash
git clone https://github.com/HLKX9178/myharness.git
cd myharness
python -m venv .venv
```

根据终端激活虚拟环境，然后运行 `python -m pip install -r requirements.txt`。

| 终端 | 激活虚拟环境 | 首次复制配置模板 |
| --- | --- | --- |
| Windows PowerShell | `.\.venv\Scripts\Activate.ps1` | `Copy-Item .env.example .env` |
| Windows 命令提示符 | `.venv\Scripts\activate.bat` | `copy .env.example .env` |
| Windows Git Bash | `source .venv/Scripts/activate` | `cp .env.example .env` |
| Linux、macOS 或 WSL | `source .venv/bin/activate` | `cp .env.example .env` |

如果 PowerShell 限制激活脚本，可直接运行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。后续命令也可将 `python` 替换为这个解释器路径。已有 `.env` 时请保留原文件。

### 2. 配置

在仓库根目录编辑 [配置模板](.env.example) 的本地副本 `.env`。下面以 OpenAI 兼容接口为例，请替换占位值。

```dotenv
PROVIDER=openai
MODEL_ID=your-model-id
OPENAI_API_KEY=your-api-key
```

第三方端点还需按服务商要求填写 `OPENAI_BASE_URL`。使用 Anthropic 协议时，改填 `PROVIDER=anthropic`、`MODEL_ID`、`ANTHROPIC_API_KEY`，需要时再指定 `ANTHROPIC_BASE_URL`。请勿将密钥、会话记录或包含私有内容的评测报告提交到 Git。

### 3. 运行

```bash
python -m myharness
```

Windows 可双击 [run.bat](run.bat)。进入交互界面后，可以先试一次只读任务。

> 请读取 requirements.txt，按运行依赖和测试依赖分组列出包名，不要修改文件。

检查终端是否显示读取文件的工具调用及回执，再核对答案中是否识别出 `pytest`。退出后，使用 `python -m myharness --list-sessions` 查看记录，使用 `python -m myharness --resume last` 恢复会话。

回复是**流式**的：模型一开始生成就逐段打印，每条 assistant 消息各自带
`BOT >>` 前缀；工具调用与结果仍由 hook 实时显示。想关掉流式（比如排查显示
问题、或重定向到日志），加 `--no-stream`，行为回到「整轮结束后一次打印」。

### 4. 常用命令

| 命令 | 作用 |
|---|---|
| `python -m myharness` | 新建会话 |
| `--resume last` / `--resume <id>` | 恢复最近一条 / 指定会话 |
| `--list-sessions` | 列出可恢复的会话（带首条消息预览与条数） |
| `-w, --workspace <dir>` | 换工作目录，权限边界随之移动 |
| `--no-stream` | 关闭流式，整轮结束后一次打印 |
| `--list-jobs` / `--run-jobs` | 查看 / 前台运行定时任务 |

启动失败退出码为 2（配置错误、工作目录不存在、会话 ID 不存在），正常退出为 0 —— 脚本据此判断这次到底跑没跑。

### 5. 找回以前的对话

每次对话都落盘在 `.myharness/sessions/<id>.json`；定时任务的留档在
`.myharness/scheduled/<task_id>/`。两者用同一套命令找回：

```bash
python -m myharness --list-sessions              # 列出可恢复的会话
python -m myharness --resume last                # 最近一条有内容的
python -m myharness --resume session_20261027_183336
```

列表带**首条消息预览 + 条数**（只有 ID 和时间戳等于没给），空会话不列出。
恢复后历史原样在前，可以接着问 —— 会话文件是「每轮结束就写」的，所以进程
崩溃最多丢掉当前这一轮，不会丢整段对话。

---

### 6. 在仓库之外的目录里工作

默认工作目录是仓库根，它同时也是权限边界。要让 Agent 去别的目录干活，
用 `--workspace` 把整条边界挪过去（是「搬家」，不是「开门」）：

```bash
python -m myharness --workspace "C:\Users\me\Desktop\某个项目"
```

效果等同于启动前设置 `WORKDIR` 环境变量，但有两个区别：

- `--workspace` 只影响这一次运行，不改机器上的持久配置；
- `.env` 里的 `WORKDIR` 会盖掉命令行环境变量（`load_dotenv(override=True)`），
  `--workspace` 不受它影响。

越界写入仍然会被拒绝。拒绝属于**策略结果**而不是失败：同一个路径重试永远不会
成功，所以它既不计入「连续失败中止」，也不计入「无进展中止」，只会得到一条提示，
让模型改路径或提示你用 `--workspace` 重开。

若终端粘贴中文路径后出现乱码，程序会尝试还原完整路径。路径中仅部分目录名损坏时，自动还原可能失败。可以先在终端切换到目标目录，再通过 `--workspace .` 指定工作区。

## 配置项

由 [config.py](myharness/config.py) 加载。仓库根目录 `.env` 中的同名值优先于系统环境变量。启动时需要模型 ID 和所选协议的 API Key。

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `PROVIDER` | 否 | `anthropic` | 选择 provider 实现：`anthropic` 或 `openai` |
| `MODEL_ID` | **是** | — | 模型 ID。缺失时启动即报错，不做静默回退 |
| `ANTHROPIC_API_KEY` | 视 provider | — | 使用 `anthropic` provider 时必填 |
| `ANTHROPIC_BASE_URL` | 否 | 官方端点 | 走第三方 Anthropic 兼容端点时设置 |
| `OPENAI_API_KEY` | 视 provider | — | 使用 `openai` provider 时必填 |
| `OPENAI_BASE_URL` | 否 | 官方端点 | 走千问等 OpenAI 兼容端点时设置 |
| `MAX_TOKENS` | 否 | `8000` | 单次模型回复的**输出**上限 |
| `MAX_CONTEXT_TOKENS` | 否 | `100000` | 单次请求的**输入**上限，超了压缩历史 |
| `TURN_TOKEN_BUDGET` | 否 | `1000000` | 一轮对话的**累计**消耗上限，超了结束本轮 |
| `MAX_TURNS` | 否 | `200` | 一轮对话的**请求次数**上限（兜底，见下） |
| `REQUEST_TIMEOUT_SECONDS` | 否 | `120` | 单次模型请求超时（连接超时固定 10s） |
| `WORKDIR` | 否 | 仓库根目录 | Agent 的工作目录，**同时是权限边界** |

`.env.example` 中每个可选项都写了「为什么需要它」以及典型误配的症状，
建议连同注释一起读。几个容易踩的点：

- **`MAX_TOKENS` 设太小**，模型写大文件时工具参数会被截断，两种表现：
  参数仍是合法 JSON 但缺字段，报 `write_file() missing 2 required positional arguments`；
  或者参数被切成半截、根本不是合法 JSON，报「工具调用参数被截断（…）触到了 max_tokens」。
  前者像模型不会用工具，后者像模型输出坏了，实际都是输出被截断 —— 调大 `MAX_TOKENS`，
  或让模型把大文件拆成多次写。
- **三个 token 上限管的是不同的事**，别按同一个直觉调：`MAX_TOKENS` 是模型一次能写多长；
  `MAX_CONTEXT_TOKENS` 是我们一次发过去多长（超了自动丢最早的整轮对话，单条超大
  tool_result 会被截断）；`TURN_TOKEN_BUDGET` 是一轮对话累计花了多少 —— 每轮都会
  把历史重发一遍，所以它涨得比上下文快得多。终端里 `[tokens] ... (total: N)` 是累计值，
  **不是**当前上下文大小。
- **一轮对话什么时候会停**：四层，从精确到兜底 ——
  ① 模型不再调用工具，正常完成；
  ② 同一工具用相同参数连续 3 次拿到完全相同的结果 → 先把「无进展」提示喂回模型，
  连续 5 次 → 终止（`no_progress`）。参数相同但结果在变（例如轮询后台任务）不算；
  ③ 连续 3 次工具调用报错 → 终止（`tool_failures`）；
  ④ `TURN_TOKEN_BUDGET` 与 `MAX_TURNS` 兜底。`MAX_TURNS` 是四层里最粗的一层，
  所以设得很大（200）—— 原地打转由 ② 拦住，不必靠轮次。除正常完成外的出口都会
  明确打印「本轮未完成」，不会被当成做完。
- **不设 `REQUEST_TIMEOUT_SECONDS` 的代价**：两个 SDK 默认超时都是 600 秒，
  叠加 providers 层的 3 次尝试，一次卡死的请求能让进程静默占住近半小时。
  多 Agent 场景下表现为该 worker 停止轮询、它认领的任务被永久占住。
- **`WORKDIR` 会盖过命令行环境变量**（`load_dotenv(override=True)`）。
  想临时切目录，请不要把它写进 `.env`。

### 切换到千问（Qwen）

```bash
PROVIDER=openai
MODEL_ID=qwen-plus
OPENAI_API_KEY=sk-your-dashscope-api-key
OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

完整步骤与模型清单见 [`QWEN_SETUP.md`](QWEN_SETUP.md)。

---

## 内置工具

工具由模型自主调用。定义与实现写在同一位置（契约 3），
新增一个工具只需要改一个文件。

| 工具 | 用途 |
|---|---|
| `bash` | 在工作目录内执行 shell 命令（经命令安全检查；Windows 上优先 Git Bash） |
| `read_file` | 读取文件（可指定行范围） |
| `write_file` | 写入/覆盖文件 |
| `edit_file` | 精确字符串替换编辑 |
| `glob_files` | 按模式匹配文件路径 |
| `load_skill` | 加载技能全文（技能目录已注入 system prompt） |
| `connect_mcp` | 连接 MCP server 并注册其工具 |
| `spawn_team` | 启动 N 个协作 Agent 进程 |
| `stop_team` | 停止协作 Agent |
| `create_task` | 向共享任务板投递任务 |
| `list_tasks` | 查看任务状态与认领者 |
| `get_task_result` | 查询某个任务的执行结果 |
| `send_team_message` | 向指定 Agent 发消息 |
| `schedule_task` | 按 cron 登记一条定时提示词任务 |
| `list_schedules` | 查看定时任务与最近一次运行结果 |
| `cancel_schedule` | 取消定时任务（按名称或 ID） |

此外，MCP server 发现的工具会在连接后动态并入工具池（命名前缀 `mcp__`）。

### shell 与文件编码（Windows 相关）

`bash` 工具在 Windows 上优先使用 **Git Bash**（`bash -c`）：`ls`、`rm`、
`mkdir -p`、heredoc、`$VAR` 都按 POSIX 语义工作。找不到 Git Bash 时退回
`cmd.exe`，此时**工具描述会同步换成 cmd 语法** —— 描述说 bash、实际跑 cmd，
模型就会写出一整串在 cmd 里不存在的命令，然后靠猜重试。

- 想强制用 cmd：`MYHARNESS_SHELL=cmd`（可写进 `.env`）。
- 子进程输出先按 UTF-8 解，失败再按系统 ANSI（中文 Windows 是 cp936）。
  否则 cmd 的中文错误信息会变成 `ϵͳ�Ҳ���...`，模型读不懂只能换写法重试。
- 运行 harness 的解释器目录会排进 `PATH`，`python` / `pip` 指向同一个环境，
  不会把包装到系统 Python 而项目 `.venv` 里依旧缺包。
- `write_file` 自动创建父目录；`.ps1/.psm1/.psd1` 写成 **UTF-8 带 BOM** ——
  PowerShell 5.1 会把无 BOM 脚本按 ANSI 读，中文路径会变成 `鏉傞」`。

---

## 架构

每轮运行依次处理用户输入、模型响应和工具结果。工具执行失败会生成对应的 `tool_result`，模型可以根据错误信息修正参数。达到预算或守卫阈值时，主循环返回停止原因。

```mermaid
flowchart TD
  A["用户请求与会话历史"] --> B["注入相关记忆并检查上下文"]
  B --> C["调用模型并记录用量"]
  C --> D{"有工具调用？"}
  D -- "否" --> H["结束本轮并保存状态"]
  D -- "是" --> E{"前置检查通过？"}
  E -- "是" --> F["执行工具并处理结果"]
  E -- "否" --> G["生成拒绝回执"]
  F --> I["按调用 ID 回填结果"]
  G --> I
  I --> J{"达到停止条件？"}
  J -- "否" --> C
  J -- "是" --> H
```

[bootstrap.py](myharness/bootstrap.py) 按顺序注册四类 hook。

| 事件 | 时机 | 典型用途 |
|---|---|---|
| `UserPromptSubmit` | 用户输入进入 `messages` 之前 | 上下文注入、输入拦截 |
| `PreToolUse` | 工具执行之前 | 权限校验、重复调用拦截 |
| `PostToolUse` | 工具执行之后 | 审计、指标、连续失败计数、无进展检测、大输出摘要 |
| `Stop` | 一轮结束 | 记忆提取、会话小结 |

hook 返回 `None` 表示放行；返回其它值表示拦截，该值短路后续 hook 并成为
`tool_result`。`UserPromptSubmit` 例外：多个 hook 的字符串结果**合并而不短路**，
返回 `Block(reason)` 才拒绝输入。

新增工具时，需要在 [security.py](myharness/security.py) 核对它的权限策略，并在 [工具分发测试](tests/test_hooks.py) 中验证拦截顺序。仅接入统一入口并不能自动获得专用策略。

长期记忆也挂在这条链上：`UserPromptSubmit` 把最多 3 条相关记忆包成
`<context>` 拼进**当前用户消息**，`Stop` 负责自动提取写入。记忆**不进 system
prompt** —— system 位于请求前缀中，只要随提问变化一个字节，后面的整段历史
都会失去前缀缓存（`run_prefix_audit.py` 可以离线核对这一点）。注入文本会随
这条消息留在历史里，也会随旧轮次一起被压缩掉。

模块依赖方向、职责边界与完整架构图见
[`ARCHITECTURE.md`](ARCHITECTURE.md) 与 [`AGENTS.md`](AGENTS.md#3-架构与模块边界)；
关键取舍的「为什么这样选」见 [`ADR.md`](ADR.md)。

---

## 模型调用与错误诊断

Provider 层负责三件事：**接口统一、错误归一、重试归属**。

- SDK 异常在这里被翻译成 `ProviderError`，**不允许泄漏给 `agent_loop`**。
- 模型调用失败时，CLI 打印诊断并优雅结束本轮（不写半截 assistant 消息，
  下一轮可以直接重问），而不是抛 traceback 把会话一起丢掉。
- 只重试「重试可能成功」的错误（超时 / 连接失败 / 429 / 5xx，最多 3 次、
  尊重 `retry-after` 且封顶 8s）。**401 / 403 / 404 属于永久拒绝，一次即止** ——
  重试只会让你白等。
- SDK 自带重试被显式关闭（`max_retries=0`），避免与本层重试叠加放大。
- **流式输出的重试边界**：首片文字到达之前，失败照常重试；一旦已经打到屏幕上，
  就不再重试（否则同样的文字会打两遍），而是报「流式输出中断」并放弃本轮 ——
  不完整的回复不会进历史。
- **工具参数写坏不算「模型调用失败」**：模型给出的 `arguments` 不是合法 JSON，
  或被 `max_tokens` 截断时，不会重发整包请求，而是变成一条 `Error: ...` 的
  `tool_result` 交还给模型自己重写；连续 3 次仍坏才由守卫中止本轮。

诊断输出会带上状态码、服务端业务错误码、已尝试次数与可执行的修复建议。
例如账号未开通模型权限时（单次尝试，不重试）：

```
  [error] 模型调用失败: HTTP 403 AccessDenied.Unpurchased: Access to model denied.
  [error] 账号无权调用该模型（403）。常见原因是模型未开通/未购买或额度用尽：
          请到控制台开通该模型，或把 .env 的 MODEL_ID 换成有权限的模型。
          403 属于永久性拒绝，重试无用。
  本轮已结束，历史保留，修正后可重新提问。
```

网络抖动时则会先看到退避重试，最终输出形如 `模型调用失败（已尝试 3 次）: 请求超时`。

---

## 多 Agent 协作

[teams](myharness/teams/) 保留单机多进程协作实验。`spawn_team` 创建工作进程，`create_task` 将任务放进共享任务板，`list_tasks` 和 `get_task_result` 用于查询状态与结果。

任务板按领取时间判断是否超时。执行时间超过超时阈值的任务可能被其他进程再次领取。需要避免重复写入或重复发送的操作，应在业务侧设计幂等键或由人工确认。常规交互和以下定时任务均可独立使用。

---

## 定时任务

到点自动跑一轮 agent。任务的内容是**一段提示词**，不是函数指针 —— 提示词随
状态文件一起落盘，所以进程重启后不需要重新注册任何 handler 就能继续执行。

模型通过 `schedule_task` 登记，也可以直接调库：

```python
from myharness.runtime import schedule_task

schedule_task(
    name="morning-report",
    cron_expr="0 9 * * 1-5",          # 工作日 9:00
    prompt="总结昨天 git log 里的改动，写进 计划与方案/日报.md",
)
```

执行需要一个常驻进程（交互式会话**不会**在后台跑调度 —— 前台后台各跑一轮
agent 会污染 hook 与 guards 的进程级状态）：

```bash
python -m myharness --list-jobs     # 看任务、下次触发时间、最近一次结果
python -m myharness --run-jobs      # 前台常驻，Ctrl-C 优雅停止
```

### 并发写入与重启

| 场景 | 处理方式 |
| --- | --- |
| 一个进程执行任务，另一个登记新任务 | 写入前先锁定 `.myharness/schedules.json.lock` 并重读状态。只在短暂的读写期间持锁，模型运行期间释放锁。 |
| 正在执行的任务被取消或改配 | 保存结果前核对任务 ID 与 `run_id`，忽略已过期的执行结果。取消登记不会强制终止已启动的工具。 |
| 写文件时进程中断 | 先写同目录临时文件并刷新到磁盘，再原子替换 `schedules.json`。若现有 JSON 无法解析，拒绝覆盖，需先修复文件。 |
| 调度器退出后重新启动 | 启动时将遗留的运行中状态标为 `interrupted`。调度器在派发前先推进下一次触发时间，不会自动补做所有错过的执行。 |

建议一个仓库只启动一个常驻调度进程。先登记任务再执行 `--run-jobs`，没有任务时命令会退出。任务会话保存在 `.myharness/scheduled/<task_id>/`。可通过 [跨进程回归测试](tests/test_scheduler_persistence.py) 查看取消、改配、并发注册和损坏文件的预期行为。

## 评测与回归

[内置任务集](myharness/eval_tasks.py) 包含 9 个用例，分为基础操作、推理、错误处理和多步任务。运行 `run_eval.py` 会调用配置的模型，可能产生费用。离线单元测试见下方的[参与开发](#参与开发)。

```bash
python run_eval.py --category basic --output .eval/reports/basic-v1.json
python run_eval.py --category basic --baseline .eval/reports/basic-v1.json --output .eval/reports/basic-v2.json
```

去掉 `--category` 运行全部任务。默认输出为 `.eval/reports/latest.json`。请保留独立的基线文件，并在同一任务集、模型、计价表和运行环境下比较。程序会跳过计量版本不同的基线。所有任务通过时退出码为 0，存在失败任务时为 1。

| 报告内容 | 如何判断 |
| --- | --- |
| `success`、`error` | 主循环正常结束并通过任务断言才算成功。文件题还会核对实际文件和对应的工具回执。 |
| `metadata.tokens` | 按主循环各次模型响应累加，区分普通输入、输出、缓存读取和缓存写入。OpenAI 输入量中已包含的命中部分会先扣除，避免双算。 |
| `metadata.usage_estimated`、`metadata.usage_complete` | 区分估算和完整性。主循环之外的模型请求不计入这里。 |
| `p95_duration` | 将任务耗时从小到大排序，取第 ⌈0.95 × 样本数⌉ 项。小样本中该值可能就是最大值。 |
| `total_cost_usd` | 按提供的费率计算。任一用例缺少所需价格、使用估算用量或记录不完整时，整份报告显示 `null`。 |

要估算费用，可将下列示例保存为 `prices.json`，把键替换为 `PROVIDER/MODEL_ID`，把数值换成实际的每百万 Token 美元价格。示例仅用于展示格式。

```json
{
  "openai/example-model": {
    "input": 1.0,
    "output": 2.0,
    "cache_read": 0.5,
    "cache_write": 1.0
  }
}
```

```bash
python run_eval.py --category basic --prices prices.json
```

每道题在独立的 `.eval/task-*` 目录里运行。排查失败时，先看报告中的停止原因和工具回执，再到对应的 `metadata.workspace` 目录核对产物。保存的报告可能包含完整消息和工具输出。

## MCP 集成

支持 **stdio** 与 **Streamable HTTP** 两种传输；工具以 `mcp__<server>__<tool>`
前缀注册，命名冲突会被检测。

工具权限统一走 `PreToolUse`（`security.permission_hook`）。MCP 工具目前
**没有**单独的宿主侧策略层 —— 它们和 `glob_files` 一样落在「无对应策略即
放行」的分支里。要收紧，应在 `permission_hook` 里按 `mcp__` 前缀加判定。
可运行的接入示例见 [`examples/`](examples/)（`mcp_demo.py`、
`mcp_stdio_example.py`、`mcp_agent_integration.py`）。

---

## 目录结构

```text
myharness/                    仓库根：只放工具链、文档与项目元数据
├── README.md                 本文件
├── AGENTS.md                 开发指南（Agent 与人类协作者共同遵守）
├── ARCHITECTURE.md           架构图与数据流
├── ADR.md                    架构决策记录
├── QWEN_SETUP.md             切换到千问的步骤
├── requirements.txt          依赖
├── run.bat                   Windows 一键启动
├── run_eval.py               评测入口
├── run_prefix_audit.py       离线核对前缀缓存是否稳定（不花 API 调用）
├── conftest.py / pytest.ini  测试夹具与配置
├── .vscode/                  VS Code 调试与编辑器配置
│
├── myharness/                源码包
│   ├── __main__.py           python -m myharness 入口
│   ├── cli.py                终端交互
│   ├── loop.py               Agent Loop 编排（不含横切逻辑）
│   ├── hooks.py              Hook 注册表
│   ├── dispatch.py           唯一的工具执行入口
│   ├── guards.py             重复调用 / 连续失败守卫
│   ├── bootstrap.py          内置 hook 的集中装配点
│   ├── config.py             配置加载与共享依赖
│   ├── providers/            模型 Provider 抽象与适配
│   ├── tools.py              工具定义与实现 + assemble_tool_pool
│   ├── security.py           权限策略 + permission_hook
│   ├── audit.py              审计日志
│   ├── observability.py      日志 / 告警 / 小结 hook
│   ├── context.py            上下文压缩
│   ├── session.py            会话持久化
│   ├── memory.py             长期记忆与提取 hook
│   ├── skills/               技能目录（*.md 为内置技能）
│   ├── mcp/                  MCP 客户端与注册表
│   ├── teams/                多 Agent 协作
│   ├── runtime/              后台任务、cron 调度与执行
│   └── ui.py                 终端输出样式
│
├── tests/                    测试（必须入库）
└── examples/                 可运行示例
```

**根目录只允许出现四类内容**：工具链文件、文档、入口脚本、顶层目录。
任何 Python 模块都不得直接放在仓库根目录。

---

## 能力边界

- 这是单机命令行项目，使用本地文件保存会话、调度和协作状态。跨主机部署需要另行设计存储与协调机制。
- 工具路径检查和命令策略主要用于减少误操作。Shell、MCP 服务和定时任务仍受当前操作系统账号权限影响，请在可信工作目录使用，并限制可用凭据。
- 评测分数取决于模型版本、提示词、环境和任务集。仓库不提供跨模型的固定性能承诺。

## 参与开发

先阅读 [AGENTS.md](AGENTS.md)，在仓库根目录运行测试。若没有配置真实模型，下面的 PowerShell 示例只为当前终端设置测试用的占位值。已有 `.env` 的同名配置仍优先生效。

```powershell
$env:PROVIDER = "openai"
$env:MODEL_ID = "offline-test"
$env:OPENAI_API_KEY = "offline-test"
$env:OPENAI_BASE_URL = "http://127.0.0.1:1"
python -m pytest -q tests/
```

快速检查本次变更可运行 `python -m pytest -q tests/test_scheduler_persistence.py tests/test_eval_accounting.py`。完整测试还覆盖工具授权、消息协议、上下文压缩、调度和终端行为。

在 [AGENTS.md](AGENTS.md) 中可以查到以下开发约定。

- 六条不可违反的契约（工具返回值、消息格式、定义与实现配对、错误处理、密钥管理、横切逻辑 hook 化）
- 模块边界与单向依赖规则
- 并行协作规则（多个 Agent 同时工作时的文件所有权与接口约定）
- 编码规范与提交规范（Conventional Commits）
- 里程碑与验收标准
- 明确的非目标
- 提交前检查清单

这份文件同时面向人类协作者和 AI Agent，旨在让任何人在任何时刻进入项目，
都能按同一套标准工作。
