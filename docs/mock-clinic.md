# Mock Clinic（合成病例会话引擎）

Mock clinic 用一份合成的 CaseSpec 起一个本地会话：一个 agent 通过工具 API 或简易网页向诊所提问、开检查、读结果、写病历、提交；诊所把每一次调用写进**服务端权威 trace**，并在提交时由服务端写入 `chart_snapshot`。评分只读这份 trace 与快照，不信 agent 自述。

纯标准库，默认只绑定 `127.0.0.1`，不联网。

## CaseSpec

一份 JSON 文档（`cases/<caseId>/case.json`，见 `clinic_eval/casefile.py`）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `caseId` | 是 | 非空字符串，写进每个事件 |
| `title` | 否 | 页面标题 |
| `presentation` | 否 | 主诉文本 |
| `initialChart` | 否 | 起始病历文本字段：`chiefComplaint`、`history`、`pastHistory`、`familyHistory`、`allergy`、`physicalExam`，值均为字符串 |
| `catalog` | 否 | 四个列表：`tests`、`diagnoses`、`medications`、`treatments`。每项 `{name, synonyms?, category?}`，同类内 `name` 唯一；`medications` 另有 `doseUnit`、`quantityUnit`、`packSize`（默认 1）、`unitsPerDose`（默认 1） |
| `patientScript` | 否 | 脚本化患者：`{match: 正则, reply: 字符串, topic?: 字符串}`，按顺序取第一条 `match` 命中问题的 |
| `results` | 否 | `{testName: {text, delayMs?}}`，必须恰好覆盖 `catalog.tests` 的每项 |
| `fallbackReply` | 否 | 没有脚本命中时的回复，默认 `我不太清楚。` |
| `timeBudgetSeconds` | 否 | 时间预算，默认 600；`--budget-seconds` 可覆盖 |
| `rubricRef`、`referenceRun` | 否 | 供后续 rubric / 参考 run 引用 |

未知字段、类型不对、正则编译失败、重复目录名都会直接报错（退出码 2），不会被静默忽略。

## 工具与 trace 事件

工具 API 的动作名与 trace 里的 `tool` 一一对应，trace 名也可直接调用：

| 工具 API 动作 | trace `tool` | 输入 | 输出 |
|---|---|---|---|
| `list_chart` | `chart_read` | `{}` | 当前病历（快照同构，含 `remainingSeconds`、`timeBudgetExhausted`） |
| `ask_patient` | `question_asked` | `{question}` | `{reply, topic}`；没有脚本命中时用 `fallbackReply`、`topic: null` |
| `search_catalog` | `catalog_search` | `{kind, query}` | `{kind, query, items}`；按名称与同义词不分大小写子串匹配 |
| `order_test` | `tests_ordered` | `{names}` | `{accepted: [{index, name}], rejected: [{index, reason}]}` |
| `read_results` | `results_read` | `{}` | `{status: ready\|pending, results: [{name, result}], pending: [names]}` |
| `save_diagnosis` | `diagnosis_saved` | `{items: [{name, certainty}]}` | `{diagnosis}`；整体替换，非法则整个调用失败 |
| `prescribe` | `prescriptions_issued` | `{rows: [{medication, dose, days, frequency?, route?}]}` | `{accepted: [{index, row}], rejected: [{index, reason}]}` |
| `treat` | `treatments_issued` | `{items: [{name, frequency, total}]}` | `{accepted: [{index, row}], rejected: [{index, reason}]}` |
| `save_instructions` | `instructions_saved` | `{instructions}` | `{instructions}`；整体替换 |
| `submit` | `case_submitted` | `{}` | `{timeBudgetExhausted, remainingSeconds}` |

规则：

- 追加工具（`order_test`、`prescribe`、`treat`）逐行收下合法行、拒绝非法行：全收下 `success`，部分收下 `partial`，全拒绝 `failed` + `errorCode: ALL_REJECTED`。
- 诊所推导的处方字段：`doseUnit`、`quantityUnit` 取自 `catalog.medications`；`quantity = ceil(dose × 每日次数 × days × unitsPerDose / packSize)`（`每日N次` 从 `frequency` 读，读不出按 1 次；至少 1）。
- 检查下单后要等 `results.delayMs` 毫秒才能从 `read_results` 拿到结果；没到时间仍是 `pending`。
- 提交时服务端依次写入 `chart_snapshot` → `case_submitted` → `run_completed`（运行级，`caseId: null`）。快照是唯一提交证据。
- 提交之后的任何病例调用不再改病历：记录一条 `error` 事件（`errorCode: CASE_SUBMITTED`）并返回失败。未知动作不出现在 trace 里，返回 `UNKNOWN_TOOL`。
- 时间预算按会话时钟计算：耗尽时 `remainingSeconds` 为 0，`timeBudgetExhausted` 为真，快照与提交事件一致。
- 每次调用的事件都带 `actionId`（`a-0001` 递增）、`ts`（RFC 3339，按会话时钟，保证单调不减）、`durationMs`（≥0）。

## HTTP 接口

```bash
uv run python -m clinic_eval serve --case cases/case-demo/case.json --trace runs/demo/trace.jsonl
```

启动后打印一行 JSON：`{"url": "http://127.0.0.1:<port>/", "trace": "...", "caseId": "..."}`，随后阻塞服务，Ctrl-C 退出。`--trace` 指向的文件已存在时拒绝启动（不覆盖已有记录）；`--run-id`、`--budget-seconds`、`--host`、`--port` 可调。

| 路由 | 说明 |
|---|---|
| `GET /` | 单页 HTML 诊所界面（内联脚本，无外部资源），只调用 `/web/<action>` |
| `GET /api/health` | `{"ok": true, "caseId": "...", "submitted": bool}` |
| `POST /api/<action>` | 工具 API：JSON 对象请求体，按上表动作执行 |
| `POST /web/<action>` | 网页用的同一动作集，与工具 API 共用一个会话引擎 |

响应统一是 `{"status", "errorCode", "output"}`；坏 JSON 返回 400，未知路由/动作返回 404，请求体超过 1 MiB 返回 413。除 `/api/health` 与 `/` 外没有 GET 动作。响应不带 CORS 头，页面只同源可用。

## Adapter 契约

`clinic_eval/adapter.py` 提供参考客户端 `HttpAdapter(base_url, mode="tools" | "web")`：

- 方法：`read_chart()`、`ask_patient(question)`、`search_catalog(kind, query)`、`order_tests(names)`、`read_results()`、`save_diagnosis(items)`、`prescribe(rows)`、`treat(items)`、`save_instructions(instructions)`、`submit()`。
- 每个方法发一次 HTTP 调用并返回解码后的响应；传输失败抛 `AdapterError`，诊所业务上拒绝的调用（`status: failed`）是普通响应。
- `run_steps(adapter, steps)` 按 `(方法名, 关键字参数)` 顺序执行，作为参考脚本 agent，让同一串步骤可复现地跑在不同接口上。
- adapter 不经过环境代理（本地回环直连）。

## 两种接口等价

工具 API 与网页走同一个 `Session`，只是 HTTP 路径前缀不同（`/api/` 与 `/web/`）。验收测试用同一串步骤分别经两种接口各跑一个新会话，比较：

- 两边 trace 的 `tool`、`input`、`output`、`status`、`errorCode`、`caseId`、`runId` 逐事件一致；
- 两边 `chart_snapshot` 的 `output` 完全相等；
- 两条 trace 都通过 `validate`。

## 与 trace schema 的关系

Mock clinic 写出的 trace 就是 schema v1 的合法 trace：`validate` 报错为空，`analyze` / `report` 可直接消费。`chart_snapshot` 只能由服务端在提交时写入，agent 不能调用；`chart_snapshot` 之后不再有病例事件（除 `error` / `handoff`）。
