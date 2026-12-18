# Trace Schema v1

一条 trace 是一个 JSONL 文件，每行一个事件。事件有两个来源：诊所服务端写下的**权威记录**（谁在什么时候调用了什么、系统实际归档了什么），以及 agent 一侧的补充记录。

评分只信前者。agent 说自己开了什么药不算数，病历里归档了什么才算数。事件可以用可选的 `source` 字段标来源：缺席或 `"server"` 是权威记录，`"agent"` 是 agent 补充记录；评分只采用权威事件，`"agent"` 或其它值的事件不参与评分。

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
| `ts` | RFC 3339 时间戳，如 `2026-01-01T00:00:00.123Z` 或带 `+08:00` 偏移；必须带时区；小数最多 6 位（微秒）；同一文件内单调不减 |
| `runId` | `null` 或非空字符串；一个文件里出现的非空 `runId` 只能有一个（`null` 不参与比较） |
| `caseId` | 病例标识，非空字符串；运行级事件为 `null` |
| `actionId` | 非空字符串，全文件唯一 |
| `tool` | 工具名，非空字符串，同时就是事件类型 |
| `input` / `output` | JSON 对象，不放大段页面文本 |
| `durationMs` | 非负数 |
| `status` | `success` / `failed` / `partial` / `skipped` |
| `errorCode` | 失败时的机器可读错误码；为 `null` 或非空字符串 |
| `failureId`（可选） | harness 给事件显式贴的工程失效码，如 `"E02"`；为 `null` 或非空字符串；优先级最高，见[失效分类](failure-taxonomy.md) |
| `type`（可选） | 显式事件类型，非空字符串或 `null`；不写或 `null` 时以 `tool` 为准 |
| `source`（可选） | 事件来源：`"server"` 或 `"agent"`（非空字符串）；缺席视为服务端权威记录。其它值校验时给警告，评分时忽略 |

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

- **追加**：每次调用往病历里加行。输出里的 `accepted` 列出被诊所收下的行，每项是 `{index: 整数}`，`index` 指向输入里的行，不能越界也不能重复（`validate` 会检查）；`rejected` 列出被拒的行。被拒的行没有进病历。
- **整体替换**：每次调用覆盖整个字段，以最后一次成功的写入为准；写空值也是一次写入（它清空了这个字段）。失败或被跳过（`status` 不是 `success`）的写入不算。

`analyze` 的 E13 审计按这两种语义把 agent 的计划和快照逐字段比对，见[失效分类](failure-taxonomy.md)。

## 病历快照

`chart_snapshot` 是一个病例的权威终态。只有 `status` 为 `success`、`output` 是非空对象的事件，才算写下了快照。字段固定：

| 字段 | 类型 | 说明 |
|---|---|---|
| `chiefComplaint`、`history`、`pastHistory`、`familyHistory`、`allergy`、`physicalExam`、`instructions` | 字符串 | 文本字段，可为空 |
| `tests` | 列表 | 每项 `{name, status, result}`；`name` 字符串，`status` 只能是 `resulted` 或 `pending`，`result` 为字符串或 `null` |
| `diagnosis` | 列表 | 每项 `{name, certainty}`；`name` 字符串，`certainty` 只能是 `confirmed` 或 `possible` |
| `prescriptions` | 列表 | 每项 `{medication, route, dose, doseUnit, frequency, days, quantity, quantityUnit}`；`dose` 是数字或十进制数字字符串（≤40 字符），`days` 是整数，`quantity` 是非负数字，其余为字符串 |
| `treatments` | 列表 | 每项 `{name, frequency, total}`；`name`、`frequency` 为字符串，`total` 是非负数字 |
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
- `chart_snapshot` 之后、提交之前不能再出现别的病例事件（`error`、`handoff` 除外）：快照就是终态，之后病历不能再改；
- 提交之后不能再出现该病例的事件（`error`、`handoff` 除外），词表外的自定义工具也不行。

只有 `status` 为 `success` 的 `case_submitted` 才是一次提交。失败的是一次被拒的尝试，病例可以之后再提交。

没有快照就被提交的病例，真实状态事后无法还原，所以校验直接判错，分析时记 E09。快照写在提交之后的不算数：它不能补救这次提交缺失的证据。

## 读取与校验

读文件：UTF-8（允许开头的 BOM），一行一个 JSON 对象，空白行忽略。坏掉的行、`NaN` / `Infinity`、溢出成无穷的数值（如 `1e999`）、不能按双精度精确往返的浮点字面量（如 `9007199254740993.0`、`1e-999`）、同一个对象里重复的键、嵌套超过 64 层，都报错并给出行号，退出码是 2。读不了的输入不会被当成「没问题」。

浮点字面量要求精确往返，是为了让原地脱敏、摘要和报告写出去的值和读进来的一致：读成 `float` 再写回会悄悄改掉的数，不如一开始就拒收。

`validate` 对每个事件检查：

- 信封字段齐全、形态正确：`tool`、`actionId`、`runId`、`caseId`、`failureId`、`status`、`type`、`errorCode` 要么是正确的字符串，要么是该为 `null` 的位置上的 `null`；空串、数字、数组、对象都不行；`input` / `output` 必须是对象；
- `ts` 能按上面的格式解析，且不早于上一个事件；
- `actionId` 不重复，`runId` 只有一个；
- 运行级工具的 `caseId` 必须是 `null`，病例工具必须带 `caseId`；
- 隐私规则（见下）；
- 追加工具的 `output.accepted` 形态正确（见上）；
- `source` 若出现必须是非空字符串；
- 病例结构（见上），以及 `chart_snapshot` 的 `output` 是一份合法的病历（含列表项的字段类型）。

错误与警告文本里出现的值都先脱敏、再截到 60 字：把敏感内容当键名或 ID 写进 trace，不会经报错信息再泄露一遍。

警告不改变退出码：空 trace、失败事件没有 `errorCode`、词表外的工具名、映射表外的 `failureId`。前者留给自定义 harness，后者多半是拼错了。

## 摘要

`analyze` 把一条 trace 压成逐病例的摘要：

- 每个病例的事件数、起止与跨度、问诊列表（`questions[].question`）、`questionCount`（有效问诊数：成功且问题非空，与 E12 同一口径）与 `questionAttemptCount`（全部问诊尝试）、是否提交、预算是否耗尽、快照终态 `finalState`，以及从快照数出的检查、诊断、处方、治疗、嘱托；
- `remainingSecondsAtSubmit`：成功提交事件 `output.remainingSeconds` 的值；未提交为 `null`；
- `gapsGe60s`：相邻事件间隔不少于 60 秒的记录，只按能解析的 `ts` 计算；
- `failures`：工程轴失效。`source` 标明依据是 `tagged`（显式标签）、`error_code`（错误码）、`content`（错误文本里的关键词）还是 `audit`（病例级审计）；
- `planStateMismatches`：计划与快照不一致的逐条清单；
- `runFailures`（顶层）：不属于任何病例的运行级事件上的失效，格式同 `failures`；它们也计入 `failureCounts`。

`--metadata` 把一份运行配置（如 agent 名称、交互模式）绑进摘要的 `metadata`，报告的概览表会显示。

摘要里的文本字段（问诊问题、失效理由、不一致的期望与实际值等）截到 200 字：摘要要能一眼读完，原文留在 trace 里。`finalState` 是例外：它保留快照原文。

## 隐私规则

规则只在一处定义（`clinic_eval/privacy.py`），`validate` 和 `redact` 共用：`validate` 判错的每一类，`redact` 都能清掉。检查的是解码后的每个字符串，对象的键也算，报错时给出所在位置。

| 内容 | `validate` | `redact` |
|---|---|---|
| 邮箱、手机号（手机号写成 JSON 数值也算） | 判错 | 替换为 `[EMAIL]`、`[PHONE]` |
| 令牌、Cookie、私钥块 | 判错 | 替换为 `[TOKEN]`（私钥整块替换，不只换头部；结构化 Cookie 对象的每个值、嵌套数组与 header 键值对逐项清理） |
| 机器相关的绝对路径：盘符路径、UNC 路径（`\\server\share`）、`/Users`、`/home`、`/root`、`/tmp`、`/var`、`/etc`、`/private` 等目录下、`file://` 形式；用户名或目录名带空格的也覆盖 | 判错 | 替换为 `[PATH]` |
| 身份字段：`demographic`、`patientName`、`realName`、`accountId` | 出现即判错，值为空也一样 | 删除 |
| 任意深度的 `text` 键 | 判错 | 删除 |
| 不成对的代理字符 | 判错 | 替换为 U+FFFD |
| HTML 页面标记 | 判错 | **不处理** |

令牌规则认的是形态：`sk-` 开头的长串（可含 `-` 与 `_`）、`Bearer` 后面的凭据（左边界按 ASCII 标识符字符判断，中文、全角标点或换行紧邻 `Bearer` 也能识别）、写成 `name=value` 的 Cookie 头。句子里出现 cookie 一词不算。字段名是 `Cookie` / `Set-Cookie`（大小写不敏感）时，值可以是字符串、对象、嵌套数组，或出现在 `headers` 之类的数组里作为 `[name, value]` 键值对 / `{name, value}` / `{key, value}` 对象（包括当前节点本身就是这类键值对，不要求再包一层数组）：每个字符串叶子在结构化字段里按独立凭据值处理，只有空串或完整占位符（`[TOKEN]`、`[TOKEN]_2` 等）才豁免，不会把带 `=` 填充的值误当作已脱敏的 `name=value`；布尔值和数字也算凭据内容。`redact` 会递归清理（对象键同样脱敏，身份键与 `text` 键删除），清理后再 `validate` 通过。

多条规则命中同一段文字时按最长的那条打码：一段 `Bearer` 凭据里夹着手机号，或 Cookie 头后紧接私钥块，整段都换成占位符，不会只遮住其中一部分。`redact` 给同一类里的不同值编号：`[EMAIL]`、`[EMAIL]_2`……同一个值（哪怕跨事件出现）用同一个占位符，不同病例不会因为脱敏被并成一个。

`redact` 不会悄悄改变快照数字字段的类型：仅对 `chart_snapshot` 事件的快照输出启用保护——`remainingSeconds`、处方行的 `dose`/`days`/`quantity` 与治疗行的 `total` 里如果出现命中敏感规则的数值或数字字符串（例如手机号形态的 `total`），无法在不破坏字段类型与语义的前提下脱敏，`redact` 直接报错退出（退出码 2），不会写入一个重新 `validate` 会变成 `invalid_snapshot` 的假快照；其它事件或其它路径下同名键（如 `chart_read` 输出里的 `total`）仍按普通字段脱敏，不触发拒绝。

`text` 这个键名保留给页面转储，结构化文本各用自己的键名（`question`、`reply`、`instructions`、`error`）。

HTML 页面内容 `redact` 清不掉：这类问题要在采集端改成结构化字段，脱敏解决不了。

## 写出文件

`analyze`、`report`、`redact` 都是先写完临时文件再替换目标，写一半失败不会留下被截断的输出。新文件的权限按进程 umask 来，已有文件保留原权限。`--output` 指向任何一个输入文件（主输入、`--metadata`、`--baseline`，按文件身份比较，符号链接也算）都会被拒绝；`redact` 除外，它允许原地脱敏。

`report` 在渲染前检查摘要的形态：不是 `analyze` 写出的结构（空对象、缺字段、字段类型不对）就报错退出（退出码 2），不会把一份配置误当成一次「零事件」的运行。
