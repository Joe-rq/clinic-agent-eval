# Mock Clinic（合成病例会话引擎）

Mock clinic 用一份合成的 CaseSpec 起一个本地会话：一个 agent 通过工具 API 或简易网页向诊所提问、开检查、读结果、写病历、提交；诊所把每一次调用写进**服务端权威 trace**，并在提交时由服务端写入 `chart_snapshot`。评分只读这份 trace 与快照，不信 agent 自述。

纯标准库，默认只绑定 `127.0.0.1`，不联网。

## CaseSpec

一份 JSON 文档（`cases/<caseId>/case.json`，见 `clinic_eval/casefile.py`）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `caseId` | 是 | 非空字符串，写进每个病例事件；运行级事件（`run_started` / `run_completed`）的顶层 `caseId` 为 `null` |
| `title` | 否 | 页面标题 |
| `presentation` | 否 | 主诉文本 |
| `initialChart` | 否 | 起始病历文本字段：`chiefComplaint`、`history`、`pastHistory`、`familyHistory`、`allergy`、`physicalExam`，值均为字符串。未给 `chiefComplaint` 而 `presentation` 非空时，用 `presentation` 补上 |
| `catalog` | 否 | 四个列表：`tests`、`diagnoses`、`medications`、`treatments`。每项 `{name, synonyms?, category?}`，同类内 `name` 唯一；`medications` 另有 `doseUnit`、`quantityUnit`、`packSize`（默认 1）、`unitsPerDose`（默认 1） |
| `patientScript` | 否 | 脚本化患者：`{match: 正则, reply: 必填字符串, topic?: 字符串或 null}`，按顺序取第一条 `match` 命中问题的 |
| `results` | 否 | `{testName: {text: 必填字符串, delayMs?: 非负数}}`，必须恰好覆盖 `catalog.tests` 的每项 |
| `fallbackReply` | 否 | 没有脚本命中时的回复，默认 `我不太清楚。` |
| `timeBudgetSeconds` | 否 | 时间预算，默认 600，正数且不超过 86400；`--budget-seconds` 可覆盖（同样受该上限约束） |
| `rubricRef`、`referenceRun` | 否 | 供后续 rubric / 参考 run 引用 |

各层只允许上表列出的字段（目录项、患者脚本行、结果对象也一样），拼错的字段（如 `packsize`、`delayMS`）会报错；缺失的必填字段（如 `reply`、`text`、某个 test 的 `results`）同样报错（退出码 2）。

CaseSpec 的字符串键与值，以及数值写成文本后的内容，都要通过内容规则检查（邮箱、手机号、令牌、个人路径、HTML 页面标记、孤代理字符，来自 `clinic_eval/privacy.py`）；合成病例里出现这些内容会被拒绝。`results.<test>.text` 等格式字段名不受 trace 的「`text` 键/身份键」规则约束——那些规则针对 trace 事件，CaseSpec 是它的上游输入。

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

- 追加工具（`order_test`、`prescribe`、`treat`）逐行收下合法行、拒绝非法行：全收下 `success`，部分收下 `partial`，全拒绝 `failed` + `errorCode: ALL_REJECTED`。每行的拒绝理由写在 `rejected[].reason`（`invalid name` / `already ordered` / `unknown test` / `unknown medication` / `invalid dose` / `invalid days` / `invalid frequency` / `invalid route` / `quantity too large` / `unknown treatment` / `invalid total` 等）；空字符串或非字符串的检查名只拒绝该行，不拖累同批其他行。
- 诊所推导的处方字段：`doseUnit`、`quantityUnit` 取自 `catalog.medications`；`quantity = ceil(dose × 每日次数 × days × unitsPerDose / packSize)`，用十进制精确计算并向上取整（`每日N次` 从 `frequency` 读，读不出按 1 次；`N` 必须在 1..48，`每日0次` 算非法频率；至少 1）。数值上限：`dose` ≤ 1,000,000，`days` 为 1..3650 的整数，推导出的 `quantity` ≤ 1,000,000。
- 检查下单后要等 `results.delayMs` 毫秒（按会话时钟精确到微秒）才能从 `read_results` 拿到结果；没到时间仍是 `pending`。
- 提交时服务端依次写入 `chart_snapshot` → `case_submitted` → `run_completed`（运行级，`caseId: null`）。快照是唯一提交证据。
- 提交之后的任何病例调用不再改病历：记录一条 `error` 事件（`errorCode: CASE_SUBMITTED`）并返回失败（无论 payload 是什么形态）。`CASE_SUBMITTED`、`INVALID_INPUT` 等诊所拒绝码不计入工程轴失效分类（不会误判成 E02）。
- 请求的键或值命中隐私规则（邮箱、手机号、令牌、路径、身份键、`text` 键、HTML 页面标记、孤代理字符）时，在任何状态变更之前拒绝：记录一条 `error` 事件（`errorCode: PRIVACY_REJECTED`），病历不动。
- trace 里只记契约字段：`question_asked` 记 `{question}`，`catalog_search` 记 `{kind, query}`，`tests_ordered` 记 `{names}`，`diagnosis_saved` 记规范化后的 `items`，`prescriptions_issued` 只记 `medication`/`route`/`dose`/`frequency`/`days`，`treatments_issued` 只记 `name`/`frequency`/`total`，`instructions_saved` 记 `{instructions}`，`chart_read`/`results_read` 的 `input` 为 `{}`。请求里多带的字段不会进入 trace。
- 上限：单个会话最多 2000 个事件（未提交时的提交调用预留 3 个位置，放不下返回 `SESSION_LIMIT` 且不记录；已提交后的拒绝各占 1 个），问诊文本最长 1000 字符且必须含可见字符（纯空白、零宽空格、BOM 不算），检索词 500 字符，嘱托 4000 字符，单次请求的 `names`/`rows`/`items` 最多 200 行，病历每个列表最多 1000 行（超出逐行拒绝 `chart full`），处方频率/途径与治疗频率 200 字符，剂量字面量最多 40 字符；校验不过的调用以 `INVALID_INPUT` / `INVALID_PAYLOAD` / `INVALID_DIAGNOSIS` 记录失败事件。
- 存储失败（磁盘满、trace 被换成符号链接/目录被换等）返回 `STORAGE_ERROR`，内存事件列表、病历与事件编号都不变。
- 时间预算按会话时钟（统一转成 UTC 的瞬时时间）计算：以微秒为单位向上取整，`remainingSeconds` 保留 6 位小数，只有当剩余微秒数 ≤ 0 时 `timeBudgetExhausted` 才为真；快照与提交事件一致。
- 每次调用的事件都带 `actionId`（`a-0001` 递增）、`ts`（RFC 3339，按会话时钟，保证单调不减）、`durationMs`（≥0）。

## HTTP 接口

```bash
uv run python -m clinic_eval serve --case case.json --trace trace.jsonl
```

启动后打印一行 JSON（立即 flush）：`{"url": "http://127.0.0.1:<port>/", "bind": "<host>:<port>", "trace": "...", "caseId": "..."}`；通配绑定（`0.0.0.0` / `::`）时 `url` 给本机可用的 `127.0.0.1`，`bind` 才是实际绑定地址。随后阻塞服务，Ctrl-C 退出。`--trace` 先归一化（`missing/../x` 与 `x` 视为同一路径），文件已存在时拒绝启动，并以排他创建（`O_CREAT|O_EXCL`）占位，两个进程不会同时写同一个 trace；端口绑定成功后才创建 trace 并写 `run_started`；`--trace` 与 `--case` 是同一个文件时拒绝。`--run-id`、`--budget-seconds`、`--host`、`--port` 可调。`--run-id`、`--budget-seconds` 或 CaseSpec 文本含隐私内容会被拒绝（退出码 2）。启动 JSON 里的 `trace` 是归一化后的实际路径；会话每次落盘前都核对 trace 仍是原目录下的普通文件（不是符号链接），路径被换掉就停止写入并返回 `STORAGE_ERROR`。

最小 CaseSpec 示例（保存为 `case.json` 即可按上面的命令启动）：

```json
{
  "caseId": "case-demo",
  "title": "合成病例：咳嗽",
  "presentation": "咳嗽两天",
  "initialChart": {"history": "两天前开始咳嗽", "allergy": "否认药物过敏史"},
  "catalog": {
    "tests": [{"name": "test-alpha", "synonyms": ["血常规"], "category": "lab"}],
    "diagnoses": [{"name": "dx-alpha", "synonyms": ["上呼吸道感染"], "category": "resp"}],
    "medications": [{"name": "med-alpha", "category": "drug", "doseUnit": "片", "quantityUnit": "盒", "packSize": 10}],
    "treatments": [{"name": "proc-alpha", "category": "care"}]
  },
  "patientScript": [{"match": "咳", "reply": "咳了两天。", "topic": "cough"}],
  "results": {"test-alpha": {"text": "未见异常", "delayMs": 2000}}
}
```

| 路由 | 说明 |
|---|---|
| `GET /` | 单页 HTML 诊所界面（内联脚本，无外部资源），只调用 `/web/<action>` |
| `GET /api/health` | `{"ok": true, "caseId": "...", "submitted": bool}` |
| `POST /api/<action>` | 工具 API：JSON 对象请求体，按上表动作执行 |
| `POST /web/<action>` | 网页用的同一动作集，与工具 API 共用一个会话引擎 |

请求约束（不满足时不执行工具调用）：

- 请求头带解析缺陷（非法头行等）直接 400，不进入路由与会话；
- `Host` 恰好一个，只允许字母数字、`.`、`-`、`:`、`[`、`]` 且必须是回环名字（绑定的地址、`localhost`、`127.0.0.1`、`::1`；通配绑定时也只接受回环名字），否则 403；`Origin` 至多一个，带了就必须是 `http://<Host>` 同源，否则 403；
- `Content-Type` 恰好一个且是 `application/json`（可带 `; charset=...`），否则 415；
- 请求目标只接受以 `/` 开头的 origin-form（绝对 URL 400）；`Content-Length` 恰好一个，只接受 ASCII 十进制数字（缺 411，重复或写法不对 400，先按十进制位数与 1 MiB 比较，超过 413）；只要出现 `Transfer-Encoding`（哪怕是空值）就 400；实际读到字节数不足 400；
- 请求目标或 Host 无法解析（如非法 IPv6）返回 400 / 403，不进入会话引擎；
- 请求体用与 trace 相同的严格 JSON 解析：重复键、`NaN`/`Infinity`、溢出或不能精确往返的浮点、嵌套超过 56 层返回 400；含不成对代理字符的请求在 HTTP 层返回 400 且不写 trace（直接调用 `Session.invoke` 时按隐私规则拒绝并记 `PRIVACY_REJECTED` 的 `error` 事件）；请求 `input` 里多带的字段不进入 trace；
- 网页的「调用」把文本框原文直接作为请求体发送（初始值就是 `{}`，不做前端预解析、不 trim、不补空值、不做 `JSON.stringify`），响应原样显示文本；清空输入框会得到与工具 API 相同的 400，大整数也不会在页面上被改精度。

工具调用成功受理后统一返回 HTTP 200 与 `{"status", "errorCode", "output"}`。协议层错误返回 `{"error": "..."}`：未知路由或动作 404、坏 JSON 400、跨源 403、`Content-Type` 不对 415、缺长度 411、过大 413。除 `/api/health`、`/`（以及别名 `/index.html`）外没有 GET 动作。响应不带 CORS 头。直接调用 `Session.invoke` 时未知动作返回 `{"status": "failed", "errorCode": "UNKNOWN_TOOL", "output": {}}`（不写 trace）。

## Adapter 契约

`clinic_eval/adapter.py` 提供参考客户端 `HttpAdapter(base_url, mode="tools" | "web")`：

- 方法：`read_chart()`、`ask_patient(question)`、`search_catalog(kind, query)`、`order_tests(names)`、`read_results()`、`save_diagnosis(items)`、`prescribe(rows)`、`treat(items)`、`save_instructions(instructions)`、`submit()`。
- 每个方法发一次 HTTP 调用并返回解码后的响应；传输失败抛 `AdapterError`，诊所业务上拒绝的调用（`status: failed`）是普通响应。
- `run_steps(adapter, steps)` 按 `(方法名, 关键字参数)` 顺序执行，作为参考脚本 agent，让同一串步骤可复现地跑在不同接口上。
- adapter 不经过环境代理（本地回环直连）；传输层异常（含 `http.client.HTTPException`）统一抛 `AdapterError`；响应必须是含 `status`（字符串）、`errorCode`（字符串或 null）、`output`（对象）的 JSON 对象，否则也抛 `AdapterError`。
- 网页把文本框里的原始 JSON 文本直接作为请求体发送（只先做 `JSON.parse` 语法检查，不重新序列化），因此与工具 API 对同一份请求体做同样的解析和校验。

## 两种接口等价

工具 API 与网页走同一个 `Session`，只是 HTTP 路径前缀不同（`/api/` 与 `/web/`）。验收测试用同一串步骤分别经两种接口各跑一个新会话，比较：

- 两边 trace 的 `tool`、`input`、`output`、`status`、`errorCode`、`caseId`、`runId` 逐事件一致；
- 两边 `chart_snapshot` 的 `output` 完全相等；
- 两条 trace 都通过 `validate`。

## 已知限制

- 服务面向本机：没有鉴权，默认只绑定 127.0.0.1；HTTP 读取没有超时，慢连接会占用一个处理线程。
- 每次事件都会原子重写整份 trace 文件（会话上限 2000 个事件、请求体 ≤ 1 MiB、单批 200 行）；它是单会话的演示工具，不是高吞吐服务。
- trace 落盘使用同目录临时文件 + `os.replace`，不跟随符号链接，并核对目录与文件身份（被换文件后拒绝再写）；检查与替换之间仍存在本机其他进程可插手的窗口，服务假定运行在本机信任边界内。
- `patientScript` 的正则由病例作者提供，应避免嵌套量词等回溯型表达式；单次问诊文本上限 1000 字符。

## 与 trace schema 的关系

Mock clinic 写出的 trace 就是 schema v1 的合法 trace：`validate` 报错为空，`analyze` / `report` 可直接消费。`chart_snapshot` 只能由服务端在提交时写入，agent 不能调用；`chart_snapshot` 之后不再有病例事件（除 `error` / `handoff`）。
