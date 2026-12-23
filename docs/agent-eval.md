# Agent 评测

使用 `mosswork agent-eval` 在测试站批量运行固定任务，对比服务端专家的两个版本。每次尝试使用独立专家、会话和工作区，经过服务器现有的 HTTP 和对话 WebSocket 接口。

## 从页面运行

管理员进入「管理 → Agent 评测」，选择一个已启用的模型、用例范围和每版重复次数，再点「开始评测」。快速验证跑一个用例，完整评测跑十个。两版使用同一个模型和不同的预设提示词。页面实时显示进度，记录重复尝试及波动。结束后可展开断言、预览 CSV 和下载报告。离开页面后服务端继续执行，在「评测历史」可以回看以往结果。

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
