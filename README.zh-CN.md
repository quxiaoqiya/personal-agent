# Personal Agent

简体中文 · [English](README.md) · [本地快速开始](#本地快速开始) · [工具链如何编译](#工具链如何编译) · [注册自己的工具](#注册一个自己的工具)

**Personal Agent 是一个用 Python 和 PostgreSQL 实现的通用个人任务运行时。** 你告诉它想得到什么、手里有什么材料，以及这次允许它做什么。worker 从已注册的 Python 工具中编译一条可行路径，逐步执行，把中间产物和最终结果保存在数据库里。

例如，同一句“请生成费用汇总”，给它账单 CSV，它会解析、分类加总、生成报告。给它已经算好的分类小计，它只运行报告工具。换成会议记录和“请提取会议行动项”，同一个 worker 会编译出另一条工具链。你可以沿用这个 worker，只为自己的工作补充工具和数据契约。

![一个人把文档、表格、日历和清单工具整理成不同的工作流程](assets/personal-agent-cover.png)

## 本地快速开始

在仓库根目录执行以下命令。需要 Python 3.9 或更新版本。随仓的 Docker Compose 服务运行 PostgreSQL 17，监听本机 55432 端口。如果已有 PostgreSQL，可以跳过第一行，并让 `DATABASE_URL` 指向有建表权限的开发数据库。

```sh
docker compose up -d --wait db
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export DATABASE_URL='postgresql://agent:agent_local@127.0.0.1:55432/personal_agent'
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools
python -m personal_agent init
python -m personal_agent tools
```

`init` 创建任务表。`tools` 显示当前配置的工具、输入输出、目标别名及权限。入门模块提供五个本地工具，两个示例都可以在没有模型密钥的情况下运行。

```sh
RUN_ID=$(python -m personal_agent goal \
  --request '请生成费用汇总' --inputs examples/expense-goal-input.json)
python -m personal_agent worker --once
python -m personal_agent status "$RUN_ID"
python -m personal_agent result "$RUN_ID"
```

`goal` 返回任务 UUID。示例使用空队列，`worker --once` 领取下一条可执行任务。执行成功后，`status` 中的目标为 `expense.report`，`progress.completed_tools` 为 3。最后一条命令从数据库读回下表。使用 `result "$RUN_ID" --output expenses.md` 可以导出到一个新文件。[示例输入](examples/expense-goal-input.json)

| 类别 | 笔数 | 合计 |
|---|---:|---:|
| 交通 | 2 | 20.00 |
| 餐饮 | 1 | 38.20 |
| 总计 | 3 | 58.20 |

## 从一次请求看运行架构

![目标和输入进入工具链编译器，worker 执行选中的工具并保存检查点和产物](assets/toolchain-workflow.png)

| 阶段 | 费用汇总这次运行中发生了什么 | 实现入口 |
|---|---|---|
| 提交目标 | CLI 校验输入 JSON 是按产物类型命名的对象，把请求、输入、所申请权限写入 PostgreSQL，返回 UUID。此时状态为 `queued`。 | [CLI](personal_agent/__main__.py) · [任务存储](personal_agent/store.py) |
| 解析与编译 | worker 领取任务并使用已加载的工具目录，把“费用汇总”解析为 `expense.report`。编译器根据已有的 `expense.csv` 查找可以生成报告的工具链。 | [工具目录](personal_agent/catalog.py) · [编译器](personal_agent/compiler.py) |
| 执行与保存 | worker 先保存计划，再依次调用 `expense.parse_csv`、`expense.group_totals`、`expense.render_report`。每一步的输出和已完成工具数一起提交。 | [目标任务](personal_agent/goals.py) · [入门工具](personal_agent/starter_tools.py) |
| 交付与读回 | worker 确认目标产物已生成，把目标、计划和结果写入最终输出，状态变为 `succeeded`。以后用同一 UUID 读回报告。 | [worker](personal_agent/runner.py) · [任务存储](personal_agent/store.py) |

**产物类型是工具间约定的名字。** 费用工具依次产生 `expense.rows`、`expense.totals` 和 `expense.report`。这些名字让编译器知道哪些工具能衔接。值采用 JSON，字段、单位、币种等业务约束由工具作者验证。例如，费用工具用十进制处理金额，输入样例中的金额以字符串表示。接入新数据源时，只有值的结构和含义都兼容，才应复用已有类型名。

## 工具链如何编译

1. **解析目标。** `--target expense.report` 直接指定产物。`--request` 根据工具声明的别名解析，支持在“请生成费用汇总”里匹配“费用汇总”，也支持英文短语和完整的输出类型名。若一句话同时匹配多个目标，worker 会把歧义写入任务错误，可用明确的 `--target` 重新提交。
2. **缩小搜索范围。** 编译器取任务申请权限与 worker 授权的交集，筛出能调用的工具。从现有输入向前计算可达的产物，再从目标反向收集相关依赖。一个工具需要多种输入时，所有输入都要就绪。
3. **选择路径。** 搜索状态是一组已经拥有的产物。调用一个工具可以加入一个新产物，路径成本是各工具声明的正整数 `cost` 之和，默认每步为 1。编译器优先选总成本低的路径，同成本时优先选步骤少的路径。一次搜索最多记录 4,096 个状态。目标不可达或达到搜索上限时，原因可在 `status` 的 `error` 中查看。
4. **固定计划。** 每一步保存工具名、版本、输入、输出、成本、权限和副作用类型。已有中间产物可直接作为起点。如果输入中已经包含指定的目标产物，计划可以是零步。

可以在同一个数据库上重做一次费用汇总，这次直接提供分类小计。查看新任务的 `progress.plan`，里面只有 `expense.render_report`。

```sh
printf '%s\n' '{"expense.totals":[{"category":"交通","count":2,"amount":"20.00"}]}' > totals.json
SHORT_ID=$(python -m personal_agent goal --target expense.report --inputs totals.json)
python -m personal_agent worker --once
python -m personal_agent status "$SHORT_ID"
```

例如，验收测试为同一份报告登记了三条路。有原始数据和上下文时，编译器选择总成本为 2 的“提取 → 合并”。缺少上下文时，它选择成本为 8 的直达工具。持有指定权限时，成本为 1 的工具才进入候选。这些数字是工具作者声明的权重，适合表达本地处理和外部调用之间的取舍。[路径选择测试](tests/test_toolchain.py)

## 中断后从哪里继续

PostgreSQL 的 `pa_task_runs` 表为每次运行保存一行。`input_data` 保存原始请求和输入，`data` 保存编译计划、已有产物和已完成工具数，`output` 在成功时保存最终交付物。`status` 命令里的 `checkpoint` 从 0 开始，保存计划后变为 1，执行阶段提交后变为 2。精确到工具的进度看 `progress.completed_tools`。例如，三步计划的 `checkpoint=1`、`completed_tools=2` 表示第三个工具的结果尚未提交。

多个 worker 通过 `FOR UPDATE SKIP LOCKED` 领取任务。每次领取都会得到新的租约令牌，写检查点和最终结果时会锁行核验令牌与有效期。worker 在调用工具前续租，随后保存进度时再次续租。默认租期为 120 秒，对于耗时的外部调用，应让工具超时短于 `--lease-seconds`。常驻的 `python -m personal_agent worker` 会轮询队列，并在租约到期后接管中断的任务。[租约和事务](personal_agent/store.py)

| 中断或异常发生的位置 | 后续行为 |
|---|---|
| 一个工具的产物和进度已提交，worker 随后退出 | 新 worker 接管原 UUID，从已保存计划的下一项继续。已完成产物可直接供后续工具使用。 |
| 外部写入成功，worker 在提交本地检查点前退出 | 同一步可能再次调用。标记为 `idempotent_write` 的工具会收到相同的 `__operation_id`。连接器需把此键用于目标系统的幂等写入，或用它查回上次的写入回执。 |
| 恢复时 worker 的权限被撤回，或待执行工具与计划中的版本或契约不符 | 运行以 `failed` 结束，原因可通过 `status` 查看。修正配置后可提交新任务。工具自身抛出的普通异常也会记为失败。 |

写操作至少要声明一个权限，例如 `notes.write`。任务通过 `goal --allow notes.write` 申请，worker 通过 `worker --allow notes.write` 授予。操作 ID 由任务 UUID 和从 0 开始的计划步骤序号组成，每次重放同一步时保持一致。租约保护本地数据库提交，外部写入的去重由接收端实现。[工具调用与幂等标识](personal_agent/goals.py)

## 注册一个自己的工具

假设你想问“给我一份库存摘要”。输入是一份物品清单和仓库名。将下面的模块保存为仓库根目录下的 `inventory_tools.py`。它会注册两个工具，一个计数，另一个把数量与仓库名合成摘要。

```python
from personal_agent.compiler import Capability


def count_items(values):
    items = values["inventory.items"]
    if not isinstance(items, list):
        raise ValueError("inventory.items must be a list")
    return len(items)


def format_summary(values):
    return f"{values['warehouse.name']}: {values['inventory.count']}"


CAPABILITIES = (
    Capability(
        name="inventory.count_items", version=1, inputs=("inventory.items",),
        output="inventory.count", invoke=count_items,
    ),
    Capability(
        name="inventory.format_summary", version=1,
        inputs=("inventory.count", "warehouse.name"),
        output="inventory.summary", invoke=format_summary,
        aliases=("库存摘要", "inventory summary"),
    ),
)
```

```sh
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools,inventory_tools
printf '%s\n' '{"inventory.items":["tape","batteries"],"warehouse.name":"North"}' > inventory.json
RUN_ID=$(python -m personal_agent goal --request '库存摘要' --inputs inventory.json)
python -m personal_agent worker --once
python -m personal_agent result "$RUN_ID"
```

结果为 `North: 2`。若另一个系统已给出 `{"inventory.count":2,"warehouse.name":"North"}`，对同一目标只需调用 `inventory.format_summary`。这也是把个人偏好接入工作流的一种方式。例如，给格式化工具增加 `report.language` 输入，让用户在每次任务中选择输出语言。

模块通过 Python 的导入路径加载，`PERSONAL_AGENT_TOOL_MODULES` 可以列出多个可信模块。每个模块导出的 `CAPABILITIES` 为列表或元组，工具名在整个目录中唯一。工具收到所声明输入的 JSON 副本，返回 JSON 可保存的值。工具以 worker 进程的权限运行。更改实现行为或数据契约时应递增 `version`，使旧计划能检测到变化。[扩展加载器](personal_agent/catalog.py) · [能力契约](personal_agent/compiler.py)

## 验收测试

```sh
export TEST_DATABASE_URL="$DATABASE_URL"
python -m unittest discover -s tests -v
```

完整运行包含 2 项编译器测试和 6 项 PostgreSQL 集成测试。数据库账号需要创建 schema 的权限，每项集成测试使用独立的临时 schema，结束后清理。未设置 `TEST_DATABASE_URL` 时，6 项集成测试会显示为跳过。

以下两项故障注入测试可以单独运行。工具间中断的用例从 5 开始，第一步加 1 并提交，重启后只执行乘 2，最终得到 12。写入重放的用例在外部写入后、本地提交前模拟停机，验证工具被调用两次且收到同一个操作 ID，模拟接收端只产生一条记录。[验收用例](tests/test_toolchain.py)

```sh
python -m unittest discover -s tests -v \
  -k test_resume_skips_tool_with_committed_output \
  -k test_replayed_write_reuses_operation_id_after_uncommitted_checkpoint
```

要用另一种输入验证通用性，将快速开始中的请求换成 `请提取会议行动项`，输入换成 [会议示例](examples/meeting-goal-input.json)。预期计划为 `meeting.extract_actions` → `meeting.render_report`，结果包含两条用 `TODO:` 或 `行动项：` 明确标记的任务。

## 从运行时到个人 Agent 的后续设计

当前公开版交付了工具注册、按目标编译、授权、持久化执行和结果读回。用户现在可以选择工具、输入、目标别名与任务权限。下表列出后续设计及其验收方式，方便扩展者判断新模块应接在哪里。

| 规划能力 | 如何与运行时协作 | 怎样验证 |
|---|---|---|
| 首次配置、持续侧写、性格与语言 | 首次使用时收集用户目标、表达偏好和授权范围。后续为推断的偏好记录来源和适用场景。规划时使用任务偏好，渲染时使用性格与语言设置。 | 固定数据和计划，只切换语言或语气，事实和数值保持一致。本次明确要求优先于历史推断。 |
| 联网搜索与原文核验 | 把检索、读取原文、定位引文和核验声明拆成独立能力。证据不足时保留缺口，在预算内生成补查请求，并把出处和原文片段作为可读回的产物。 | 给出来源冲突的样例，报告能附原文、标出分歧，并在补查预算用尽时保留未解决的问题。 |
| 递归自我改进（RSI） | 在现有任务快照之外，记录逐次调用和结果反馈。从中识别重复失败或低效路径，生成候选工具或策略版本，用历史任务回放和留出用例比较后决定启用或回退。另用独立用例评估生成候选的策略本身。 | 无需用户逐次纠正即可提出改进。只有通过预设验收的版本才用于后续任务，注入回归能恢复前一版本。 |

以规划中的个人研究周报为例，用户可以把“中文短报，优先有公开数据的论文”设为默认值。检索工具据此排序，核验工具逐篇提取方法、结果和局限，并为关键结论保留原文引文。若两篇论文的实验条件不同，报告应说明可比较的范围。当前编译器每次生成一份有限的顺序计划。要实现自动补查，需要另加一个控制循环，读取已保存的证据缺口，提交下一轮有预算的检索任务。RSI 在任务之间评估哪种检索策略更有效，语言偏好则只在呈现结果时生效。
