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
- 开发期静态检查（ruff，经 `uvx` 运行，不进运行依赖）。
