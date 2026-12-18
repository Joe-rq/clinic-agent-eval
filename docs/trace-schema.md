# Trace Schema v1

一条 trace 是一个 JSONL 文件，每行一个事件。事件有两个来源：诊所服务端写下的**权威记录**（谁在什么时候调用了什么、系统实际归档了什么），以及 agent 一侧的补充记录。

评分只信前者。agent 说自己开了什么药不算数，病历里归档了什么才算数。

## 事件信封

每个事件都带齐以下字段：

```json
{
  "ts": "2026-01-01T00:00:00.000Z",
  "runId": "run-demo",
  "caseId": "case-demo",
  "actionId": "a-0001",
  "tool": "question_asked",
  "input": {"question": "哪里不舒服？"},
  "output": {"reply": "咳嗽。"},
  "durationMs": 12,
  "status": "success",
  "errorCode": null
}
```

| 字段 | 说明 |
|---|---|
| `ts` | RFC 3339 时间戳，如 `2026-01-01T00:00:00.123Z` 或带 `+08:00` 偏移；必须带时区；同一文件内单调不减 |
| `runId` | 一次运行一个；一个文件里只能出现一个 |
| `caseId` | 病例标识，非空字符串；运行级事件为 `null` |
| `actionId` | 非空字符串，全文件唯一 |
| `tool` | 工具名，同时就是事件类型 |
| `input` / `output` | 结构化对象，不放大段页面文本 |
| `durationMs` | 非负数 |
| `status` | `success` / `failed` / `partial` / `skipped` |
| `errorCode` | 失败时的机器可读错误码 |
| `failureId`（可选） | harness 给事件显式贴的工程失效码，如 `"E02"`；优先级最高，见[失效分类](failure-taxonomy.md) |
| `type`（可选） | 显式事件类型；不写时以 `tool` 为准 |

## 工具词表

| 工具 | 层级 | 输入 | 输出 | 写入方式 |
|---|---|---|---|---|
| `run_started` / `run_completed` | 运行 | 运行配置 | — | — |
| `chart_read` | 病例 | — | 当前病历 | — |
| `question_asked` | 病例 | `question` | `reply`、命中的话题 | — |
| `catalog_search` | 病例 | `kind`、`query` | 候选项 | — |
| `tests_ordered` | 病例 | `names` | `accepted`、`rejected` | 追加 |
| `results_read` | 病例 | — | `status`（`ready` / `pending`）、结果 | — |
| `diagnosis_saved` | 病例 | `items` | 归档的诊断 | 整体替换 |
| `prescriptions_issued` | 病例 | `rows` | `accepted`、`rejected` | 追加 |
| `treatments_issued` | 病例 | `items` | `accepted`、`rejected` | 追加 |
| `instructions_saved` | 病例 | `instructions` | 归档的嘱托 | 整体替换 |
| `chart_snapshot` | 病例 | — | 病历终态 | — |
| `case_submitted` | 病例 | — | `timeBudgetExhausted`、`remainingSeconds` | — |
| `error` / `handoff` | 任意 | — | — | — |

不在词表里的工具名可以出现，校验时给警告而不是报错，留给自定义 harness 使用。

### 写入工具的两种语义

- **追加**：每次调用往病历里加行。输出里的 `accepted` 列出被诊所收下的行，`index` 指向输入里的行；`rejected` 列出被拒的行。被拒的行没有进病历。
- **整体替换**：每次调用覆盖整个字段，以最后一次成功的写入为准。

`analyze` 的 E13 审计按这两种语义把 agent 的计划和快照逐字段比对，见[失效分类](failure-taxonomy.md)。

## 病历快照

`chart_snapshot` 是一个病例的权威终态。只有 `status` 为 `success`、`output` 是非空对象的事件，才算写下了快照。字段固定：

| 字段 | 类型 | 说明 |
|---|---|---|
| `chiefComplaint`、`history`、`pastHistory`、`familyHistory`、`allergy`、`physicalExam`、`instructions` | 字符串 | 文本字段，可为空 |
| `tests` | 列表 | 每项 `{name, status, result}`，`status` 只能是 `resulted` 或 `pending` |
| `diagnosis` | 列表 | 每项 `{name, certainty}`，`certainty` 只能是 `confirmed` 或 `possible` |
| `prescriptions` | 列表 | 每项 `{medication, route, dose, doseUnit, frequency, days, quantity, quantityUnit}` |
| `treatments` | 列表 | 每项 `{name, frequency, total}` |
| `remainingSeconds` | 数值或 `null` | 快照时刻的剩余时间预算 |
| `timeBudgetExhausted` | 布尔 | 是否因预算耗尽被提交 |

`allergy`、`chiefComplaint`、`history` 三项在已提交的终态里不能为空，缺了记 E12。

## 结构规则

一个病例只能这样收尾：

```text
… 任意病例事件 … → chart_snapshot → case_submitted →（之后不再有该病例的事件）
```

- 提交前必须有且只有一个 `chart_snapshot`；
- 快照必须写在提交之前；
- 提交之后不能再出现该病例的事件（`error`、`handoff` 除外）。

只有 `status` 为 `success` 的 `case_submitted` 才是一次提交。失败的是一次被拒的尝试，病例可以之后再提交。

没有快照就被提交的病例，真实状态事后无法还原，所以校验直接判错，分析时记 E09。

## 读取与校验

读文件：UTF-8（允许开头的 BOM），一行一个 JSON 对象，空白行忽略。坏掉的行、`NaN` / `Infinity`、嵌套超过 64 层，都报错并给出行号，退出码是 2。读不了的输入不会被当成「没问题」。

`validate` 对每个事件检查：

- 信封字段齐全、形态正确：`tool`、`actionId`、`runId`、`caseId`、`failureId`、`status` 要么是正确的字符串，要么是该为 `null` 的位置上的 `null`；空串、数字、数组、对象都不行；
- `ts` 能按上面的格式解析，且不早于上一个事件；
- `actionId` 不重复，`runId` 只有一个；
- 运行级工具的 `caseId` 必须是 `null`，病例工具必须带 `caseId`；
- 隐私规则（见下）；
- 病例结构（见上），以及 `chart_snapshot` 的 `output` 是一份合法的病历。

警告不改变退出码：空 trace、失败事件没有 `errorCode`、词表外的工具名、映射表外的 `failureId`。前者留给自定义 harness，后者多半是拼错了。

## 摘要

`analyze` 把一条 trace 压成逐病例的摘要：

- 每个病例的事件数、起止与跨度、问诊列表（`questions[].question`）、是否提交、预算是否耗尽、快照终态 `finalState`，以及从快照数出的检查、诊断、处方、治疗、嘱托；
- `gapsGe60s`：相邻事件间隔不少于 60 秒的记录，只按能解析的 `ts` 计算；
- `failures`：工程轴失效。`source` 标明依据是 `tagged`（显式标签）、`error_code`（错误码）、`content`（错误文本里的关键词）还是 `audit`（病例级审计）；
- `planStateMismatches`：计划与快照不一致的逐条清单。

`--metadata` 把一份运行配置（如 agent 名称、交互模式）绑进摘要的 `metadata`，报告的概览表会显示。

摘要里的长文本截到 200 字：摘要要能一眼读完，原文留在 trace 里。

## 隐私规则

规则只在一处定义（`clinic_eval/privacy.py`），`validate` 和 `redact` 共用：`validate` 判错的每一类，`redact` 都能清掉。检查的是解码后的每个字符串，对象的键也算，报错时给出所在位置。

| 内容 | `validate` | `redact` |
|---|---|---|
| 邮箱、手机号 | 判错 | 替换为 `[EMAIL]`、`[PHONE]` |
| 令牌、Cookie、私钥块 | 判错 | 替换为 `[TOKEN]`（私钥整块替换，不只换头部） |
| 机器相关的绝对路径：盘符路径、UNC 路径、`/Users`、`/home`、`/root`、`/tmp`、`/var`、`/etc` 等目录下 | 判错 | 替换为 `[PATH]` |
| 身份字段：`demographic`、`patientName`、`realName`、`accountId` | 出现即判错，值为空也一样 | 删除 |
| 任意深度的 `text` 键 | 判错 | 删除 |
| 不成对的代理字符 | 判错 | 替换为 U+FFFD |
| HTML 页面标记 | 判错 | **不处理** |

令牌规则认的是形态：`sk-` 开头的长串、`Bearer` 后面的凭据、写成 `name=value` 的 Cookie 头。句子里出现 cookie 一词不算。

`text` 这个键名保留给页面转储，结构化文本各用自己的键名（`question`、`reply`、`instructions`、`error`）。

HTML 页面内容 `redact` 清不掉：这类问题要在采集端改成结构化字段，脱敏解决不了。

## 写出文件

`analyze`、`report`、`redact` 都是先写完临时文件再替换目标，写一半失败不会留下被截断的输出。`--output` 指向输入文件会被拒绝；`redact` 除外，它允许原地脱敏。
