# Changelog

本文件记录对外可见的改动，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

## [Unreleased]

### Added

- Trace schema v1 与 `validate`：信封完整性与类型、隐私检查（值与键）、追加工具 `accepted` 行校验、病历快照取值校验、病例结构规则（提交前必须有 `chart_snapshot`、快照之后不再改病历、失败的提交不算提交）；报错里的值先脱敏再截断。
- `analyze`：逐病例时间线、病历终态、长间隔、工程轴失效分类，以及四项病例级审计（E09 / E12 / E13 / E14，每个码每个病例最多记一次，审计以首次成功提交为截断点）；`questionCount` 只计有效问诊并另列 `questionAttemptCount`；运行级失效单列 `runFailures`；`--metadata` 把运行配置绑进摘要。
- `report`：由摘要生成 Markdown 复盘，可与基线对比；渲染前校验摘要形态，表格单元格统一转义。
- `redact`：去除联系方式（含写成数值的手机号）、令牌与私钥块、身份字段和 `text` 键；重叠的命中整段打码，同类不同值编号占位；允许原地脱敏。
- 统一的退出码（正常 / 有问题要报告 / 工具没跑起来），输出原子写入、新文件遵循 umask，`--output` 不得覆盖任何输入文件（按文件身份比较）；时间戳只接受最多 6 位小数，JSON 拒绝溢出数值、不能精确往返的浮点数与重复键。
- 双轴失效分类：工程轴 14 个 E 码，临床轴五族，见 `docs/failure-taxonomy.md`。
- `leak-scan`：内置规则加外部禁用词表；扫描文件内容、文件名与目录名、符号链接目标；只有每个文件都被读过才算 clean，读不了的（二进制、非 UTF-8、过大、无权限、嵌套仓库、二进制 diff、解不了码的历史行）列在 `notScanned`；`--history` 分两遍扫描全部提交的信息与 diff（含重命名、复制与 BOM 文件），给出提交、文件与行号，拒绝浅克隆，git 以固定 C locale 运行；输出里的命中与路径一律打码；CI 每次推送做仓库自检。
- Mock clinic（`serve`）：CaseSpec 校验与目录检索（名称/同义词、用药推导字段）；会话引擎按脚本化患者应答、按 `delayMs` 释放检查结果、推导处方 `doseUnit`/`quantityUnit`/`quantity`、逐行接受或拒绝追加写入；服务端权威 trace（每次调用一个事件，提交时依次写 `chart_snapshot` → `case_submitted` → `run_completed`，重写整个文件原子落盘）；`/api/<action>` 工具 API 与 `/web/<action>` 简易网页共用同一会话引擎；`clinic_eval.adapter.HttpAdapter` 参考客户端与 `run_steps` 脚本化 agent；双接口等价单测（同一串步骤产出一致事件与快照）；HTTP 要求同源 `Content-Type: application/json` 与严格 JSON 解析，trace 路径排他创建并归一化，请求携带隐私内容时拒绝（`PRIVACY_REJECTED`），trace 只记契约字段，处方数量用有理数精确向上取整，写入失败回滚内存状态且不跳事件编号，存储失败统一返回 `STORAGE_ERROR`；trace 写入改用不跟随符号链接的同目录临时文件 + `os.replace`，核对目录与文件身份（被换文件即拒绝）；请求头带解析缺陷、重复 `Content-Type`、畸形 `Host`、绝对请求目标、超长 `Content-Length` 一律拒绝；会话时钟统一转 UTC，预算上限 86400 秒并按微秒向上取整；问诊必须含可见字符；关键词匹配支持驼峰与词尾变形并排除 `non-empty`；网页原样显示响应文本。
- Rubric DSL 与 `lint-rubric`：判据两条 0–3 严重度轴派生出 `weight` 与 `critical`（写了就必须一致，权重必须 ≥1）；8 种条件（`field_equals` / `field_contains` / `field_regex` / `list_includes` / `action_exists` / `action_absent` / `evidence_quote` / `llm_judge`）、`and` / `or` 嵌套条件组、状态/标志不重复与 `list_includes` 取值按快照类型/枚举校验；rubric 含隐私内容（含结构化 `Cookie` / `Set-Cookie` 字段与身份键）拒绝，格式合法的顶层 `hash` 不按自由文本扫描；语义内容规范 SHA-256 hash，冻结（`frozen: true` + `hash`）后内容不符即拒绝，评分前从规范内容重建 rubric 并绑定 `stored_hash`（篡改派生字段、正则或嵌套参数无效）；`lint-rubric` 检查结构、hash、病例 id 与 `rubricRef`、目录引用、`and` 路径内矛盾（含深层嵌套与 `or` 分支）、参考运行校验/提交/快照/逐条满足与条件树可达性（`possible` 区分软未知与永远无法满足），`--baseline` 校验历史版本不可变与 `version+1`，`--freeze` 写回前核对文件身份/摘要并原子写回，问题未清零或已被改动的冻结 rubric 拒绝写入；参考运行校验失败或 hash 不符时保留 problems 退出 1；报告消息先脱敏。
- `score`：只读 `chart_snapshot` 与提交前的服务端权威事件（`source` 缺席或 `"server"`；`agent` 等来源忽略）；`raw = metWeight / totalWeight`，`passed = raw >= 0.75 且无未满足 critical`，任一 critical 未满足时 `final = raw × 0.4` 且 `passed = false`，阈值用精确有理数比较；缺快照、快照不合法或 judge 不可判时结果为 `ungraded`（分数为 `null`、不记 0 分）；提交前第一个成功 `chart_snapshot` 固定为快照位置（坏快照不被后续补救），快照列表项按诊所归档类型校验；混合 `runId` 或畸形事件状态按工具错误拒绝；判据带 `possible`，证据与 `met` 一致；证据文本按全文上下文脱敏后截断（局部片段与敏感区间重叠时整段替换，标识与 rubric 参数同样脱敏），每条判据最多 50 条证据并标注截断；输出路径归一化、按目标加进程间锁、首次创建排他（硬链接）、覆盖前核对 inode 与 rubric hash，拒绝覆盖不同 rubric hash 或非评分结果的已有文件。
- 可选 LLM judge（默认关闭、不联网）：`SubprocessJudge` 用 stdin/stdout JSON 调用外部命令（不经 shell、请求 1 MiB / 目标文本 100,000 字符上限），stderr 丢弃、stdout 增量读取超过 64 KiB 立即终止、写线程确认请求完整送达、超时与线程回收有界且不关闭被阻塞线程持有的管道；肯定判定（`met: true`）必须给出逐字出现在目标字段里的非空 `quote`，否定判定可为空引用，空目标字段判为不满足且不调用 judge；任何 judge 异常或无效判定使结果为 `ungraded`（固定错误文本，不转发异常或输出）；缓存键为规范 JSON 数组的 SHA-256，条目只存判定、引用的 span 与 SHA-256 及 checksum（不存原文），缓存目录归一化并要求当前用户拥有、不可被组/其他用户写的真实目录，`dir_fd` + `O_NOFOLLOW`/`O_NONBLOCK` 安全读写与原子替换，拒绝非普通文件并保护输入/输出文件。
- `compare`：比较两份 `score` 结果（总体分数与逐条判据变化，`rubricHash` 或 `caseId` 不同时标注不可配对；同一 hash 下交叉核对 rubricId、版本、病例与判据定义；核对判据/证据/`possible`/总分自洽、快照绑定与 `ungraded` 关系）或两份 `analyze` 摘要（总体指标、失效码计数与逐病例指标 delta，核对 `schemaCompleteness` 与问诊/检查计数关系），输出 Markdown 表（单元格转义 `*`、反引号、`~`、词边界 `_`、链接方括号与竖线）；混合类型或坏文档按工具错误退出。
- 开发期静态检查（ruff，经 `uvx` 运行，不进运行依赖）。
