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
| `ts` | ISO-8601 时间戳，必须带时区；同一 run 内单调不减 |
| `runId` | 一次运行一个；一个文件里只能出现一个 |
| `caseId` | 病例标识；运行级事件为 `null` |
| `actionId` | 全文件唯一 |
| `tool` | 工具名，同时就是事件类型（显式的 `type` 字段优先） |
| `input` / `output` | 结构化对象，不放大段页面文本 |
| `durationMs` | 非负数 |
| `status` | `success` / `failed` / `partial` / `skipped` |
| `errorCode` | 失败时的机器可读错误码 |

## 工具词表

| 工具 | 层级 | 输入 | 输出 |
|---|---|---|---|
| `run_started` / `run_completed` | 运行 | 运行配置 | — |
| `chart_read` | 病例 | — | 当前病历 |
| `question_asked` | 病例 | `question` | `reply`、命中的话题 |
| `catalog_search` | 病例 | `kind`、`query` | 候选项 |
| `tests_ordered` | 病例 | `names` | `accepted`、`rejected` |
| `results_read` | 病例 | — | `status`（`ready` / `pending`）、结果 |
| `diagnosis_saved` | 病例 | `items`（整体替换） | 归档的诊断 |
| `prescriptions_issued` | 病例 | `rows`（追加） | `accepted`、`rejected` |
| `treatments_issued` | 病例 | `items`（追加） | `accepted`、`rejected` |
| `instructions_saved` | 病例 | `text`（整体替换） | 归档的嘱托 |
| `chart_snapshot` | 病例 | — | 病历终态 |
| `case_submitted` | 病例 | — | `timeBudgetExhausted`、`remainingSeconds` |
| `error` / `handoff` | 任意 | — | — |

不在词表里的工具名可以出现，校验时给警告而不是报错，留给自定义 harness 使用。

## 病历快照

`chart_snapshot` 是一个病例的权威终态，字段固定：

| 字段 | 类型 | 说明 |
|---|---|---|
| `chiefComplaint`、`history`、`pastHistory`、`familyHistory`、`allergy`、`physicalExam`、`instructions` | 字符串 | 文本字段，可为空 |
| `tests` | 列表 | 每项 `{name, status, result}`，`status` 为 `resulted` 或 `pending` |
| `diagnosis` | 列表 | 每项 `{name, certainty}` |
| `prescriptions` | 列表 | 每项 `{medication, route, dose, doseUnit, frequency, days, quantity, quantityUnit}` |
| `treatments` | 列表 | 每项 `{name, frequency, total}` |
| `remainingSeconds` | 数值或 `null` | 快照时刻的剩余时间预算 |
| `timeBudgetExhausted` | 布尔 | 是否因预算耗尽被提交 |

## 结构规则

一个病例只能这样收尾：

```text
… 任意病例事件 … → chart_snapshot → case_submitted →（之后不再有该病例的事件）
```

- 提交前必须有且只有一个 `chart_snapshot`；
- 快照必须写在提交之前；
- 提交之后不能再出现该病例的事件（`error`、`handoff` 除外）。

没有快照就被提交的病例，真实状态事后无法还原，所以校验直接判错，分析时记 E09。

## 隐私规则

校验遇到以下内容一律判错，需要先跑 `redact`：

- 邮箱、手机号、令牌 / Cookie；
- 身份字段：`demographic`、`patientName`、`realName`、`accountId`；
- 个人绝对路径（用户目录、临时目录、Windows 盘符路径、UNC 路径）；
- 整页文本：`observation` / `before` / `after` / `input` / `output` 下的 `text` 键，或 HTML 页面标记。

`redact` 会把这些替换成占位符并丢弃 `text` 键，但保留 `question_asked` 的问题文本。
