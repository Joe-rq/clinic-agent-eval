# Changelog

本文件记录对外可见的改动，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

## [Unreleased]

### Added

- Trace schema v1 与 `validate`：信封完整性、隐私检查、病例结构规则（提交前必须有 `chart_snapshot`）。
- `analyze`：逐病例时间线、病历终态、长间隔、工程轴失效分类，以及三项审计（E09 / E12 / E13）。
- `report`：由摘要生成 Markdown 复盘，可与基线对比。
- `redact`：去除联系方式、令牌、身份字段与整页文本。
- 双轴失效分类：工程轴 14 个 E 码，临床轴五族，见 `docs/failure-taxonomy.md`。
- `leak-scan`：内置规则加外部禁用词表，可选扫描 git 历史；CI 每次推送做仓库自检。
