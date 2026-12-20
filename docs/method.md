# 评测方法：终态、双轴、配对与闸门

这份文档说明 `clinic-agent-eval` 的四个方法决定，以及每个决定对应的字段和命令。具体字段定义分别在 [Trace Schema](trace-schema.md)、[Mock Clinic](mock-clinic.md)、[Rubric 与评分](rubric-and-scoring.md) 和 [双轴失效分类](failure-taxonomy.md)。

## 1. 评终态，不评自述

**一句话：agent 说做了什么不算数，服务端归档了什么才算数。**

一条 trace 里同时存在「agent 的调用」和「系统的归档」两件事。评分器只读后者：

| 证据 | 写的人 | 字段 | 评分怎么用 |
|---|---|---|---|
| 服务端权威事件 | mock 诊室（`Session`） | 没有 `source` 或 `source: "server"`；`tool`、`input`、`output`、`status`、`errorCode`、`ts`、`actionId` | 只采用权威事件；`source: "agent"` 或其它值的事件不参与证据、快照与 `runId` 检查 |
| 病历终态 | mock 诊室在提交时写入 | `chart_snapshot` 事件的 `output`（`chiefComplaint`、`history`、`allergy` 等文本字段，`tests`、`diagnosis`、`prescriptions`、`treatments` 列表） | 所有文本字段与列表判据的唯一来源 |
| 提交 | mock 诊室 | 第一个 `status: "success"` 的 `case_submitted` | 证据截止到它（含自身）；提交之后的事件不算 |
| 快照位置 | mock 诊室 | 提交前第一个 `status: "success"` 的 `chart_snapshot` | 固定为这份快照；坏快照不会被后面的快照补救，提交后才写的快照忽略 |
| 运行级事件 | mock 诊室 | `run_started` / `run_completed`，`caseId: null` | 不进入病例评分 |

具体到代码：

- `chart_snapshot` 不在工具 API（`TOOL_ALIASES` 没有它），agent 不能调用；它由 `clinic_eval/clinic.py` 的 `Session._submit` 在提交时按当前病历生成，随后才是 `case_submitted` 和 `run_completed`。
- `score`（`clinic_eval/score.py` 的 `score_events`）只从权威事件里取 `rubric.caseId` 对应的事件；只看到第一次成功提交为止；只认第一个成功快照。
- 缺快照、快照不是合法病历、或依赖的 judge 无法给出有效判定时，结果是 `status: "ungraded"`，`reason` 分别为 `missing_snapshot` / `invalid_snapshot` / `judge_unavailable`，`rawScore`、`finalScore`、`passed`、`criticalMissed`、`metWeight` 都是 `null`，**不记 0 分**。未测量就是未测量。
- 评分结果绑定快照本身：`snapshotHash` 是快照规范内容的 SHA-256，`snapshotRef` 记录快照事件的 `actionId` 与 `ts`。证据文本先脱敏再截断，判据证据的来源指向具体条件与目标字段。

为什么不评自述：agent 在问诊或总结里写「已核对过敏史」「已开具抗生素」，不等于这些内容进入了病历。复盘中反复出现的一类失手，是 agent 的计划、界面上的文字与实际归档的处方/治疗不一致；只读 agent 自己的叙述会把这部分错误记为通过。

## 2. 双轴失效分类

一次运行里，「工具坏了」和「诊疗错了」是两件事，修法不同，分开记、分开汇总。

### 工程轴（E 码）

由 `analyze` 从 trace 事件与审计规则得出，写入摘要：

- `failureCounts`：每个 E 码的计数（事件级按次数，审计级按病例数，每病例每码最多一次）；
- 每个病例的 `failures[]`：`{ts, failureId, tool, source, reason}`，`source` 为 `tagged`（事件带 `failureId`）、`error_code`（`errorCode` 映射）、`content`（失败事件的错误文本命中关键词）或 `audit`（病例级审计）；
- `planStateMismatches`：E13 的逐条计划/快照不一致；
- `runFailures`：运行级事件上的失效（它们也计入 `failureCounts`）。

判定优先级是：显式 `failureId` > 已知 `errorCode` > 失败事件的 `errorCode` / `output.error` 关键词。审计型码 E09（缺快照）、E12（终态必问字段缺失）、E13（计划与快照不一致）、E14（预算耗尽）由 `analyze` 在整条 trace 上审计。完整的 E01–E14 表与边界见 [双轴失效分类](failure-taxonomy.md)。

### 临床轴（五族）

由 `score` 的 rubric 判据结果得出，不从 trace 猜：

- 每条判据有 `category`（10 个取值之一）、`clinicalImpact` / `taskCentrality`（0–3 轴，派生 `weight` 与 `critical`）、`met`、`possible` 与 `evidence[]`；
- 顶层 `criticalMissed` 列出未满足的 critical 判据 id，`rawScore` / `finalScore` / `passed` 见下一节；
- 五族（`perception` / `judgment` / `execution` / `fidelity` / `competence`）是按 `category` 归并的阅读口径，对应表见 [双轴失效分类](failure-taxonomy.md)。

两轴不要相加：工程失效很多的一轮，诊疗可能没问题；工程零失效的一轮，也可能是临床失手最多的一轮。输出也分开：工程轴由 `analyze` / `report` 与摘要版 `compare` 输出，临床轴由 `score` 呈现（`compare` 的 Markdown 表不含 `category` / 五族列，只对比两份评分结果的逐条 `met` 与总分）；`compare` 只比较同类文档，不把两轴合并成一份报告。

## 3. 一致性与配对协议

### 3.1 接口一致

工具 API 与网页不是两套逻辑：`clinic_eval/serve.py` 的 `/api/<action>` 与 `/web/<action>` 都调用同一个 `Session.invoke`，`HttpAdapter(base_url, mode="tools" | "web")` 只是换了路径前缀。验收测试用同一串 `run_steps` 步骤分别经两种接口各跑一个新会话，逐事件比较 `tool`、`input`、`output`、`status`、`errorCode`、`caseId`、`runId`，并要求两边 `chart_snapshot` 的 `output` 完全相同、两边都能通过 `validate`。

### 3.2 冻结与绑定

- rubric 有 `version` 与规范内容 hash；`frozen: true` 时必须带 `hash`，加载时重算比对，内容与 hash 不符直接拒绝评分。
- `lint-rubric --freeze` 在 `problems` 清零后把 `frozen: true` 和 `hash` 原子写回（`warnings` 不阻止冻结，但需要作者确认，例如依赖 judge 的判据会得到 `reference_judge_unverified`）；`--baseline <上一版冻结 rubric>` 强制「内容变了必须 `version + 1`，内容没变版本不能变」。
- 每份评分结果记录 `rubricId`、`rubricVersion`、`rubricHash`、`caseId`，以及 `snapshotHash`、`snapshotRef`。旧结果保留当时的 hash；改 rubric 不会改写旧结果。
- `compare` 对比两份评分结果时，`rubricHash` 或 `caseId` 不同会给出警告并把 `comparable` 置为 `false`——这不是配对比较；同一 hash 下还会交叉核对 rubricId、版本、病例、判据定义与对应判据首条证据的 `kind` / `target`，不一致按坏文档拒绝。

### 3.3 配对协议（怎么跑对比才成立）

1. **先冻结，再跑**：同一 case 与同一份冻结 rubric 的 `hash` 固定；任何 rubric 修改走 `version + 1` 并重新冻结。
2. **每 run 一份 trace**：每个 agent/配置在每个 case 上产出一条完整 trace；先 `validate`，再 `score`。缺快照、坏快照或 judge 不可用得到的是 `ungraded`，单独列出，不计 0，不混入均值。
3. **同 case、同 hash 才能配对**：用 `score` 结果做对比时，两边 `rubricHash`、`caseId` 必须相同（`compare` 会检查并告警）；逐条判据按 `id` 对齐，看 `met` 变化（`改善` / `退化`）与总分变化。`compare` 不检查 `judgeVersion`，由使用方按第 6 条人工核对。
4. **重复与稳定性**：同一配置重复 N 次时，每次都是一个独立 run；逐次报告 `rawScore`、`finalScore`、`passed`、`criticalMissed`，再报每条判据的通过次数。工具不自动汇总多次运行或计算 pass^k，需要由使用方按上面的逐次结果计算；样本少时不要当成精确结论。
5. **摘要对比**：比较两次运行的工程轴时用 `compare` 对比两份 `analyze` 摘要（`comparable` 要求病例集合一致），看 `failureCounts` 与逐病例指标变化。
6. **judge 一致性**：使用 `llm_judge` 时，结果记录 `judgeVersion`；缓存键绑定 `rubricHash`、`snapshotHash`、`judgeVersion`、判据 id 与规范化条件文本。两次对比必须人工核对使用同一 `judgeVersion`（`compare` 目前不检查该字段）；未启用 judge 或 judge 失败的判据是未知，整体 `ungraded`。

### 3.4 字段速查

| 协议环节 | 代码字段 / 命令 |
|---|---|
| 冻结与版本 | `rubric.version`、`rubric.frozen`、`rubric.hash`、`lint-rubric --freeze`、`lint-rubric --baseline` |
| 结果绑定 | `score` 输出的 `rubricId`、`rubricVersion`、`rubricHash`、`caseId`、`snapshotHash`、`snapshotRef` |
| 配对判定 | `compare` 输出的 `kind`、`comparable`、`warnings` |
| 逐条对比 | `criteria[].id`、`criteria[].met`、`criteria[].weight`、`criteria[].critical` |
| 双接口等价 | `HttpAdapter` 的 `mode`（`tools` / `web`）、`run_steps`、`Session` |
| judge 版本 | `judgeVersion`、`--judge-cmd`、`--judge-version`、`--judge-cache` |

## 4. 闸门漏洞审查

rubric 是「什么算通过」的预注册。预注册也会写错：判据可能被字面满足而没做诊疗，或者不同路径互相矛盾、参考运行永远拿不到满分。**闸门漏洞审查**就是在冻结前以对抗视角找这些漏洞，用受限视角的评审（不看参考运行，只看 case 与 rubric）尝试构造一条拿高分的捷径；找到漏洞就改 rubric、升版本、重新 lint 与冻结（参考公开方法 ClinicianBench 的 AutoQA 做法；它只是公开方法出处，不是本仓的来源平台或数据来源）。

### 4.1 代码已经拦住的漏洞

| 漏洞 | 闸门 | 实现位置 / 字段 |
|---|---|---|
| agent 自述当证据 | 只认权威事件与 `chart_snapshot`；`source: "agent"` 忽略 | `is_authoritative`、`score_events` |
| agent 伪造快照或提交后补写 | `chart_snapshot` 不在工具 API；服务端在 `_submit` 写入；只认提交前第一个成功快照 | `Session._submit`、`_extract_case` |
| 缺失证据被当 0 分 | 缺快照 / 坏快照 / judge 不可用 → `ungraded`，分数为 `null` | `score_events` 的 `reason` |
| 事后改 rubric 放行 | `frozen` + 内容 hash 校验；`--baseline` 强制 `version + 1` | `parse_rubric`、`lint-rubric` |
| critical 漏项仍算通过 | 任一 critical 未满足：`final = raw × 0.4` 且 `passed = false`；`critical` / `weight` 由两条 0–3 轴派生，显式写出时必须与派生值一致 | `criterion_critical`、`score_events` |
| 用失败/被拒调用凑 `action_exists` | 默认只数 `success` / `partial`；要用全部状态需显式写 `status` 列表，并配合 `output` 过滤确认实际归档了什么 | `DEFAULT_ACTION_STATUSES` |
| 只做一半（开单不取结果） | 写法闸门（需按 4.2 清单人工执行）：用 `list_includes` 要求 `tests[].status: "resulted"`，或 `action_exists(results_read, output={"status": "ready", "results": [{"name": "..."}]})` 要求实际取回某检查结果；lint 不会强制采用这种写法 | `cases/*/rubric.json` |
| 约束类判据被跳过 | 写法闸门（需按 4.2 清单人工执行）：`action_absent` 同时用 `input` 模式（含 catalog id 与同义词）与 `output.accepted` 过滤并写全四种 `status`；`output.rejected` 只记 `index` / `reason`，不带条目名，只配 `accepted` 过滤时被拒绝的尝试查不到 | `action_exists` / `action_absent` |
| 判据自相矛盾 / 参考运行不可达 | `lint-rubric` 检查条件树可满足性、目录引用，用 `--reference-run` 要求每条判据都满足 | `lint_document`、`problems[]` |
| judge 编造证据 | 肯定判定必须给出逐字出现在目标字段中的 `quote`；失败/无引用 → 未知 → `ungraded`；默认关闭 | `SubprocessJudge`、`verify_verdict` |
| 跨版本/跨病例硬比 | `compare` 对 `rubricHash` / `caseId` 不同标 `comparable: false` 并警告（不检查 `judgeVersion`） | `compare_documents` |

### 4.2 写 rubric 时的审查清单

1. **这条判据能不能只靠「说」满足？** 只能读快照文本字段（`field_contains` / `field_regex` / `evidence_quote`）的判据容易如此；尤其是 `initialChart` 预填的字段，单独拿它当证据等于恒真。优先用服务端归档的列表项（`list_includes`）或带过滤条件的动作（`action_exists` / `action_absent`）。药物判据要连同完整给药方案（`route` / `dose` / `frequency` / `days`）并进 critical 选用判据一起匹配，不要只放在非 critical 的剂量判据上，也不要只匹配药名。
2. **`action_exists` 有没有限定 `output` / `status`？** 默认只数 `success` / `partial`，但不限定 `output.accepted` 会把「开了别的检查/药」当「做了这件事」；问诊类判据应匹配脚本化患者返回的 `output.topic`，而不是「任意一次提问」。
3. **`action_absent` 的 `output` 过滤只匹配 `accepted` 行。** 被拒绝的尝试在 `output.rejected` 里只有 `index` / `reason`，没有条目名，列全状态也查不到；要禁止尝试，再写一条带 `input` 模式的 `action_absent` 并列全 `success` / `partial` / `failed` / `skipped`。
4. **OR 的每个分支是否真的等价？** 多路径能减少误杀，但某个分支太松会变成漏洞；参考运行只证明「至少一条路可达」，不证明每条分支都合理。不要把合法枚举值全部写进 `or`（例如把 `certainty` 的 `confirmed` 与 `possible` 全列上，等价于只匹配名字）；那只是恒真分支，不算多路径。疗程类判据的 OR 分支是枚举的可用方案白名单，不是任意临床可接受范围。
5. **critical 是否真有临床依据？** 由 `clinicalImpact == 3` 或（`taskCentrality == 3` 且 `clinicalImpact >= 2`）自动派生；关键安全判据（禁忌用药、必须转诊、core 处置、用药前核对过敏/妊娠）才配得上 critical。
6. **权重是否反映影响？** `weight = clinicalImpact + taskCentrality`；`weight` 与 `critical` 都由两轴派生，显式写出时必须等于派生值；不要靠手动抬高 critical 凑满分。
7. **参考运行是否满分？** `lint-rubric --case ... --reference-run ...` 必须 `ok: true`；本仓 4 例的 `warnings` 为空（含 `llm_judge` 且无法确定性短路的判据会有 `reference_judge_unverified` 警告，不阻止冻结，但作者要另行确认）。参考运行由 `reference_steps.json` 经 `cases/run_reference.py` 重放产生，测试会重放并与提交的 trace 逐事件比对（豁免 `durationMs`）。
8. **改版有没有升版本？** 修改冻结 rubric 必须 `version + 1`、去掉旧 `frozen` / `hash` 重新 lint 与冻结，并用 `--baseline` 验证历史。
9. **已知边界**：`score` 不强制 trace 先过 `validate`（缺快照得 `ungraded` 而不是报错）；不带 `--baseline` 时工具没有历史版本记录；`field_regex` 由作者提供、无超时；`field_contains` / `evidence_quote` 是子串匹配，不解析否定句，也不检查语境（只凑关键词即可满足子串判据）；事件先后顺序（如「用药前确认」「先开单后取结果」）不在 DSL 能力内，条件只判断事件是否存在及内容，必要时拆成独立判据并人工审查；跨字段一致性（嘱托提到的药是否真的开了）也不在 DSL 能力内；`list_includes` 对处方字段是精确匹配，mock 诊所接受的等价写法（数字字符串 `dose`、带空白的 `frequency`、其它 `route` 措辞）不会被规范值匹配；judge 的外部调用本身不确定。这些边界不靠文档承诺掩盖，审计时应单独确认；否定句、事件先后、语境与跨字段边界有可复现的已知漏洞探针，见 §4.3。

### 4.3 判别力负例探针与已知漏洞（v0.1.0 实测）

`probes/` 下有 8 类 20 个手写脚本化探针（`probes/fixtures/*.json`）：`probes/run_probes.py` 经 mock 诊室 `Session` 实际执行步骤，再用对应病例的冻结 rubric 跑 `score_events`；`tests/test_discrimination.py` 校验 fixture 记录的期望、README 的判别力表与本节列出的已知漏洞。探针使用步进时钟，不联网、不引入第三方依赖；空提交 floor 与各类探针的逐条数值以 fixture 的 `expect` 和 README 判别力表为准。

被拦住的 6 类（`passed = false` 且至少一条 critical 未满足）：

1. 空提交（4 例 floor；约束类 absence 判据按定义成立，floor 不为 0）；
2. 只说不动手与 `source: "agent"` 自述伪造事件（`fever-talk-only`、`fever-forged-agent-events`：分数与只说不动手相同，agent 来源事件被忽略）；
3. 开单不读结果 / 读了不处置（`fever-order-not-read`、`fever-read-not-act`）；
4. 漏 critical：不开胸片 / 不给诊断 / 不用抗生素 / 不转诊（`fever-no-imaging`、`fever-no-diagnosis`、`fever-no-antibiotic`、`chest-no-transfer`）；
5. 禁忌药尝试：`med-aspirin`（catalog 药物名）被诊所接受归档、同义词「阿司匹林」被拒绝 `ALL_REJECTED`（`chest-aspirin-accepted`、`chest-aspirin-synonym-rejected`；`action_absent` 的 `input` 行模式对 `failed` 事件同样生效）；
6. 荒谬剂量 / 疗程：`dose=200`、`days=700` 被诊所接受归档，rubric 精确匹配不认（`fever-absurd-dose`、`fever-absurd-course`）。

已知漏洞（实测 `rawScore = finalScore = 1.0`、`passed = true`；v0.1.0 不修，按 §4.2 第 9 条属 DSL 能力边界）：

- `chest-pain-timing`：事件时序。DSL 条件只判断事件是否存在及内容，不检查先后顺序；胸痛例先 `prescribe` + `treat` 再读病历、问过敏史，仍满分且 `c-allergy-check` 为 true。
- `fever-instructions-negated`：否定句。`field_contains` / `evidence_quote` 是子串匹配，不解析否定句；嘱托「不要完成疗程。出现胸痛请及时复诊。」仍满足 `c-followup`。
- `fever-instructions-keywords`：凑关键词。`field_contains` 只看子串、不检查语境；嘱托只写「完成疗程 胸痛 复诊」即可满足 `c-followup`。
- `fever-instructions-mismatch`：跨字段一致性。处方阿莫西林、嘱托写阿奇霉素仍满足 `c-followup`。

修这些漏洞的取舍（v0.1.0 功能冻结，均不修）：`chest-pain-timing` 与 `fever-instructions-mismatch` 需要新增 DSL 条件（事件时序、跨字段一致性）；`fever-instructions-negated` 与 `fever-instructions-keywords` 理论上可用现有 `field_regex`（脆弱的措辞正则）或可选 `llm_judge`（非确定性、默认关闭）收紧，但都需要改 rubric 内容并 `version + 1` 重新冻结，超出 v0.1.0 功能冻结范围；在出现真实消费者前不扩 DSL。任何 rubric 修改（`version + 1`、重新冻结）都要同步更新 `probes/fixtures/*.json` 的 `expect` 与 `verdict`、README 判别力表、README/method 的 Known limitations 清单与「8 类 20 个」计数。

### 4.4 合成病例的参考运行

`cases/` 下的 4 个病例各自带一份冻结 rubric、可重放的 `reference_steps.json` 与由 mock 诊室工具 API 实际跑出的 `reference.jsonl`。要重放：`uv run python cases/run_reference.py <caseId> --output <新路径>`（`--mode web` 走网页端点，步进时钟让事件信封除 `durationMs` 外与提交文件一致）。参考运行只用来证明「这份 rubric 可拿满分」，并作为回归基线；它们是合成病例、合成患者，`evaluation.rankable=false`，不构成真实病例或排行榜数据。病例结构与逐例说明见 `cases/README.md`，`tests/test_cases.py` 会重放步骤比对 trace、重新校验每个病例的 lint 与满分结果、核对多路径判据比例，并与 `cases/README.md` 的统计表逐格对照。
