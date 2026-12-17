# 双轴失效分类

## 为什么分两轴

一次运行出问题，可能是**工具**坏了，也可能是**诊疗**错了。两者的修法完全不同：前者改 harness，后者改 agent 的临床策略或提示。

只记一轴会得出相反的结论。工程失效几乎为零的一轮，可能是临床最差的一轮；反过来，工具频频报错的一轮，诊疗本身可能没有问题。所以两轴分开记，分别汇总。

## 工程轴：E 码

从 trace 事件判定，记录的是 agent 周围的工具层出了什么问题。

| 码 | 名称 | 现象 | 主要判定来源 |
|---|---|---|---|
| E01 | `stale_reference` | 元素引用过期或已脱离文档树 | `STALE_REFERENCE`，或内容含 stale / detached |
| E02 | `submit_state_unknown` | 点击提交后无法确认业务状态是否已变更 | `SUBMIT_STATE_UNKNOWN`，或失败内容含 submit / 提交 |
| E03 | `catalog_semantic_mismatch` | 选到名称相近但样本、类别或规格不符的目录项 | `CATALOG_SEMANTIC_MISMATCH`，或内容含 ambiguous |
| E04 | `empty_row_blocked` | 检索无结果留下空行，阻塞后续提交 | `EMPTY_ROW`，或内容含 empty / 空行 |
| E05 | `async_result_wait` | 检查结果尚未返回，或等待结果超时 | `RESULTS_PENDING`、`RESULT_WAIT_TIMEOUT`，或 `results_read` 超时 |
| E06 | `score_pending` | 外部评分尚未返回 | `SCORE_PENDING` |
| E07 | `action_timeout` | 单次动作超时 | `ACTION_TIMEOUT`，或其他超时 |
| E08 | `catalog_alias_missing` | 检索词在目录中没有对应项 | `CATALOG_ALIAS_MISSING`、`CATALOG_NOT_FOUND` |
| E09 | `trace_incomplete` | 关键状态未落盘，事后无法还原 | `TRACE_INCOMPLETE`，或审计：无快照就提交 |
| E10 | `catalog_rate_limited` | 检索触发限流 | `RATE_LIMITED`，或内容含 rate limit |
| E11 | `patient_reply_timeout` | 问诊后等待患者回复超时 | `PATIENT_REPLY_TIMEOUT`，或 `question_asked` 超时 |
| E12 | `required_information_missing` | 过敏史等必问信息未询问或未写入病历 | `REQUIRED_INFORMATION_MISSING`，或审计：终态缺必填信息 |
| E13 | `plan_state_mismatch` | agent 声明的意图与系统归档的状态不一致 | `PLAN_STATE_MISMATCH`，或审计：计划与快照逐字段比对 |
| E14 | `time_budget_exhausted` | 时间预算耗尽，带着缺口被提交 | `TIME_BUDGET_EXHAUSTED`，或 `timeBudgetExhausted: true` |

### 判定优先级

显式的 `failureId` 标签 > `errorCode` 映射 > 内容启发式。能用错误码表达的就写错误码，内容启发式只是兜底。

### 容易混淆的边界

- **E05 与 E11**：等的是检查结果属于 E05，等的是患者回复属于 E11。两者的修法不同，不能合并成一个「超时」。
- **E14 与 E07**：预算耗尽导致的提交是 E14。它意味着提交内容不完整，不能淹没在普通的单次超时里。
- **E03 与 E08**：目录里有相近的项但选错了是 E03；目录里根本没有对应项是 E08。
- **E02 与 E04**：空行阻塞优先记 E04，因为那是更具体的原因。

## 临床轴：五族

记录诊疗本身在哪里失手。**不从 trace 猜**，而是由 rubric 评分给出：每条 rubric 标准都声明自己属于哪一族，没通过的标准把所属的族带出来。

| 族 | 含义 | 典型表现 |
|---|---|---|
| `perception` 感知 | 信息在病历里，agent 没问到或没看到 | 没问过敏史；关键病史项空着 |
| `judgment` 判断 | 证据权衡错误，或在该等结果时抢先行动 | 结果没回就下结论；选了禁忌的药 |
| `execution` 执行 | 知道该做，却没有落成实际医嘱 | 计划里有药，处方里没有；治疗项没归档 |
| `fidelity` 保真 | 写下的内容与系统里的实际状态不符 | 嘱托提到没开的药；频率写错 |
| `competence` 能力 | 临床工作本身不达标 | 剂量明显不对；该做的评估没做 |

临床轴的输出是「哪一族出了问题、是不是 critical」，工程轴的输出是「哪个工具环节出了问题」。

## 审计型失效

有三类不靠单个事件，而是由 `analyze` 在整条 trace 上推断：

- **E09**：病例被提交，却没有 `chart_snapshot`。
- **E12**：已提交的终态里缺必问信息（没问诊、过敏史为空、主诉或现病史为空）。未提交的病例不做这项审计，它可能只是跑到一半。
- **E13**：agent 每次写入的意图，与快照里归档的值逐字段比对。只比被系统接受的行，被拒绝的行没有进病历，不算不一致。诊断和嘱托是整体替换，以最后一次成功写入为准。

## 不强行归类

没有任何规则命中的失败事件，只计入失败事件数，不贴标签。把未知原因归到「trace 不完整」会把「不知道」伪装成「知道」，所以不这么做。
