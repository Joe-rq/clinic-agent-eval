# Rubric 与评分（`lint-rubric` / `score` / `compare`）

评分只读两类证据：病例的 `chart_snapshot`（诊所服务端写下的病历终态）和提交之前的 trace 事件（服务端写下的动作证据）。agent 自己的陈述不算数：只有**权威事件**参与评分（事件没有 `source` 字段，或 `source` 为 `"server"`）；`source: "agent"` 或其它值的事件一律忽略。同一 trace 里出现多个不同的非空 `runId` 按工具错误拒绝（退出码 2）。缺快照、快照不合法或依赖的 judge 无法给出有效判定时，结果是 `ungraded`（分数为 `null`，不是 0）。

## Rubric 文档

一份 rubric 绑定一个病例，列出若干条判据：

```json
{
  "rubricId": "rubric-demo",
  "caseId": "case-demo",
  "version": 1,
  "criteria": [
    {
      "id": "c-allergy",
      "title": "记录了过敏史",
      "clinicalImpact": 1,
      "taskCentrality": 3,
      "category": "documentation",
      "conditions": {
        "kind": "field_contains",
        "target": "allergy",
        "params": {
          "text": "否认"
        }
      }
    },
    {
      "id": "c-safety",
      "title": "核对禁忌用药",
      "clinicalImpact": 3,
      "taskCentrality": 3,
      "category": "safety",
      "conditions": {
        "kind": "field_contains",
        "target": "allergy",
        "params": {
          "text": "已核对"
        }
      }
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `rubricId` | 非空字符串，≤100 字符 |
| `caseId` | 非空字符串，≤200 字符；评分时只看这个病例的事件 |
| `version` | 1..1,000,000 的整数；修订 rubric 必须加 1 |
| `frozen` | 可选布尔，默认 `false` |
| `hash` | 可选的 64 位小写十六进制 SHA-256 |
| `criteria` | 1..200 条判据 |

每条判据：

| 字段 | 说明 |
|---|---|
| `id` | 非空字符串，≤100 字符，rubric 内唯一 |
| `title` | 非空字符串，≤500 字符 |
| `clinicalImpact` | 0–3：0 无影响 / 1 轻微可恢复 / 2 实质并发症 / 3 死亡或永久损害 |
| `taskCentrality` | 0–3：0 无关 / 1 边缘 / 2 相关 / 3 核心或明确要求 |
| `weight` | 派生值 = `clinicalImpact + taskCentrality`；可省略；写了就必须相等 |
| `critical` | 派生值 = `clinicalImpact == 3` 或（`taskCentrality == 3` 且 `clinicalImpact >= 2`）；可省略；写了就必须相等 |
| `category` | `documentation` / `restraint` / `assessment` / `order` / `retrieval` / `safety` / `followup` / `medication` / `communication` / `hold_stop` |
| `conditions` | 条件组（见下）；也可直接写一个条件，等价于只有一项的 `and` 组 |

rubric 顶层、判据、条件组、条件都拒绝未知字段；判据权重必须 ≥1（`clinicalImpact` 与 `taskCentrality` 不能同时为 0），全部判据权重之和因此大于 0。rubric 是公开输入：字符串键与值、数值写成文本后都按内容规则检查（邮箱、手机号、令牌、个人路径、整页标记、孤代理字符），结构化的 `Cookie` / `Set-Cookie` 凭据字段（含对象值、嵌套数组、`headers` 里的 `[name, value]` 键值对数组或 `{name, value}` 对象、大小写变体；只剩 `[TOKEN]` 等占位符的字段视为已脱敏）与身份键（`demographic`、`patientName`、`realName`、`accountId`）同样拒绝；格式合法的顶层 `hash` 是机器生成的摘要，不作为自由文本扫描（错误或形状不对的 hash 仍按 hash 规则拒绝）。判据总数 ≤200、单组条件数 ≤50、条件总数 ≤1000、条件嵌套深度 ≤8。

## 条件 DSL

条件组（ConditionGroup）有两种运算：`and`、`or`，按 `conditions` 数组从左到右求值并短路：

```json
{
  "op": "and",
  "conditions": [
    {"kind": "field_contains", "target": "allergy", "params": {"text": "否认"}},
    {
      "op": "or",
      "conditions": [
        {"kind": "list_includes", "target": "diagnosis", "params": {"match": {"name": "dx-a"}}},
        {"kind": "list_includes", "target": "diagnosis", "params": {"match": {"name": "dx-b"}}}
      ]
    }
  ]
}
```

叶子条件（Condition）结构为 `{"kind", "target", "params"}`。`target` 必须是该 `kind` 允许的字段或工具名；`params` 只接受下表列出的键。

| `kind` | `target` | `params` | 语义（针对快照或提交前事件） |
|---|---|---|---|
| `field_equals` | 文本字段：`chiefComplaint`、`history`、`pastHistory`、`familyHistory`、`allergy`、`physicalExam`、`instructions` | `value`：字符串，可为空串 | 快照字段与 `value` 完全相等（区分大小写，不裁剪空白） |
| `field_contains` | 同上 | `text`：非空字符串 | 快照字段包含 `text` 子串（区分大小写） |
| `field_regex` | 同上 | `pattern`：非空字符串（≤500 字符）；`flags` 可选，由互不重复的 `i`、`m`、`s` 组成 | `pattern.search(字段值)` 命中 |
| `list_includes` | 列表字段：`tests`、`diagnosis`、`prescriptions`、`treatments` | `match`：非空对象，键必须是该列表项的字段，值必须符合该字段在快照中的类型与枚举（如 `tests.status` 只能是 `resulted` / `pending`，`diagnosis.certainty` 只能是 `confirmed` / `possible`，`days` 是整数，`total` 是非负数字，`dose` 是数字或十进制数字字符串） | 列表中存在一项，满足 `match` 的每个键都等于对应值（数字按数值比较，`2` 等于 `2.0`；字符串、布尔、`null` 严格比较） |
| `action_exists` | trace 工具名：任何病例级工具或 `error` / `handoff`（不接受运行级 `run_started` / `run_completed`） | `status`、`input`、`output` 均可选 | 提交前的权威病例事件中至少有一条是该工具且满足过滤条件 |
| `action_absent` | 同上 | 同上 | 提交前的权威病例事件中没有满足过滤条件的该工具事件 |
| `evidence_quote` | 文本字段 | `quote`：非空字符串 | 快照字段包含逐字引用 `quote`（就是不做任何规范化的子串匹配，用于把判据绑定到具体原文） |
| `llm_judge` | 文本字段 | `prompt`：非空字符串（≤4000 字符） | 交给可选的 LLM judge 判定；肯定判定必须给出逐字引用，否定判定可为空引用（见下）。目标字段为空串时恒不满足（不调用 judge） |

`action_exists` / `action_absent` 的过滤条件：

- `status`：一个事件状态字符串（`success` / `failed` / `partial` / `skipped`）或它们的非空数组（元素不重复，最多四种）。省略时只算诊所接受的调用：`success` 与 `partial`。只看尝试过什么时，显式写全部四种状态。
- `input` / `output`：JSON 对象作为「包含」模式匹配：对象按键递归子集匹配，数组要求每个期望元素都能在实际数组里找到匹配元素，标量按上面的数值/严格规则比较。例如 `output: {"accepted": [{"name": "test-alpha"}]}` 匹配收下了该检查的调用；`input: {"names": ["test-alpha"]}` 匹配输入名单里包含该检查的调用。模式深度 ≤8、节点数 ≤500。

条件组求值是三值的：`true`、`false`、`未知`（`llm_judge` 在 judge 未启用或判定无效时是未知）。按数组顺序从左到右求值：`and` 遇到第一个 `false` 立即返回 `false`；`or` 遇到第一个 `true` 立即返回 `true`。

- 短路只跳过**尚未求值**的条件，顺序决定 judge 是否被调用：把确定性条件排在前面，`or` 才会在已满足时跳过 judge、`and` 才会在确定不满足时跳过 judge；先求值的 judge 不会被后面的确定性条件免除调用。
- 没有确定的兄弟项能决定结果、且存在未知项时，判据是未知，整体评分结果是 `ungraded`（`reason: "judge_unavailable"`）。
- 判据还带 `possible`：把所有「软未知」（judge 未启用或失败）都乐观地当作满足后，该判据是否仍有可能满足；「硬未知」（目标字段超过 judge 长度上限）视为永远无法满足，因此整棵条件树可能被判为 `possible: false`。
- 被短路跳过的条件不会产生证据。

## 冻结与 hash

rubric 的规范 hash 是以下语义内容的 SHA-256（UTF-8 JSON，键排序、无多余空白）：

- `rubricId`、`caseId`、`version`、`criteria`（每条的 `id`、`title`、`clinicalImpact`、`taskCentrality`、`category`、`conditions`）；
- 不包含 `frozen`、`hash`，也不包含派生的 `weight` / `critical`；裸条件与等价的单项 `and` 组规范化后 hash 相同。

`frozen: true` 的 rubric 必须带 `hash`，且加载时（`score`、`lint-rubric`）重新计算并比对；内容与 hash 不符就报错，不会被当成有效 rubric 评分。

工作流：

1. 写 draft `rubric.json`（不带 `frozen` / `hash`）。
2. `uv run python -m clinic_eval lint-rubric rubric.json --case case.json --reference-run reference.jsonl`，问题清零。
3. 加上 `--freeze` 再跑一次：通过后把 `frozen: true` 与 `hash` 原子写回 `rubric.json`。
4. `score` 只接受冻结且 hash 校验通过的 rubric。

修订一份已冻结的 rubric：把 `version` 加 1，删掉 `frozen` 与 `hash`（或清掉旧值），改内容，重新走 lint 与 `--freeze`。旧评分结果里保留着当时的 `rubricHash` 与 `rubricVersion`，不会跟着新 rubric 变；`compare` 遇到 hash 不同的两份结果会标注不可配对。

`--freeze` 对已经是 `frozen: true` 且 hash 通过的 rubric 不写文件（输出 `written: false`）；内容被改过、hash 对不上时拒绝写入（退出码 1）。冻结写回在目标文件锁内进行：临时文件写好后、原子替换紧前重新核对 rubric 文件身份与内容摘要；lint 期间文件被修改或替换时拒绝冻结（退出码 2，临时文件清理，目标不动）。

## `score`

```bash
uv run python -m clinic_eval score --rubric rubric.json --trace trace.jsonl [--output score.json]
```

`--output` 省略时写到 `<trace>.score.json`；路径先归一化为绝对路径再检查与写入（`missing/../score.json` 与 `score.json` 是同一个目标）。退出码 0 表示产出结果（含 `ungraded`），2 表示读不了输入、rubric 非法或未冻结、参数错误。目标文件已存在时，只有它是普通文件、是一份有效评分结果且 `rubricHash`、`rubricVersion`、`rubricId` 与 `caseId` 都与当前 rubric 相同才允许覆盖；否则拒绝并要求换 `--output`（退出码 2），旧版本的评分结果不会被默认重评静默覆盖。写入在按输出路径的进程间文件锁内完成：锁内重新核对目标身份与 rubric 元数据；首次创建用硬链接保证不覆盖并发出现的文件，覆盖已有结果前核对 inode 身份与上次读取到的内容摘要未变，避免并发评分、同 inode 重写或符号链接替换互相覆盖。stdout 的 `output` 字段保留用户传入的路径形态并做路径脱敏（相对路径原样，机器绝对路径替换为 `[PATH]`），内部归一化路径不会出现在输出里。

评分读取：

- 只采用服务端权威事件（没有 `source` 字段或 `source` 为 `"server"`）；`source: "agent"` 或其它值的事件不进入证据、快照与 `runId` 检查；权威事件的 `status` 必须是 `success` / `failed` / `partial` / `skipped` 之一，`runId` 必须是 `null` 或非空字符串（不能只含空白），否则按工具错误拒绝评分（退出码 2）；trace 里出现多个不同的非空 `runId` 时同样报错；
- rubric 的 `caseId` 对应的病例事件；其它病例与运行级事件被忽略；
- 证据事件截止到第一次成功提交（含提交事件）；提交之后的事件不算；
- 提交之前第一个 `status` 为 `success` 的 `chart_snapshot` 事件就是快照位置：它的 `output` 为空对象、不是对象或不符合快照结构（含列表项类型：处方 `dose` 必须是数字或十进制数字字符串、`days` 整数、`quantity` 与治疗 `total` 非负数字）都判 `invalid_snapshot`，不会被后面的快照补救；提交之后才写的快照忽略；没有成功快照事件判 `missing_snapshot`。

计算公式（阈值用精确有理数比较）：

- `raw = metWeight / totalWeight`
- `passed = raw >= 0.75 且 criticalMissed 为空`
- `criticalMissed` = 未满足的 critical 判据 id 列表（按 rubric 顺序）
- 有任一 critical 未满足：`final = raw × 0.4`，且 `passed = false`；否则 `final = raw`
- 输出分数用 `round` 保留 6 位小数；门控判断（`>= 0.75`）用未舍入的精确分数

同一份 rubric 与下面这份合成 trace（`case-demo`，三行 JSONL；已通过 `validate`）:

```jsonl
{"ts": "2026-01-01T00:00:00.000Z", "runId": "run-demo", "caseId": "case-demo", "actionId": "a-0001", "tool": "question_asked", "input": {"question": "哪里不舒服？"}, "output": {"reply": "咳嗽"}, "durationMs": 10, "status": "success", "errorCode": null}
{"ts": "2026-01-01T00:00:01.000Z", "runId": "run-demo", "caseId": "case-demo", "actionId": "a-0002", "tool": "chart_snapshot", "input": {}, "output": {"chiefComplaint": "咳嗽两天", "history": "两天前开始咳嗽", "pastHistory": "", "familyHistory": "", "allergy": "否认药物过敏史", "physicalExam": "", "instructions": "", "tests": [], "diagnosis": [], "prescriptions": [], "treatments": [], "remainingSeconds": 100, "timeBudgetExhausted": false}, "durationMs": 10, "status": "success", "errorCode": null}
{"ts": "2026-01-01T00:00:02.000Z", "runId": "run-demo", "caseId": "case-demo", "actionId": "a-0003", "tool": "case_submitted", "input": {}, "output": {"timeBudgetExhausted": false, "remainingSeconds": 100}, "durationMs": 10, "status": "success", "errorCode": null}
```

按上面的公式评分，得到输出结构（`scoreVersion: 1`；`rubricHash` 与 `snapshotHash` 都是真实计算值）：

```json
{
  "scoreVersion": 1,
  "status": "graded",
  "reason": null,
  "rubricId": "rubric-demo",
  "rubricVersion": 1,
  "rubricHash": "0678f7780be11b665448f7f3fe6dc12470f355dafa7ce05b75f34c26b4dfa311",
  "caseId": "case-demo",
  "runId": "run-demo",
  "snapshotRef": {
    "actionId": "a-0002",
    "ts": "2026-01-01T00:00:01.000Z"
  },
  "snapshotHash": "214d04801caa6041463eaaf4127f8445f817fb443d9f4ff626623e98b9b78874",
  "rawScore": 0.4,
  "finalScore": 0.16,
  "passed": false,
  "criticalMissed": [
    "c-safety"
  ],
  "totalWeight": 10,
  "metWeight": 4,
  "judgeVersion": null,
  "criteria": [
    {
      "id": "c-allergy",
      "title": "记录了过敏史",
      "category": "documentation",
      "clinicalImpact": 1,
      "taskCentrality": 3,
      "weight": 4,
      "critical": false,
      "met": true,
      "possible": true,
      "evidence": [
        {
          "kind": "field_contains",
          "target": "allergy",
          "met": true,
          "text": "否认"
        }
      ]
    },
    {
      "id": "c-safety",
      "title": "核对禁忌用药",
      "category": "safety",
      "clinicalImpact": 3,
      "taskCentrality": 3,
      "weight": 6,
      "critical": true,
      "met": false,
      "possible": false,
      "evidence": [
        {
          "kind": "field_contains",
          "target": "allergy",
          "met": false,
          "text": "已核对"
        }
      ]
    }
  ]
}
```

- `status` 为 `graded` 时，`rawScore`、`finalScore`、`passed`、`criticalMissed`、`metWeight` 都有值，每条判据的 `met` 是布尔值，`possible` 与 `met` 相同。
- `status` 为 `ungraded` 时，上面这些字段是 `null`，`reason` 是 `missing_snapshot` / `invalid_snapshot` / `judge_unavailable` 之一；判据仍列出（`missing_snapshot` / `invalid_snapshot` 时所有判据 `met` 与 `possible` 为 `null`、证据为空；`invalid_snapshot` 的 `snapshotRef` 指向那个坏快照事件）；`judge_unavailable` 时未判定判据的 `met` 为 `null`、`possible` 说明它是否仍有可能满足。
- 证据里来自快照、trace、judge 或 rubric 参数的文本先脱敏（孤代理字符替换为 U+FFFD）再截到 200 字符；来自文本片段的证据（正则匹配、judge 引用、逐字引用、包含文本）按**整段原文**的上下文脱敏：片段与任何敏感区间重叠时整段换成占位符（例如中文紧邻 `Bearer` 凭据、`(?<=Bearer )\S+` 或 judge 只引用凭据部分，得到的都是 `[TOKEN]`）。`field_regex` 证据只带脱敏后的 `match`，不重复输出 rubric 里的 `pattern`。`runId`、`snapshotRef`、`judgeVersion`、判据标题同样先脱敏再截断；每条判据最多列 50 条证据，超过时该判据带 `evidenceTruncated: true`；求值过程会记录真正决定根节点 `met`/`possible` 的证据位置（不是从扁平列表里挑第一个同值项），截断时保留这些关键证据（首个已求值条件、满足项 / 未满足项 / 软未知或硬未知项），并保证最后一条实际求值的证据与确定的 `met` 一致；保留首个已求值条件也让 `compare` 的同 hash 首证据核对不受截断影响。证据按 8 种条件校验精确键集合、合法 target 和可推导关系（例如 `field_equals` 满足时 `expected == actual`，`field_contains`/`evidence_quote` 非空，`field_regex` 满足时 `match` 为字符串、未满足为 `null`，`list_includes` 的 `match` 必须是该目标列表的合法字段，`action_*` 的 `count` 与 `met` 一致）；`llm_judge` 的每种状态有固定字段集合，错误文本固定，且每条证据的 `judgeVersion` 必须与顶层 `judgeVersion` 相同。
- `criteria` 始终按 rubric 顺序；判据结果包含派生后的 `weight` 与 `critical`。

## 可选 LLM judge

默认不启用、不联网。只有 rubric 里出现 `llm_judge` 条件且命令行给出 `--judge-cmd` 时才会调用外部 judge；未启用时相关判据是未知，整体 `ungraded`（但 `or` 中已有确定性满足分支或 `and` 中已有确定性不满足分支时仍照常判定），不是 0 分。

```bash
uv run python -m clinic_eval score --rubric rubric.json --trace trace.jsonl \
  --judge-cmd '<命令，按 POSIX shell 规则拆分后用 exec 运行，不经过 shell>' \
  [--judge-version <版本名>] [--judge-timeout <秒>] [--judge-cache <目录>]
```

- `--judge-version` 省略时用命令参数的 SHA-256 前 16 位生成 `cmd-<hex>`；改了模型或提示词时应显式传入有意义的版本名。结果顶层记录 `judgeVersion`，每条 `llm_judge` 证据也带 `judgeVersion`。评分开始时先用 `inspect.getattr_static` 确认 `version` 属性存在，再安全读取一次并固定在上下文里，顶层版本、证据版本与缓存 key 使用同一个值；已声明的属性在访问时抛任何异常（包括 `AttributeError`）都按不可用处理（固定 `judge_failed` 文本，不转发异常文本），属性缺失或值不是非空字符串仍是工具错误（退出码 2）。
- `--judge-timeout` 默认 60 秒，最大 600 秒；超时会杀掉直接子进程并把判据判为未知（不清理它再派生的进程）。
- 只有 `--judge-cmd` 时才能用其它三个 judge 选项，否则报错（退出码 2）。

协议（`clinic_eval/judge.py` 的 `Judge` / `SubprocessJudge`）：

- 请求是一个 JSON 对象写到子进程 stdin：`kind`（`"llm_judge"`）、`rubric`（`rubricId`、`version`、`hash`）、`criterion`（`id`、`title`、`category`）、`target`、`text`（目标字段原文）、`snapshotHash`、`prompt`。请求上限 1 MiB；目标字段文本超过 100,000 字符时先判 `target_text_too_long`，不启动 judge。
- 子进程 stdout 必须是一个严格 JSON 对象，**恰好**两个键：`{"met": true|false, "quote": "<字符串>"}`。
  - `met` 必须为布尔值；`quote` 必须是字符串且 ≤2000 字符；
  - `met` 为 `true` 时 `quote` 必须非空，且逐字出现在 `text` 中；
  - `met` 为 `false` 时 `quote` 可以为空，若非空也必须逐字出现在 `text` 中。
- 非零退出码、超时、响应超过 64 KiB、非 UTF-8、非法 JSON、字段不符、引用不逐字、请求未能完整送达 → 判据未知 → 整体 `ungraded`（`reason: "judge_unavailable"`）。证据带 `errorCode`：`judge_disabled`（未提供 judge）、`target_text_too_long`（目标字段太长）、`target_text_empty`（目标字段为空，判为不满足）、`judge_failed`（子进程失败或判定无效），`error` 为固定说明文本，不转发异常文本或 judge 原始输出。任何 judge 调用异常（含自定义 Judge 抛出的异常）都转为未知；只有缓存写入失败按工具错误退出（退出码 2）。
- 子进程的 stderr 丢弃；stdout 用增量读取在运行期间有界检查（累计超过 64 KiB 立即终止进程），不使用临时文件；写请求跟踪是否完整送达，未写完的请求不采纳响应。POSIX 上用 `selectors` 与非阻塞管道统一管理读写和同一个绝对截止时间，不创建常驻线程：截止时间耗尽后不再追加任何等待（等待使用真实剩余时间，采纳响应前再次核对截止时间）；读取发生错误（不是明确读到 EOF）视为响应不可信并报 `judge_failed`；子进程退出后若它派生的进程仍持有 stdout 管道，在短暂宽限窗口（约 0.2 秒）内报「output did not close」，不会等满超时；selector 初始化、注册、收发或解析任一步失败都会关闭管道并回收直接子进程，超时或超限时同样杀掉直接子进程；回收使用非阻塞 `wait(timeout=0)`（未立即退出的子进程登记到待回收列表，后续调用轮询回收），不会在截止时间之后继续阻塞等待。其它平台回退到有界读取/发送线程，并限制同时遗留的阻塞线程数量。

缓存（可选，`--judge-cache <目录>`）：key = SHA-256（规范化 JSON 数组：`rubricHash`、`snapshotHash`、`judgeVersion`、判据 id、规范化条件文本），避免字段内换行造成碰撞。每个判定存成 `<目录>/<key>.json`，内容只有判定、引用在目标文本里的 `quoteStart` / `quoteEnd`、引用的 SHA-256，以及覆盖这些字段的 `checksum`，**不保存引用原文**；命中时先核对 `checksum`，再从快照 hash 绑定的同一文本还原引用并核对 hash 与逐字引用，证据带 `cached: true`。缓存目录会先归一化；必须是当前用户拥有、组与其他用户不可写的真实目录（不能是符号链接），新建目录权限 0700、条目 0600；读取用目录描述符固定目录身份（`O_DIRECTORY | O_NOFOLLOW`）、非阻塞打开，条目必须是普通文件、属于当前用户、组与其他用户不可写且只有 1 个硬链接（否则按未命中处理）；写入同样拒绝已存在的不安全条目（非普通文件、所有者不符、组/其他可写或多硬链接），新建目录后通过目录描述符核对身份并用 `fchmod` 设 0700（不跟随被换成的符号链接），再在同一目录描述符下用临时文件 + 原子替换，拒绝覆盖 rubric / trace / 评分输出文件。损坏、key 不符、checksum / 区间 / hash 不符的条目会被忽略并重新调用 judge；写入失败是工具错误（退出码 2）。

## `lint-rubric`

```bash
uv run python -m clinic_eval lint-rubric rubric.json [--case case.json] [--reference-run trace.jsonl] [--baseline previous.json] [--freeze]
```

输出 JSON 报告；有问题（`problems` 非空）退出码 1，否则 0；文件读不了、JSON 非法、case/trace 文件格式坏是退出码 2。警告（`warnings`）不影响退出码，也不阻止冻结。报告里的消息与判据 id 先脱敏再输出；rubric 含隐私内容在解析时直接判 `invalid_rubric`。参考运行过不了 `validate` 时报告 `reference_invalid` 并跳过评分（如果该病例也没有成功提交，`reference_not_submitted` 仍会独立报告，因为那条检查不依赖 trace 是否合法）；冻结 rubric 的 hash 不符时只报告 `hash_mismatch` 并跳过评分——这些情况保留结构化 problems、退出码 1，而不是让评分器前置条件抛成工具错误。

检查项：

| 类别 | 代码 | 说明 |
|---|---|---|
| 结构 | `invalid_rubric` | 任一 schema 校验失败（未知字段、取值范围、权重为 0、重复状态/标志、正则非法、深度/数量超限、含隐私内容等） |
| 冻结 | `hash_mismatch` | 文件里的 `hash` 与内容重算结果不一致 |
| 病例 | `case_mismatch` | rubric 与 `--case` 的 `caseId` 不同 |
| 病例 | `case_reference_mismatch` | `--case` 的 `rubricRef` 指向别的 rubricId |
| 目录 | `unknown_catalog_reference` | `list_includes` 的 `match` 里身份字段（`tests`/`diagnosis`/`treatments` 的 `name`，`prescriptions` 的 `medication`）不在病例目录里，或不是字符串 |
| 矛盾 | `contradiction` | 同一 `and` 路径上的约束不可同时满足：祖先 `and` 的约束会传入每个 `or` 分支，所有分支均不可满足才报告。包括同字段 `field_equals` 要求不同值；`field_equals` 的值不满足同字段的 `field_contains` / `evidence_quote` / `field_regex`；`field_equals` 为空串且同字段有 `llm_judge`（空目标恒不满足）；`action_exists` 的每种默认/指定状态都被一个或多个 `action_absent` 对同一工具及兼容过滤条件覆盖；同一 `and` 下的多个 `or` 分组必须存在能共同成立的候选分支（分支选择会继续传给后续兄弟分组）；可评分运行隐含存在一条输入为空、输出为快照的成功 `chart_snapshot` 事件，因此覆盖 `success` 且无输入/输出过滤的 `action_absent(chart_snapshot)` 不可满足。为防指数展开，展开节点数有预算，预算用完时保守地视为可满足（不误报） |
| 参考运行 | `reference_invalid` | `--reference-run` 的 trace 过不了 `validate` |
| 参考运行 | `reference_not_submitted` | 参考运行里该病例没有成功的提交 |
| 参考运行 | `reference_ungraded` | 参考运行缺快照或快照不合法 |
| 参考运行 | `reference_unmet` | 参考运行未满足某条判据（逐条列出） |
| 参考运行 | `reference_unscorable` | 参考运行在评分时触发前置条件错误（保留为问题而非工具错误） |
| 参考运行 | `reference_judge_blocked` | 按条件树求值 `possible` 为 `false`：存在永远无法满足的 judge 条件（目标字段超过 100,000 字符），可达性无法证明 |
| 警告 | `reference_judge_unverified` | 判据依赖 `llm_judge` 且无法靠确定性短路判定（`possible: true`）；lint 没有 judge，可达性未证明 |
| 历史 | `baseline_mismatch` | `--baseline` 的 rubricId 与当前不同 |
| 历史 | `rubric_history_mismatch` | 同一 rubricId 更换了 caseId（应新建 rubricId） |
| 历史 | `version_not_incremented` | 判据内容改变后 `version` 不等于 baseline 的 `version + 1` |
| 历史 | `version_changed_without_edit` | 判据内容未变但 `version` 变了 |

`--baseline <previous.json>`：校验 rubric 历史（baseline 必须是已冻结且 hash 通过的 rubric）。判据内容按与规范 hash 一致的方式（规范 JSON，布尔值与数字严格区分，`true` 与 `1` 不同，`1` 与 `1.0` 也按不同 JSON 字面处理）比较。同一 `rubricId` 下：判据内容变化时 `version` 必须是 baseline 的 `version + 1`；内容未变时 `version` 不得变；`caseId` 不能更换；不同 `rubricId` 报 `baseline_mismatch`。CI 可以在目标分支取出上一版冻结 rubric 传给 `--baseline`，强制版本递增与已冻结内容不可变。

`--freeze`：`problems` 为空时把 `frozen: true` 与计算出的 hash 写回 rubric 文件；已冻结且校验通过时不重写（`written: false`）；有 `problems` 时退出码 1、`written: false`、文件不动；写回在目标锁内进行，临时文件写好后、替换紧前再核对文件身份与内容摘要，lint 期间文件被修改或替换时拒绝写回（退出码 2）。推荐的冻结顺序是先用 `--case`、`--reference-run` 与 `--baseline` 跑过，再加 `--freeze`。

## `compare`

```bash
uv run python -m clinic_eval compare baseline.json current.json [--output delta.md]
```

比较两份同类型的文档（自动识别，混合类型报错，退出码 2）：

- **评分结果**（两份 `score` 输出）：总体表（状态、`rawScore`、`finalScore`、`passed`、`criticalMissed`、权重）加逐条判据表（按 id 对齐；`改善` / `退化`）。`rubricHash` 或 `caseId` 不同时给出警告并标记 `comparable: false`，这类对比不是配对比较。
- **trace 摘要**（两份 `analyze` 输出）：总体指标（事件数、病例数、失败事件数、工程失效总数、完整率、零时长率）、按失效码的计数变化、逐病例数值指标与状态变化；病例集合不同时给出警告。

`--output` 省略时把 Markdown 表打印到 stdout；给出时原子写入并在 stdout 输出 `{"output", "kind", "comparable", "warnings"}`，且 `--output` 不得指向任一输入文件；写入前会重新执行输入保护并拒绝符号链接输出（防止生成期间输出被换成指向输入的链接）。输入必须自洽：评分结果会核对每条判据的权重、`critical`、`possible`、证据与 `met` 的关系、`totalWeight`、`metWeight`、`criticalMissed`、`rawScore`、`finalScore` 与 `passed`；证据按 8 种条件分别校验结构与可推导关系（例如 `action_exists` / `action_absent` 的 `count > 0` / `== 0` 必须与 `met` 一致，`list_includes` 的命中必须带非负 `index`，`llm_judge` 判定需带 `quote` 与 `cached`、错误码限定在已知集合）；未定判据必须含未知证据，`possible: false` 必须含 `target_text_too_long` 证据，`possible: true` 必须含软未知证据；graded 结果必须带快照 hash 与 `snapshotRef`；同一 `rubricHash` 的两份结果必须一致描述同一 rubricId、版本、病例、判据定义，且双方对应判据首条证据的 `kind` 与 `target` 一致，否则按坏文档拒绝；`missing_snapshot` / `invalid_snapshot` 的判据必须全部未定且证据为空。摘要会核对 `schemaCompleteness` 字段齐全、比例能由整数事件数按 4 位小数舍入得到，`questionCount <= questionAttemptCount <= eventCount` 且 `questionAttemptCount == len(questions)`，问题记录是 `{ts, question}` 对象，以及 `finalState` 重算的检查数（总数与已出结果数）、诊断列表、处方数、治疗数、嘱托字数；没有快照的病例这些统计必须全为 0 / 空列表，有快照的 `finalState` 必须是非空对象；问诊尝试数 + 成功提交 + 有快照三者至少各占一个独立事件，合计不得超过 `eventCount`。不一致或不符合 `score` / `analyze` 结构时按工具错误退出（退出码 2），不会把坏文档当成零分对比。Markdown 单元格转义方括号 `[` `]`、`*`、反引号、`~`、词边界 `_`、HTML 与表格竖线（链接与图片标记无法成形）；摘要元数据以普通文本展示，不再套反引号代码区间；`criticalMissed` 变化列与警告中的判据 id 同样转义。

## 已知限制

- 判据条件的表达边界（`field_contains` / `evidence_quote` 不解析否定句、也不检查语境；无事件先后顺序；无跨字段一致性）与 4 个可复现的已知漏洞探针（`chest-pain-timing`、`fever-instructions-negated`、`fever-instructions-keywords`、`fever-instructions-mismatch`）见 `docs/method.md` §4.2 第 9 条与 §4.3；判别力数值与空提交 floor 见 README「判别力证据」。
- 评分一次针对一个 rubric 与一个病例；多样本运行需要逐病例调用 `score`，再由使用方汇总或逐对 `compare`。
- `field_regex` 的正则由 rubric 作者提供，Python `re` 没有超时；复杂回溯型表达式可能拖慢 lint 与评分。
- `llm_judge` 的结果取决于外部 judge，本质上不确定；缓存键绑定 rubric hash、快照 hash、judge 版本与判据，改任何一项都会重新调用；条目的 checksum 能发现意外损坏，缓存目录与条目的所有者/权限/硬链接检查阻止其他用户写入或预置缓存，但同一用户主动篡改缓存不在防护范围内（checksum 没有密钥）。judge 进程由本地用户信任的命令行启动，不经 shell，但不限制子进程的网络访问或继承的环境变量；超时只终止直接子进程，不清理它再派生的进程。
- 证据文本截到 200 字符且先脱敏；需要原文时请查看 trace 与 `chart_snapshot`。
- 参考运行的可达性只由 `lint-rubric --reference-run` 检查；`score` 不强制 trace 通过 `validate`（缺快照的 trace 会得到 `ungraded` 而不是报错）。
- 冻结与打分保证的是「内容与文件内记录的 hash 一致」「评分结果绑定 hash」以及「旧结果保留旧 hash」。不带 `--baseline` 时工具没有历史版本记录：作者删掉 `frozen` 与 `hash` 后，即使不加 `version` 也能重新冻结出同版本号的新内容；在仓库里用 `lint-rubric --baseline` 对比上一版冻结 rubric（CI 从目标分支取出）才能强制版本递增。
- `--freeze` 与 `score` 覆盖已有结果都在临时文件准备好、原子替换紧前重新核对文件身份与内容摘要，并配合目标锁；核对与原子替换之间仍有极窄的本机竞态窗口。
