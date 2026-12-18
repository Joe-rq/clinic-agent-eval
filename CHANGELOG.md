# Changelog

本文件记录对外可见的改动，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

## [Unreleased]

### Added

- Trace schema v1 与 `validate`：信封完整性、隐私检查（值与键）、病历快照取值校验、病例结构规则（提交前必须有 `chart_snapshot`，失败的提交不算提交）。
- `analyze`：逐病例时间线、病历终态、长间隔、工程轴失效分类，以及四项病例级审计（E09 / E12 / E13 / E14，每个码每个病例最多记一次）；`--metadata` 把运行配置绑进摘要。
- `report`：由摘要生成 Markdown 复盘，可与基线对比。
- `redact`：去除联系方式、令牌与私钥块、身份字段和 `text` 键；允许原地脱敏。
- 统一的退出码（正常 / 有问题要报告 / 工具没跑起来），输出原子写入，`--output` 不得覆盖输入。
- 双轴失效分类：工程轴 14 个 E 码，临床轴五族，见 `docs/failure-taxonomy.md`。
- `leak-scan`：内置规则加外部禁用词表；只有每个文件都被读过才算 clean，读不了的（二进制、非 UTF-8、过大、无权限、嵌套仓库、二进制 diff）列在 `notScanned`；`--history` 扫描全部提交的信息与 diff；CI 每次推送做仓库自检。
- 开发期静态检查（ruff，经 `uvx` 运行，不进运行依赖）。
