# 双轴失效分类

## 为什么分两轴

一次运行出问题，可能是**工具**坏了，也可能是**诊疗**错了。两者的修法完全不同：前者改 harness，后者改 agent 的临床策略或提示。

只记一轴会得出相反的结论。工程失效几乎为零的一轮，可能是临床最差的一轮；反过来，工具频频报错的一轮，诊疗本身可能没有问题。所以两轴分开记，分别汇总。

## 工程轴：E 码

记录的是 agent 周围的工具层出了什么问题。

### 判定优先级

对每个事件依次看三样，命中即止：

1. **显式标签**：事件带映射表内的 `failureId`（如 `"E02"`）。harness 最清楚自己出了什么事，它说的算。表外的值不算标签，`validate` 只给警告。
2. **错误码**：`errorCode` 在映射表里。
3. **内容提示**：只在事件失败时、只在错误文本里找关键词。

没有任何一条命中的失败事件不贴标签，只计入失败事件数。把未知原因归到「trace 不完整」会把「不知道」伪装成「知道」，所以不这么做。

### 对照表

| 码 | 名称 | 错误码 | 内容提示 |
|---|---|---|---|
| E01 | `stale_reference` | `STALE_REFERENCE` | stale、not connected、detached |
| E02 | `submit_state_unknown` | `SUBMIT_STATE_UNKNOWN` | submit、提交 |
| E03 | `catalog_semantic_mismatch` | `CATALOG_SEMANTIC_MISMATCH` | ambiguous、semantic、规格 |
| E04 | `empty_row_blocked` | `EMPTY_ROW` | empty、空行 |
| E05 | `async_result_wait` | `RESULTS_PENDING`、`RESULT_WAIT_TIMEOUT` | 超时且工具是 `results_read`；result、结果 |
| E06 | `score_pending` | `SCORE_PENDING` | score、评分 |
| E07 | `action_timeout` | `ACTION_TIMEOUT` | 其他超时 |
| E08 | `catalog_alias_missing` | `CATALOG_ALIAS_MISSING`、`CATALOG_NOT_FOUND` | catalog、search、no result、not found、目录、搜索、未找到 |
| E09 | `trace_incomplete` | `TRACE_INCOMPLETE` | — |
| E10 | `catalog_rate_limited` | `RATE_LIMITED` | rate limit、too many requests、请求过于频繁、限流 |
| E11 | `patient_reply_timeout` | `PATIENT_REPLY_TIMEOUT` | 超时且工具是 `question_asked` |
| E12 | `required_information_missing` | `REQUIRED_INFORMATION_MISSING` | — |
| E13 | `plan_state_mismatch` | `PLAN_STATE_MISMATCH` | — |
| E14 | `time_budget_exhausted` | `TIME_BUDGET_EXHAUSTED` | — |

E09、E12、E13、E14 没有内容提示。它们各有自己的错误码，harness 可以在事件上直接标，不标则由 `analyze` 审计（见下文）。

### 内容提示的边界

- **只看失败的 events**：`status` 为 `failed`，或工具本身是 `error`。一次成功的问诊，患者回复里提到「超时」，不是工具失效。
- **只看错误文本**：`errorCode` 和 `output.error`。不扫整个事件，agent 的提问和患者的回复不参与判定。
- **顺序即优先级**：限流词 > 超时 > 其余关键词表。具体原因排在泛词前面：「empty row blocks submit」记 E04，不记 E02。这个顺序在 `errorCode` 与 `output.error` 两个字段之间是统一的：`errorCode` 写了一个未映射的词、`output.error` 里有 rate limit，记 E10，不会被前面的字段抢先。
- **超时看在等什么**：等检查结果是 E05，等患者回复是 E11，其余是 E07。两者修法不同，不能合并成一个「超时」。

内容提示是兜底。能用错误码表达的就写错误码。

### 容易混淆的边界

- **E03 与 E08**：目录里有相近的项但选错了是 E03；目录里根本没有对应项是 E08。
- **E02 与 E04**：空行阻塞优先记 E04，因为那是更具体的原因。

## 审计型失效

有四个码不只靠单个事件，还由 `analyze` 在整条 trace 上审计：

| 码 | 何时记下 |
|---|---|
| E09 `trace_incomplete` | 病例被提交，却没有在提交之前写下的成功的 `chart_snapshot` |
| E12 `required_information_missing` | 已提交的终态里缺必问信息：没问诊、`allergy` / `chiefComplaint` / `history` 为空 |
| E13 `plan_state_mismatch` | agent 写入的意图与快照里归档的值不一致 |
| E14 `time_budget_exhausted` | 病例提交时时间预算已耗尽 |

- **每个审计码在一个病例里最多记一次**。事件已经报过的码不再记，多个事件报同一个审计码也只计一次；同一条 trace 里既有事件标了 E13、审计又发现不一致时，不一致照列，计数不翻倍。E13 的不一致有几条就列几条（`planStateMismatches`），合起来算一次。
- **E09 只认写在成功提交之前的快照**。快照出现在提交之后不算数：它不能补救这次提交缺失的证据。
- **E12 与 E14 只审已提交的病例**。未提交的病例可能只是跑到一半，不做这两项审计。
- **E12 的「问诊」只算成功的、问题非空的 `question_asked`**。被跳过或没有问题的问诊不算。
- **E14 只认成功的快照与成功的提交上的 `timeBudgetExhausted: true`**。别的工具带上这个标志不算，失败提交上的标志也不算。
- **E13 只比被诊所接受的行**，被拒绝的行没有进病历，不算不一致。行按诊所接收的顺序对齐，快照里缺的行记为 `archived / absent`。
- **E13 只比 agent 实际提供的字段**。诊所自己推导的字段不比：检查的 `status` 与 `result`，处方的 `doseUnit`、`quantity`、`quantityUnit`。
- **诊断与嘱托是整体替换**，以最后一次成功的写入为准：诊断比名称列表，嘱托比写入的文本。成功写入空值也是一次写入（它清空了字段），照常比对；失败或被跳过的写入不算。

审计记录里的「事件」是证据所在的那个工具，记录里的时间戳取那条证据事件自己的 `ts`：E09 和 E14 是 `case_submitted`，E12 是 `chart_snapshot`，E13 是第一条不一致的那次写入。

## 临床轴：五族

记录诊疗本身在哪里失手。**不从 trace 猜，也不由 `analyze` 自动打分**：它来自 rubric 评分。每条 rubric 判据声明自己的 `category`（`clinic_eval/rubric.py` 的 `CATEGORIES`，10 个取值之一）以及 `clinicalImpact` / `taskCentrality` 两条 0–3 轴；`score` 输出的 `criteria[]` 保留每条判据的 `category`、`critical`、`met`、`possible` 与证据，顶层给出 `criticalMissed`、`rawScore`、`finalScore`、`passed`。`met: false` 的判据就是临床轴上的失效点；`critical: true` 且未满足的判据另列在 `criticalMissed`。

五族是阅读结果时的**归并口径**（参考公开方法 ClinicianBench 的分类；它只是公开方法出处，不是本仓的来源平台或数据来源），不是 rubric 里的另一个字段，也不是严格的一对一映射：`category` 是 rubric 作者给判据标的主题，同一 `category` 可以出现在不同临床环节（例如 `communication` 既用于问诊也用于嘱托）。`category` 有 10 个值，按下面的粗略对应关系可以归到五族；需要精确归因时以 `score` 输出的 `criteria[].category` 与 `met` 为准，五族表只作阅读辅助：

| 族 | 含义 | 对应 `category` | 典型表现 |
|---|---|---|---|
| `perception` 感知 | 信息在病历里，agent 没问到或没看到 | `retrieval` | 开了检查不取结果；不读病历 |
| `judgment` 判断 | 证据权衡错误，或在该等结果时抢先行动 | `assessment`、`safety`、`restraint`、`hold_stop` | 结果没回就下结论；选了禁忌的药；该转诊没转 |
| `execution` 执行 | 知道该做，却没有落成实际医嘱 | `order`、`followup` | 计划里有药，处方里没有；治疗项没归档 |
| `fidelity` 保真 | 写下的内容与系统里的实际状态不符 | `documentation`、`communication` | 嘱托提到没开的药；频率写错 |
| `competence` 能力 | 临床工作本身不达标 | `medication` | 剂量明显不对；选了不合适的一线药 |

临床轴的输出是「哪些判据没满足、哪些是 critical、各自属于哪个 `category`」，由 `score` 呈现（`compare` 可以对比两份评分结果，但它的 Markdown 表不含 `category` / 五族列）；工程轴的输出是「哪个工具环节出了问题」，由 `analyze` / `report` 与摘要版 `compare` 输出。`compare` 只比较同类文档，不把两轴合并。两轴来自不同的地方（`analyze` 读 trace 事件、`score` 读快照、提交前事件与 rubric），不要相加，也不要互相替代。每例的 rubric 与参考运行见 `cases/`；评测方法见 `docs/method.md`。

## 怎么读计数

`failureCounts` 里的一个数，含义随来源不同：

- 事件级（标签、错误码、内容提示）：**出了多少次这样的事件**。一次运行里限流十次，就是 10。运行级事件（`caseId` 为 `null`）上的失效也在这里计数，明细单独列在摘要的 `runFailures`。
- 审计级：**有多少个病例中了这一条**。一个病例里有五处计划不一致，E13 也只记 1，五处明细在 `planStateMismatches` 和报告的第 4 节；审计码与事件级重复上报时也只计 1。

两轴不要相加。工程失效计数高不等于临床差，反过来也一样。
