# Agent 评测

## WorkBench 评测

部署包内置题库和独立校验环境。企业部署由专家所在的 Worker 执行评测，Web 保存结果。源码部署时，在服务端准备 [WorkBench](https://github.com/olly-styles/WorkBench) 和独立 Python 环境。以下版本提供 690 道题。

```bash
git clone https://github.com/olly-styles/WorkBench.git
cd WorkBench
git checkout 49c7dfd00c03d384ec59ea57374f50b766aa5613
uv sync --frozen
```

将 `MOSSWORK_WORKBENCH_ROOT` 设为该目录的绝对路径后启动 mosswork。默认读取 `/opt/workbench`，该目录不存在时读取服务进程当前目录下的 `output/workbench`。服务启动时加载题库，更新 WorkBench 后需要重启服务。

1. 管理员进入「管理 → Agent 评测」。点击一个或多个分类，或按中文题目、英文原题或题号搜索。点击题目查看完整中文题面，或全选匹配结果。
2. 先选择题目，再点击底部的「批量选择专家」，勾选一位或两位专家并确认。点击单题旁的专家名称可单独修改分配。可选范围为当前管理员拥有、已启动、空闲且有可用模型的专家。
3. 确认执行次数后开始评测。双专家同题并行，每次尝试使用独立的 WorkBench 初始状态。离开页面后可从「评测历史」继续查看或取消。
4. 在结果中选择「双专家对比」，查看每位专家的中文答复和操作记录。执行期间会逐步显示工具操作，邮件搜索会列出返回的邮件编号、时间和地址。删除操作显示模拟记录是否已删除。历史评测按当时保存的操作记录展示。通过率按已判定的尝试计算。

### 核对工具调用

选题页的「模拟工具清单」列出当前 WorkBench 环境提供的全部工具。每道题都会向模型提供同一套工具，分类只影响选题。模型自行选择调用哪些工具、传入什么参数。专家日常使用的连接器和 MCP 工具不会加入评测。发送邮件、修改客户或删除日程等操作只影响本次尝试的模拟数据。

报告可按调用工具筛选，同题的两位专家会一起显示。展开操作可查看模型调用名、原始参数、耗时和最多 1,024 个字符的返回预览。例如模型调用 `email.delete_email` 对应的函数名为 `email_delete_email`。被拒绝的参数会计入调用记录，但不会加入评分重放。历史报告仅显示当时保存的信息。

通过与否取决于最终状态校验。写操作匹配单独比较有副作用的操作与参考操作，额外的只读查询不影响这一项。

新评测完成后，点击结果中的「查看会话」，或在专家的会话列表中打开「WorkBench · 题号」。每次尝试独立保存模型收到的题目、工具调用、工具返回和最终答复。会话界面使用中文题面、操作说明和答复，原始消息保存在会话历史中。图表预览根据实际调用的日期、指标和模拟访问数据绘制。WorkBench 的绘图工具只登记路径，预览图由客户端生成。

评测会话使用专家的模型、生成参数、系统提示词和 `AGENTS.md`、`SOUL.md`、`IDENTITY.md`。工具范围限于 WorkBench 模拟环境。WorkBench 的 `compute_metrics` 重放工具调用，按最终状态判定通过和意外副作用。评测会消耗模型额度。

## 版本评测

使用 `mosswork agent-eval` 在测试站对比服务端专家的两个版本。每次尝试使用独立专家、会话和工作区，经过服务器现有的 HTTP 和对话 WebSocket 接口。

## 准备测试站

使用专用测试账号和脱敏的输入文件。账号需要创建专家、写入工作区和发送对话的权限。按站点的用户策略给测试账号设置 Token 配额。版本文件中的 `max_iters` 和 `max_tokens` 分别限定 LangGraph 步数和单次模型输出额度。使用 Docker 隔离来验收实际沙箱。外部系统的写操作使用测试连接器或回放服务，样例仅操作本地 CSV。

将测试账号的访问令牌存入仅本人可读的文件。把两份版本文件的 `model` 改为测试站已启用的 `供应商/模型`，并填写实际的 `code_revision` 和 `skills_revision`。评测使用 `general-assistant` 模板，首轮即加载版本文件中的提示词。通过 `skill_package_ids` 选择测试站上的技能包。同一站点可以比较提示词、技能或模型配置。比较不同代码构建时，使用 `--candidate-server` 和 `--candidate-token-file` 指定另一个测试站及其账号令牌。

## 执行样例

仓库的 `src/octop/infra/agent_eval/samples/sales_summary` 包含十个合成订单用例、基线配置和一份故意漏掉总金额列的候选配置。用工作副本填写版本信息后运行。

```bash
mosswork agent-eval run \
  --server http://127.0.0.1:8088 \
  --token-file /private/test-token \
  --dataset src/octop/infra/agent_eval/samples/sales_summary/dataset.json \
  --baseline /private/baseline.json \
  --candidate /private/candidate.json \
  --output /private/eval-sales-001
```

每例默认 180 秒，默认串行，可通过 `--concurrency` 提高并发。遇到输出波动时使用 `--repeat 3`。输出目录由命令创建，每次运行使用新的目录。

用例声明输入提示、夹具和一个或多个断言。首期支持文件存在、CSV 列名、CSV 指定数据行的数值、回复包含指定文本。为用例设置 `review` 可以在自动断言通过后等待人工复核。

## 查看及恢复结果

点击「查看样例」可预览内置订单用例、输入文件、提示词和验证规则，也可打开样例报告查看漏列的回归效果。点击「打开测试目录」选择包含 `dataset.json` 的用例目录，可浏览自己的用例。也可以用「选择文件」选取 `dataset.json` 和对应输入文件。在线运行使用内置用例。

同一个目录入口也接受包含 `run.json` 和 `results.jsonl` 的评测输出目录，可对比两版通过率、查看断言明细、下载产物或打开已关联的 Langfuse trace。目录文件由浏览器读取。

输出目录包含 `run.json`、`results.jsonl`、`artifacts/` 和 `report.md`。报告逐例记录自动断言、执行故障、待人工复核和未完成的尝试。通过率按已判定通过和失败计算。报告会提示双边结果一致可判定时的回归，以及重复运行中的结果波动。

中断后运行 `mosswork agent-eval report /private/eval-sales-001`，根据本地记录重新生成报告。通过结果中的 `agent_id` 在测试站核对超时、中断或等待审批的专家，确认任务结束后清理。报告和产物应保存在测试环境。

如测试站已启用 Langfuse，可以在运行评测的机器上临时提供测试项目的 `LANGFUSE_BASE_URL`、`LANGFUSE_PUBLIC_KEY` 和 `LANGFUSE_SECRET_KEY`。运行 `mosswork agent-eval sync-traces /private/eval-sales-001` 关联 trace。追加 `--scores` 同步确定性断言分数。同步使用每次尝试的独立会话和评测标识核对 trace，同步中断可重跑，分数使用稳定标识。比较两个站点时，两站使用同一个测试 Langfuse 项目。
