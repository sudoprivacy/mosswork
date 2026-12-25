# WorkBench Agent 评测重新设计方案

## 目标

管理员在 dashboard 中完成以下流程

1. 选择固定版本的 WorkBench 题库
2. 按领域、关键词和任务行选择题目
3. 选择 mosswork 专家，并把题目分配给专家
4. 启动评测并查看每道题的执行进度
5. 由 WorkBench 独立验证最终状态
6. 查看通过率、失败原因、错误副作用和原始结果

Agent 只负责完成题目。题目定义、沙箱状态、预期结果和验证逻辑均由固定版本的 WorkBench 提供。mosswork 不复制 WorkBench 的判断规则。

## 当前实现与新方案的差异

现有 `/admin/agent-eval` 页面以基线版本和候选版本为中心，使用 mosswork 自己的 dataset、fixture 和 assertion。新页面改为一次运行一个 WorkBench 任务集合，支持多个专家分别领取任务。

现有基线/候选评测代码保留为历史兼容入口。新页面和新 API 使用 WorkBench 评测模式，历史结果仍可读取。

当前 WorkBench 仓库提供六类 CSV 题库和 Python 状态评估逻辑。接入时必须固定 WorkBench commit、任务文件哈希和验证器版本，并将这三项写入每次运行的 manifest。

## 页面结构

### 评测首页

页面地址继续使用 `/admin/agent-eval`。

顶部显示页面标题、WorkBench 版本和“新建评测”按钮。下方显示最近运行的摘要卡片

- 运行中数量
- 最近一次通过率
- 最近一次完成题数
- 副作用题数

运行历史表显示运行时间、WorkBench 数据集、专家数量、题目数量、通过率、运行状态和查看结果入口。

### 新建评测向导

向导分为四步，页面顶部显示步骤条。离开页面后配置保存在浏览器状态中，服务端启动后由运行记录负责继续执行。

#### 第一步 选择题目

```text
WorkBench 题库  [v2 / commit abc123]                 [刷新题目]

┌──────────────┬──────────────────────────┬──────────────────────────┐
│ 分类         │ 题目列表                 │ 题目预览                 │
├──────────────┼──────────────────────────┼──────────────────────────┤
│ 全部         │ 搜索 [关键词__________]  │ 请选择一道题目           │
│ 邮件 90      │ [全部模板 ▼]             │                          │
│ 日历 110     │ □ Delete my last email  │                          │
│ CRM 80       │ □ Cancel my first...    │                          │
│ 分析 120     │ □ Update opportunity    │                          │
│ 项目管理 80  │                          │                          │
│ 跨领域 210   │ 已选择 12 道题目         │                          │
└──────────────┴──────────────────────────┴──────────────────────────┘

[上一页] [1] [2] [3] ... [下一步]
```

分类栏是主动选择入口。管理员可以先点击邮件、日历、CRM、分析、项目管理或跨领域，再在该分类下继续筛选题目。分类支持多选，页面显示每个分类的题目总数和已选数量。

搜索框只过滤当前分类范围。搜索支持题目文本、模板名称和任务 ID。管理员可以只使用分类选择，不输入关键词，也可以先分类后搜索。

题目列表展示 WorkBench 提供的任务文本、领域、模板、任务 ID和选择状态。点击列表行后，右侧预览区展示完整题目内容、任务领域、模板名称、WorkBench 版本、任务哈希和当前分配专家。题目预览区提供“加入选择”和“移出选择”按钮，也支持在列表中使用复选框批量选择。

页面不展示可编辑的 outcome 和验证答案。管理员只能查看题目内容和 WorkBench 元数据，避免在做题前暴露验证细节。

#### 第二步 分配专家

采用任务列表和专家卡片的双栏布局。先在任务列表中勾选题目，再点击专家卡片的“分配选中题目”。同一道题最多可以分配给两个专家。两个专家会并行执行同一道题，每个专家使用独立的 WorkBench 状态和独立的验证结果。

```text
待分配题目 12                                    专家
┌─────────────────────────────┐        ┌─────────────────────────────┐
│ □ 邮件  Delete my last...   │        │ [头像] 销售助理专家           │
│ □ 日历  Cancel my first...  │        │ 模型 gpt-5.4 · 已就绪        │
│ □ CRM    Update the lead... │        │ 已分配 6 题     [分配选中]    │
└─────────────────────────────┘        ├─────────────────────────────┤
                                         │ [头像] 行政日程专家           │
                                         │ 模型 claude... · 已就绪      │
                                         │ 已分配 4 题     [分配选中]    │
                                         └─────────────────────────────┘

未分配 2 题 · 4 题已分配给两个专家       [按领域自动分配] [下一步]
```

专家卡片只展示可运行的专家。未启动、无模型、无工作区或当前被锁定的专家不可选择，并显示原因。管理员可以使用“按领域自动分配”把题目分给匹配的专家，然后逐题调整。

每道题显示专家槽位

```text
题目                                     专家 1             专家 2
Delete my last email from Nadia          销售助理专家       行政助理专家
Cancel my first meeting on December 13   行政日程专家       —
```

第二个专家槽位用于并行对比。选择第三个专家时页面直接提示每道题最多支持两个专家，管理员需要先移除已有专家。

#### 第三步 运行设置

运行设置保持最少字段

- 每题重复次数，默认 1，范围 1 到 3
- 并发数，默认 1，受服务端限制
- 单题超时
- 失败任务是否重试
- 是否在 Agent 完成后保留工作区产物

专家使用各自当前保存的模型和配置。页面显示最终解析到的模型快照，避免运行过程中专家配置变化导致结果无法复现。WorkBench 数据集和 verifier 版本只读。

#### 第四步 确认并开始

确认页按专家汇总题目数量，并列出未分配题目、重复题目和不可运行专家。只有所有题目都有专家且没有运行配置错误时，“开始评测”按钮可用。

```text
WorkBench v2 · abc123
题目 12 · 专家 3 · 预计尝试 16 · 重复 1 次

销售助理专家       邮件 4 · CRM 2 · 对比题 2
行政日程专家       日历 3 · 对比题 2
数据分析专家       分析 3

验证方式           WorkBench 状态验证
结果文件           WorkBench 原生 CSV + JSON 报告

[返回分配]                                      [开始评测]
```

### 运行中页面

运行页把 Agent 执行和 WorkBench 验证拆成两个状态

- Agent 执行中
- 等待验证
- WorkBench 通过
- WorkBench 失败
- 副作用
- 基础设施错误
- 已取消

页面顶部按专家显示进度条。下面的任务表支持按专家、领域和状态筛选。每行显示任务文本、专家、Agent 耗时、验证耗时和当前状态。两个专家执行同一道题时，任务行展开为两个结果列。验证失败时显示 WorkBench 返回的结构化差异，不由 mosswork 重新解释为主观评分。

### 结果页面

结果页顶部显示以下指标

- 通过率
- 已验证题数
- 失败题数
- 副作用题数
- 基础设施错误数
- 平均 Agent 耗时

下面提供四个视图

1. **按专家**，比较不同专家在相同题库上的通过率和副作用
2. **按领域**，查看邮件、日历、CRM 等领域的完成情况
3. **按题目**，查看题目、专家、WorkBench verdict、失败详情和执行产物
4. **专家对比**，只显示两个专家共同完成的题目，并排展示通过状态、耗时、验证差异和原始结果

结果下载保持 WorkBench 原生格式，并额外附带 mosswork manifest。下载包包含题库版本、题目选择、专家配置快照、Agent 轨迹引用、WorkBench 原始结果和汇总报告。

## 后端设计

### 运行配置

每次运行保存不可变的配置快照

```json
{
  "dataset": {
    "name": "workbench",
    "revision": "abc123",
    "files_sha256": {},
    "domains": ["email", "calendar"]
  },
  "tasks": [
    {"task_id": "email-000", "source_row": 0, "domain": "email"}
  ],
  "assignments": [
    {"task_id": "email-000", "agent_ids": ["01H...", "01J..."]}
  ],
  "repeat": 1,
  "concurrency": 1,
  "timeout_seconds": 300,
  "keep_workspace": false
}
```

`task_id` 使用数据集版本内稳定的领域和行号组合。每个任务的 `agent_ids` 最多包含两个专家。运行记录同时保存任务文本哈希，因此题库行号变化时不会误用旧结果。

### 执行链路

```mermaid
flowchart LR
  A[Dashboard 选择题目] --> B[创建 WorkBench run manifest]
  B --> C[为每个任务创建隔离 Agent 会话]
  C --> D[加载 WorkBench 任务状态和工具]
  D --> E[Mosswork 专家完成题目]
  E --> F[WorkBench 独立 verifier]
  F --> G[保存原始结果和结构化 verdict]
  G --> H[Dashboard 读取进度和报告]
```

WorkBench 任务和验证在独立的 adapter 进程中运行。mosswork 只负责调度专家、传递任务、收集 Agent 轨迹和保存运行记录。adapter 负责加载题目、创建隔离状态、提供 WorkBench 工具、执行验证和返回原始结果。

首期不把 WorkBench 的 `is_correct`、`has_side_effects` 或状态比较逻辑复制到 mosswork。adapter 只调用固定 WorkBench 版本的公开或稳定入口。若 WorkBench 没有稳定 Python API，则先在 WorkBench 目录增加一个最小 CLI 入口，再由 mosswork 通过子进程调用。

### API 规划

```text
GET    /api/admin/agent-eval/workbench/datasets
GET    /api/admin/agent-eval/workbench/datasets/{revision}/categories
GET    /api/admin/agent-eval/workbench/datasets/{revision}/tasks?category=&q=&page=&page_size=
GET    /api/admin/agent-eval/workbench/datasets/{revision}/tasks/{task_id}
POST   /api/admin/agent-eval/workbench/runs
GET    /api/admin/agent-eval/workbench/runs
GET    /api/admin/agent-eval/workbench/runs/{run_id}
GET    /api/admin/agent-eval/workbench/runs/{run_id}/tasks
POST   /api/admin/agent-eval/workbench/runs/{run_id}/cancel
GET    /api/admin/agent-eval/workbench/runs/{run_id}/files/{name}
```

题目列表接口返回分类计数、分页结果和题目预览所需的完整任务文本。`GET /tasks/{task_id}` 可以单独读取题目详情，但不会返回 outcome 或验证答案。

`POST /runs` 接收题目 ID、最多两个专家的分配和运行参数。它拒绝没有专家分配的题目、超过两个专家、不可运行专家、数据集版本不一致和重复使用中的 Agent 工作区。

### 与现有评测代码的处理

现有基线/候选评测代码不直接改造成 WorkBench runner。新模式单独放在 `infra/agent_eval/workbench/`，避免继续把两种评测协议混在一起。现有 `/api/admin/agent-eval/runs` 保持兼容，新 WorkBench API 使用明确的 `/workbench/` 路径。

## 分阶段实现

### 第一阶段

- 固定 WorkBench revision 和题库清单
- 建立独立 adapter CLI
- 支持单个专家、单个任务、独立验证
- 写入原始 WorkBench 结果和 verdict
- 用本地结果跑通 API

### 第二阶段

- 实现题目浏览和筛选
- 实现专家分配矩阵
- 实现单次运行和实时进度
- 结果页展示 WorkBench 原始验证结果

### 第三阶段

- 多专家并发
- 重复运行和波动统计
- 失败重试
- 结果下载和历史运行对比

## 验收标准

- 页面可以只选择一个领域的部分题目
- 一个运行可以把不同题目分给不同专家
- 同一道题最多可以同时分配给两个专家
- 两个专家的同题结果使用独立状态并可以并排比较
- Agent 结束后，验证器可以在无 LLM 裁判的情况下独立运行
- 验证器输出由 WorkBench 生成，mosswork 不改变通过规则
- 任意运行都可以从 manifest 恢复题目版本、专家配置和验证器版本
- 结果页能区分 Agent 失败、WorkBench 失败和基础设施失败

## 需要维护者确认的产品决策

1. 新 WorkBench 模式是否替换现有 `/admin/agent-eval` 主页面，还是与旧的基线/候选模式并列显示
2. 专家是否允许使用当前工作区中的真实外部连接器。默认方案使用 WorkBench 隔离工具和状态，不连接生产数据
3. 同一道题是否需要在一次运行中比较多个专家。默认方案要求通过“复制为比较任务”显式开启
