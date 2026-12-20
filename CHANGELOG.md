# Changelog

本文件记录对外可见的改动，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

v0.1.0 是方法演示与回归 harness 的首个版本，**功能冻结**：后续改动只修 bug 或补判别力证据，不扩展 DSL、病例或平台功能。

## [0.1.0] - 2026-12-20

### Added

- Trace schema v1 与 `validate`：信封完整性与类型、隐私检查（值与键）、追加工具 `accepted` 行校验、病历快照取值校验、病例结构规则（提交前必须有 `chart_snapshot`、快照之后不再改病历、失败的提交不算提交）；报错里的值先脱敏再截断。
- `analyze`：逐病例时间线、病历终态、长间隔、工程轴失效分类，以及四项病例级审计（E09 / E12 / E13 / E14，每个码每个病例最多记一次，审计以首次成功提交为截断点）；`questionCount` 只计有效问诊并另列 `questionAttemptCount`；运行级失效单列 `runFailures`；`--metadata` 把运行配置绑进摘要。
- `report`：由摘要生成 Markdown 复盘，可与基线对比；渲染前校验摘要形态，表格单元格统一转义。
- `redact`：去除联系方式（含写成数值的手机号）、令牌与私钥块、身份字段和 `text` 键；结构化 `Cookie` / `Set-Cookie` 任意 JSON 形态与 header 键值对递归清理，占位符字段保持清洁；快照数字字段含敏感内容时拒绝改写而非生成非法快照；重叠的命中整段打码，同类不同值编号占位；允许原地脱敏。
- 统一的退出码（正常 / 有问题要报告 / 工具没跑起来），输出原子写入、新文件遵循 umask，`--output` 不得覆盖任何输入文件（按文件身份比较）；时间戳只接受最多 6 位小数，JSON 拒绝溢出数值、不能精确往返的浮点数与重复键。
- 双轴失效分类：工程轴 14 个 E 码，临床轴五族，见 `docs/failure-taxonomy.md`。
- `leak-scan`：内置规则加外部禁用词表；扫描文件内容、文件名与目录名、符号链接目标；只有每个文件都被读过才算 clean，读不了的（二进制、非 UTF-8、过大、无权限、嵌套仓库、二进制 diff、解不了码的历史行）列在 `notScanned`；`--history` 分两遍扫描全部提交的信息与 diff（含重命名、复制与 BOM 文件），给出提交、文件与行号，拒绝浅克隆，git 以固定 C locale 运行；输出里的命中与路径一律打码；结构化 Cookie / header 键值对解码后扫描，JSON 中键为 `hash` 的合法 64 位小写十六进制机器摘要不按自由文本规则扫描；CI 每次推送做仓库自检。
- Mock clinic（`serve`）：CaseSpec 校验与目录检索（名称/同义词、用药推导字段）；会话引擎按脚本化患者应答、按 `delayMs` 释放检查结果、推导处方 `doseUnit`/`quantityUnit`/`quantity`、逐行接受或拒绝追加写入；服务端权威 trace（每次调用一个事件，提交时依次写 `chart_snapshot` → `case_submitted` → `run_completed`，重写整个文件原子落盘）；`/api/<action>` 工具 API 与 `/web/<action>` 简易网页共用同一会话引擎；`clinic_eval.adapter.HttpAdapter` 参考客户端与 `run_steps` 脚本化 agent；双接口等价单测（同一串步骤产出一致事件与快照）；HTTP 要求同源 `Content-Type: application/json` 与严格 JSON 解析，trace 路径排他创建并归一化，请求携带隐私内容时拒绝（`PRIVACY_REJECTED`），trace 只记契约字段，处方数量用有理数精确向上取整，写入失败回滚内存状态且不跳事件编号，存储失败统一返回 `STORAGE_ERROR`；trace 写入改用不跟随符号链接的同目录临时文件 + `os.replace`，核对目录与文件身份（被换文件即拒绝）；请求头带解析缺陷、重复 `Content-Type`、畸形 `Host`、绝对请求目标、超长 `Content-Length` 一律拒绝；会话时钟统一转 UTC，预算上限 86400 秒并按微秒向上取整；问诊必须含可见字符；关键词匹配支持驼峰与词尾变形并排除 `non-empty`；网页原样显示响应文本。
- Rubric DSL 与 `lint-rubric`：判据两条 0–3 严重度轴派生出 `weight` 与 `critical`（写了就必须一致，权重必须 ≥1）；8 种条件（`field_equals` / `field_contains` / `field_regex` / `list_includes` / `action_exists` / `action_absent` / `evidence_quote` / `llm_judge`）、`and` / `or` 嵌套条件组、状态/标志不重复与 `list_includes` 取值按快照类型/枚举校验；rubric 含隐私内容（含任意 JSON 形态的结构化 `Cookie` / `Set-Cookie` 字段、裸 header 键值对、布尔值凭据与身份键；独立凭据值只豁免完整占位符或空串，不把带 `=` 填充的值误判为已脱敏）拒绝，格式合法的顶层 `hash` 不按自由文本扫描；语义内容规范 SHA-256 hash，冻结（`frozen: true` + `hash`）后内容不符即拒绝，评分前从规范内容重建 rubric 并绑定 `stored_hash`（篡改派生字段、正则或嵌套参数无效）；`lint-rubric` 检查结构、hash、病例 id 与 `rubricRef`、目录引用、条件树饱和性矛盾（祖先 `and` 约束传入每个 `or` 分支，多个 `action_absent` 覆盖 `action_exists` 全部状态，空字段 `field_equals` 与同字段 `llm_judge` 冲突，展开预算防指数爆炸）、参考运行校验/提交/快照/逐条满足与条件树可达性（`possible` 区分软未知与永远无法满足），`--baseline` 按规范 JSON 严格区分布尔与数字校验历史版本不可变与 `version+1`，`--freeze` 在目标锁内写临时文件、替换紧前再核对文件身份/摘要并原子写回，问题未清零或已被改动的冻结 rubric 拒绝写入；参考运行校验失败或 hash 不符时保留 problems 退出 1；报告消息先脱敏。
- `score`：只读 `chart_snapshot` 与提交前的服务端权威事件（`source` 缺席或 `"server"`；`agent` 等来源忽略）；权威事件的 `status` 必须是已知枚举、`runId` 必须是 `null` 或非空字符串；`raw = metWeight / totalWeight`，`passed = raw >= 0.75 且无未满足 critical`，任一 critical 未满足时 `final = raw × 0.4` 且 `passed = false`，阈值用精确有理数比较；缺快照、快照不合法或 judge 不可判时结果为 `ungraded`（分数为 `null`、不记 0 分）；提交前第一个成功 `chart_snapshot` 固定为快照位置（坏快照不被后续补救），快照列表项按诊所归档类型校验；混合 `runId` 或畸形事件状态按工具错误拒绝；判据带 `possible`，证据与 `met` 一致；证据按 8 种条件逐类核对结构与可推导关系（`count`/`met`、`list_includes` 的 `index`、`llm_judge` 错误码、`quote`/`cached`、软/硬未知与 `possible` 关系），`field_regex` 证据不再输出 `pattern`；证据文本按全文上下文脱敏后截断（中文紧邻 `Bearer` 凭据也能识别；局部片段与敏感区间重叠时整段替换，标识与 rubric 参数同样脱敏，孤代理字符替换为 U+FFFD），每条判据最多 50 条证据并标注截断，同时保留决定 `met`/`possible` 的关键证据；输出路径内部归一化、对外 stdout 路径脱敏（保留相对路径），按目标加进程间锁、首次创建排他（硬链接）、覆盖前核对 inode 身份与内容摘要及 rubric 元数据，拒绝覆盖不同 rubric hash / 版本 / id / 病例或非评分结果的已有文件。
- 可选 LLM judge（默认关闭、不联网）：`SubprocessJudge` 用 stdin/stdout JSON 调用外部命令（不经 shell、请求 1 MiB / 目标文本 100,000 字符上限），stderr 丢弃、stdout 增量读取超过 64 KiB 立即终止，POSIX 上用 `selectors` + 非阻塞管道统一管理读写与绝对截止时间（无遗留线程，读异常不被当成有效响应，子进程退出后继承 stdout 不关闭在宽限窗口内报错），非 POSIX 回退线程数有界；`judge.version` 每轮评分只安全读取一次，属性异常按不可用处理并输出固定错误文本；肯定判定（`met: true`）必须给出逐字出现在目标字段里的非空 `quote`，否定判定可为空引用，空目标字段判为不满足且不调用 judge；任何 judge 异常或无效判定使结果为 `ungraded`（固定错误文本，不转发异常或输出）；缓存键为规范 JSON 数组的 SHA-256，条目只存判定、引用的 span 与 SHA-256 及 checksum（不存原文），缓存目录归一化并要求当前用户拥有、不可被组/其他用户写的真实目录，条目须为当前用户拥有、组/其他用户不可写且单硬链接的普通文件，`dir_fd` + `O_NOFOLLOW`/`O_NONBLOCK` 安全读写与原子替换，拒绝非普通文件并保护输入/输出文件。
- `compare`：比较两份 `score` 结果（总体分数与逐条判据变化，`rubricHash` 或 `caseId` 不同时标注不可配对；同一 hash 下交叉核对 rubricId、版本、病例、判据定义及对应判据首条证据的 `kind`/`target`；核对判据/证据/`possible`/总分自洽、快照绑定与 `ungraded` 关系）或两份 `analyze` 摘要（总体指标、失效码计数与逐病例指标 delta，核对 `schemaCompleteness`、问题记录结构、`questionAttemptCount <= eventCount` 与从 `finalState` 重算的检查/诊断/处方/治疗/嘱托统计及无快照默认值），输出 Markdown 表（单元格转义 `[` `]`、`*`、反引号、`~`、词边界 `_`、HTML 与竖线；元数据以普通文本展示），stdout 输出路径脱敏；混合类型或坏文档按工具错误退出。
- 开发期静态检查（ruff，经 `uvx` 运行，不进运行依赖）。
- 4 个合成病例（`cases/case-fever-cough`、`case-chest-pain`、`case-dysuria`、`case-asthma`）：每例含 `case.json`、冻结的 `rubric.json`（`version: 1` + `hash`）、可重放的 `reference_steps.json` 与由 mock 诊室工具 API 实际运行产生的 `reference.jsonl`；共 37 条判据、14 条 critical、9 条含 `or` 多路径（约 24.3%，只算真实替代方案/措辞，不含恒真枚举），参考运行全部满足（`rawScore = finalScore = 1.0`、`passed = true`、`criticalMissed = []`）；`cases/run_reference.py` 可重放参考步骤（`--mode` 支持 tools / web，步进时钟使事件信封除 `durationMs` 外一致）；`cases/README.md` 给出病例统计、判据口径与新增流程。
- 评测方法文档 `docs/method.md`：评终态不评自述（权威事件、`chart_snapshot`、`ungraded`）、双轴失效分类、一致性与配对协议（接口等价、冻结 hash 绑定、`compare` 配对条件与不检查 `judgeVersion` 的边界）、闸门漏洞审查（代码闸门表与 rubric 审查清单），字段与 `analyze` / `score` / `compare` 输出一一对应；README 改写为「是什么 / 不是什么」、5 分钟 quickstart、合成病例表与发布前自检（补明作者/提交者身份不在 `leak-scan` 范围及人工核对要求）。
- `tests/test_cases.py`：校验病例数量、`rubricRef` / `referenceRun` 指向、冻结 hash、`lint-rubric` 无问题、参考运行通过 `validate`、重放 `reference_steps.json` 与提交 trace 逐事件一致（豁免 `durationMs`）、逐条判据满足且满分的 `score`、多路径判据比例、`cases/README.md` 统计表与 rubric 一致，并用 CLI 走通每例的 `validate` → `analyze` → `score` → `report` 流程。

- Agent 上手层：根目录 `CLAUDE.md`（架构地图、硬不变量、验证三件套、常见任务与易错点）与项目技能 `.claude/skills/clinic-eval/SKILL.md`（按任务路由的工作流）；README 文档列表挂入口。
- 判别力负例探针 `probes/`：8 类 20 个手写脚本化作弊/失效探针（`probes/fixtures/01..08-*.json`，fixture 写清步骤、`verdict`（`blocked` / `known-loophole`）与逐条 `expect`），`probes/run_probes.py` 经 mock 诊室 `Session` + `score_events` 重放并输出 README 的两张判别力表（空提交 floor 逐例表 + 每类一行的作弊/捷径表）；覆盖空提交、只说不动手与 `source: "agent"` 伪造事件、开单不读结果 / 读了不处置、漏 critical、禁忌药尝试（accepted 与同义词 rejected）、荒谬剂量 / 疗程、嘱托捷径（否定句 / 凑关键词 / 与处方不一致）与事件时序作弊；`tests/test_discrimination.py` 校验 fixture 期望、trace 合法性、已知漏洞写入 `docs/method.md` 与 README、README 表与探针输出逐行一致。
- README 首屏「判别力证据：证明了什么 / 没证明什么」：Reference ceiling、Empty-agent floor（floor 非 0 的原因）、8 类作弊/捷径结果表、已知漏洞清单（`chest-pain-timing`、`fever-instructions-negated`、`fever-instructions-keywords`、`fever-instructions-mismatch`）与诚实边界（4 个合成病例、手写脚本化 trace、`evaluation.rankable=false`、不是模型能力或临床结论）。
- `docs/method.md` §4.3「判别力负例探针与已知漏洞（v0.1.0 实测）」：被拦住的 6 类探针与 4 个已知漏洞的实测结论、根因（DSL 能力边界）及不修理由；`§4.2` 第 9 条与 `CLAUDE.md` 同步指向探针。
- 版本与冻结：`CHANGELOG.md` 的 `[Unreleased]` 收口为 `[0.1.0] - 2026-12-20`；README 与 `CLAUDE.md` 声明 v0.1.0 功能冻结（后续只修 bug 或补判别力证据）；不改 rubric、不改 `clinic_eval/` 运行时代码。

### Changed (PR4)

- `docs/failure-taxonomy.md` 临床轴与代码对齐：rubric 判据声明的是 `category`（10 个取值，定义于 `clinic_eval/rubric.py`）并用 `clinicalImpact` / `taskCentrality` 派生 `weight` / `critical`；`score` 输出 `criteria[]` 的 `met` / `category` / `critical` 与顶层 `criticalMissed`，不再声称 rubric 直接声明五族；五族改为按 `category` 归并的阅读口径并给出对应表。
- README 与 `docs/method.md` 补齐评终态不评自述、双轴、配对协议与闸门漏洞审查；`cases/README.md` 记录四个病例的判据统计、校验命令与新增流程。

### Changed (PR3 r4)

- 隐私与脱敏：`Cookie` / `Set-Cookie` 结构化字段支持对象、嵌套数组、裸 `[name, value]` 与 `{name, value}` 键值对，布尔/数字凭据同样检测；`cookie_value_has_content` 只豁免空串与完整占位符；header 对象统一走字典清理（删除身份键/`text`、键名脱敏、强制清理 `value`）；`redact` 的快照数字字段保护仅作用于 `chart_snapshot` 的特定路径，不再误伤其它事件。
- `leak-scan`：JSON 解码遍历保留重复键的键值关系，结构化 Cookie 字段与裸 header 键值对直接产生固定 `[json]` 摘要的 `token` 命中，不再依赖自由文本正则；其它兄弟节点、Unicode 转义与外部禁用词表继续扫描；合法 `hash` 字段仅豁免内置自由文本规则；历史扫描对 JSON/JSONL 做结构化扫描，遇到无法独立解析的 `.json` diff 片段时读取对应提交的文件内容，摘要统一用固定占位符。
- 评分：求值同步返回决定根节点 `met`/`possible` 的证据位置，截断保留真正决定结果的证据；`check_score_result` 校验最后一条实际求值的证据与确定的 `met` 一致，并按 8 种条件校验精确键集合、合法 target、参数形态与可推导关系，`llm_judge` 各状态字段/固定错误文本/版本与顶层一致；`judge.version` 用 `inspect.getattr_static` 区分属性缺失与已声明属性异常；`score` CLI 保存评分前输出身份/摘要，锁内核对一致后才写入，防止评分期间并发出现或同 inode 改写的兼容结果被静默覆盖。
- Judge 与缓存：POSIX 路径严格按绝对截止时间收尾（不再追加 50ms 宽限，采纳响应前复核截止时间），selector 初始化/注册等异常统一关闭管道并回收子进程；写入缓存前复用条目安全校验（所有者/权限/硬链接），新建目录通过目录描述符核对身份并用 `fchmod` 设置 0700，避免对换入的符号链接执行 `chmod`。
- lint 与 compare：条件树求解把 OR 分支约束传给后续兄弟分组，多个 OR 可共同满足才算可满足；隐含要求可评分运行存在成功 `chart_snapshot`，拒绝覆盖 `success` 且无过滤的 `action_absent(chart_snapshot)`；`--freeze` 固定解析后的目标与父目录身份，替换前复核目标未变；`compare` 写入前重新核对输入保护并拒绝符号链接输出；摘要校验新增问诊+提交+快照最小事件数与 `finalState` 非空对象；`analyze` 将非字符串问诊输入归一化为空串。
- 文档：修正 compare 摘要计数公式，同步上述契约与示例。
- r5 修正：judge 杀掉子进程后改为非阻塞回收（不再额外等待 5 秒，离场子进程进入待回收列表）；证据截断额外保留首个已求值条件，避免同 rubric 结果因首条证据不同而被 compare 误判。
