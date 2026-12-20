---
name: clinic-eval
description: Onboarding and task workflow for the clinic-agent-eval repository. Use when working in this repo (new to the codebase, running quickstart or verification, adding or editing a synthetic case or frozen rubric, changing score/lint/compare/trace code, or doing pre-publish leak-scan). Triggers: clinic-agent-eval, clinic_eval, 合成病例, 冻结 rubric, reference run, leak-scan, 评测 harness.
---

# clinic-agent-eval 工作流

在本仓开工前先用这个流程定位：读什么、改哪里、怎么验证。详细不变量与坑见仓库根 `CLAUDE.md`，方法与契约见 `docs/`。

## 1. 30 秒定位

1. 读 `CLAUDE.md`（硬不变量、验证三件套、常见坑）。
2. 读 `docs/method.md`（评终态不评自述 / 双轴 / 配对协议 / 闸门漏洞审查）。
3. 按任务查表：

| 任务 | 先读 | 改动位置 | 验证 |
|---|---|---|---|
| 跑通/演示 | `README.md`、`cases/README.md` | 不改代码 | quickstart + `run_reference.py` |
| 新增/修改病例或 rubric | `cases/README.md`、`docs/mock-clinic.md`、`docs/rubric-and-scoring.md`、`docs/method.md` §4.3 | `cases/<caseId>/*`；同步 `cases/README.md` 统计表、`probes/fixtures/*.json` 的 `expect` 与 README 判别力表 | `lint-rubric --case --reference-run`、`run_reference.py` 重放、`test_cases.py`、`uv run python probes/run_probes.py`、`test_discrimination.py` |
| 改判别力负例 / 已知漏洞 | README「判别力证据」、`docs/method.md` §4.3 | `probes/`、`tests/test_discrimination.py`、README 判别力表、`docs/method.md` §4.3 | `uv run python probes/run_probes.py`、`test_discrimination.py`、`leak-scan .` |
| 改 trace/校验/分析/报告/脱敏/leak-scan | `docs/trace-schema.md`、`docs/failure-taxonomy.md` | `clinic_eval/{schema,validate,analyze,report,redact,privacy,failures,leakscan}.py` | 对应 `tests/test_*.py` + 全量单测 + `leak-scan . --history` |
| 改评分/lint/compare/judge | `docs/rubric-and-scoring.md`、`docs/method.md` | `clinic_eval/{rubric,score,judge,lint_rubric,compare}.py` | 对应 `tests/test_*.py` + `test_cases.py` |
| 改 mock 诊室/接口 | `docs/mock-clinic.md` | `clinic_eval/{casefile,clinic,serve,adapter}.py` | `tests/test_clinic.py`、`tests/test_serve.py`（双接口等价） |
| 文档/agent 引导 | `CLAUDE.md`、`docs/` | 对应 md + `CHANGELOG.md` | `leak-scan .` + 字段与代码核对 |

## 2. 改之前

- 确认不变量：只用合成数据；评分只读权威 trace + `chart_snapshot`（缺快照 `ungraded` 不记 0）；frozen rubric 不可原地改（`version + 1`）；critical 未满足 `final = raw × 0.4` 且 `passed = false`；零第三方运行依赖、默认离线；工具 API 与网页共用 `Session`；不绕过输出锁/覆盖保护/脱敏。
- 找到对应测试；修 bug 先写能复现的测试，再加功能先明确完成标准。
- 冻结 rubric 任何内容改动都会改变 hash：改后重新 `lint-rubric --freeze`，必要时用 `--baseline` 对上一版。

## 3. 改之后（三件套）

```bash
uvx ruff@0.17.7 format --check . && uvx ruff@0.17.7 check .
uv run python -W error::ResourceWarning -m unittest discover -s tests
uv run python -m clinic_eval leak-scan .
```

- 涉及隐私/历史/发布再加 `uv run python -m clinic_eval leak-scan . --history`。
- 病例/rubric 改动跑 `uv run python -m clinic_eval lint-rubric cases/<id>/rubric.json --case cases/<id>/case.json --reference-run cases/<id>/reference.jsonl` 与 `uv run python cases/run_reference.py <id> --output <新路径>`。
- 改了文档/病例统计要同步 `cases/README.md`、README、CHANGELOG；`tests/test_cases.py` 会逐格核对统计表。改 rubric 后跑 `uv run python probes/run_probes.py` 并同步 `probes/fixtures/*.json` 的 `expect` 与 `verdict`、README 判别力表与 Known limitations 清单（`tests/test_discrimination.py` 核对）。

## 4. 不要做

- 不引入运行期第三方依赖或联网调用（LLM judge 只在 `--judge-cmd` 时运行）。
- 不加入真实患者、平台名称/域名/轮次/成绩、真实病例、邮箱/手机号/令牌/私有路径；不把 `text` 键、HTML 整页、身份键写进 trace/rubric。
- 不原地修改 frozen rubric，不手写不一致的 `weight`/`critical`，不写恒真 OR 凑多路径。
- 不削弱 `privacy`/`leakscan`/`score` 的校验、脱敏、输出锁与覆盖保护。
- 不在没有用户明确指令时改仓库可见性、自动合并 PR 或改写历史。
