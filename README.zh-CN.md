# Personal Agent

[English](README.md) · 简体中文

**面向个人工作流的通用、可扩展 Agent 运行时。** 提供目标和手头已有的材料，Agent 会根据工具的输入、输出和授权编译工具链，再把可核验的执行进度和最终产物保存在本地 PostgreSQL 中。

![一个人把文档、表格、日历和清单工具整理成不同的工作流程](assets/personal-agent-cover.png)

## 为自己的工作定制 Agent

- **从交付目标出发。** 用已登记的自然语言别名描述需求，也可以直接指定产物类型。编译器根据已有材料，选择声明成本最低、且权限允许的路径。相同目标可以从不同的中间产物开始。
- **把自己的工具接进来。** 工具通过版本化的输入、输出和权限契约参与编译。你可以为文档、数据、日程或团队服务定义自己的产物类型和工具。
- **按步骤保存与恢复。** 已编译的计划和每步产物写入 PostgreSQL。重启后可以从已提交的步骤继续，运行时重新核验工具版本和授权。
- **保留操作边界。** 写入工具需要声明权限，并使用稳定的操作标识处理重试。任务申请的权限与 worker 授予的权限共同决定可执行范围。

![从目标和输入开始，经过工具选择、逐步执行及检查点保存，最后交付产物](assets/toolchain-workflow.png)

## 本地快速开始

需要 Python 3.9 或更新版本，以及 PostgreSQL。可以连接已有数据库，也可以在仓库目录执行以下命令，通过 Docker Compose 启动开发数据库。示例监听本机 55432 端口。

```sh
docker compose up -d --wait db
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export DATABASE_URL='postgresql://agent:agent_local@127.0.0.1:55432/personal_agent'
python -m personal_agent init
```

载入入门工具模块后，就可以运行一份费用汇总。

```sh
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools
python -m personal_agent tools
RUN_ID=$(python -m personal_agent goal --request '请生成费用汇总' --inputs examples/expense-goal-input.json)
python -m personal_agent worker --once
python -m personal_agent status "$RUN_ID"
python -m personal_agent result "$RUN_ID"
```

将请求换成 `请提取会议行动项`，并使用 [`examples/meeting-goal-input.json`](examples/meeting-goal-input.json)，同一入口就会编译出提取行动项和生成清单的路径。`status` 可查看计划和已完成步骤，`result --output` 可将完成的产物写入新文件。以上示例在本地运行，无需模型密钥。

## 注册一个自己的工具

在 Python 模块中导出 `CAPABILITIES`。用环境变量 `PERSONAL_AGENT_TOOL_MODULES` 指定可信的模块名，多个模块用逗号分隔。工具只接收自己声明的输入，并返回可持久化的 JSON 产物。

```python
from personal_agent.compiler import Capability


def count_inventory(artifacts):
    return len(artifacts["inventory.items"])


CAPABILITIES = (
    Capability(
        "inventory.count", 1, ("inventory.items",), "inventory.count", count_inventory,
        aliases=("库存计数", "inventory count"),
    ),
)
```

工具声明的输出可直接成为另一个工具的输入。添加一个输出 `inventory.report` 的工具后，编译器就可以根据现有输入决定是否先做库存计数。CLI 的 `--target` 可以显式指定目标产物类型。目标存在歧义、缺少输入或授权不足时，任务会记录编译失败的原因。

有外部写入的工具使用 `idempotent_write`，并声明所需的权限。任务通过 `goal --allow SCOPE` 申请权限，worker 通过 `worker --allow SCOPE` 授予权限。工具使用运行时提供的 `__operation_id` 在外部系统去重。改变工具行为或契约时更新版本。

## 验收测试

```sh
export TEST_DATABASE_URL="$DATABASE_URL"
python -m unittest discover -s tests -v
```

数据库测试会建立并清理独立测试 schema，覆盖跨领域编译、工具扩展、授权边界、断点恢复和幂等重试。编译器测试可单独运行。构建其他个人工作流时，先明确交付物和已有材料，再把手头工具声明为可组合的能力。
