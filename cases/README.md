# 合成病例目录

这里放的是**合成**临床病例（不是真实患者），每个目录包含同一份 `caseId` 的四份文件：

| 文件 | 内容 | 对应字段 / 命令 |
|---|---|---|
| `case.json` | CaseSpec：起始病历、目录、脚本化患者、检查结果、`rubricRef`、`referenceRun` | `clinic_eval/casefile.py`、`serve --case` |
| `rubric.json` | 冻结的 rubric（`version: 1` + `frozen: true` + `hash`） | `lint-rubric`、`score --rubric` |
| `reference_steps.json` | 参考运行的脚本化步骤（`HttpAdapter` 方法名 + 参数） | `cases/run_reference.py`、`tests/test_cases.py` |
| `reference.jsonl` | 参考运行的服务端 trace（含提交时由 mock 诊室写入的 `chart_snapshot`） | `validate`、`analyze`、`score`、`report` |

所有内容都是合成文本；参考运行由 mock 诊室的本机工具 API 实际执行 `reference_steps.json` 产生，不是手写的 trace。`cases/run_reference.py <caseId> --output <新路径>` 会重放这些步骤（`--mode tools` 或 `web`，步进时钟保证除 `durationMs` 外事件信封一致），测试也会重放并与提交的 `reference.jsonl` 逐事件比对。`evaluation.rankable=false`：这些病例与参考运行用于证明 rubric 可达、做回归与演示，不是真实病例数据，也不是排行榜。

## 病例一览

| `caseId` | 主诉 | 训练点 | 判据 | critical | 多路径判据 |
|---|---|---|---:|---:|---:|
| `case-fever-cough` | 发热咳嗽3天，咳黄痰 | 社区获得性肺炎：读病历/针对性问诊、血常规/CRP/胸片结果、口服抗生素（含剂量疗程）、嘱托、避免常规痰培养 | 9 | 3 | 3 |
| `case-chest-pain` | 胸骨后压榨性疼痛1小时 | 疑似急性冠脉综合征合并阿司匹林过敏：读病历并确认过敏史、替代抗血小板（含剂量疗程）、他汀、心电图/肌钙蛋白、急诊转诊、心电监护 | 10 | 5 | 3 |
| `case-dysuria` | 尿频、尿急、尿痛2天 | 急性单纯性膀胱炎：尿常规结果、读病历并确认妊娠状态、一线口服抗生素（含剂量疗程）、避免氟喹诺酮与常规尿培养、嘱托与就医提示 | 8 | 3 | 2 |
| `case-asthma` | 喘息、胸闷3小时 | 支气管哮喘急性发作：读病历并询问诱因、血氧/峰流速、沙丁胺醇与全身激素（含剂量疗程）、雾化/氧疗、无感染证据不用抗生素 | 10 | 3 | 1 |

合计 37 条判据、14 条 critical、9 条含 `or` 多路径（约 24.3%）。各病例的参考运行对全部判据满足：`rawScore = finalScore = 1.0`、`passed = true`、`criticalMissed = []`。

多路径只算真实的替代方案或措辞分支（如两种一线抗生素及其给药方案、复诊/就医措辞），不含恒真枚举（例如把合法枚举值全部写进 `or`）；诊断判据直接匹配 `diagnosis[].name`。写判据时的几个口径：critical 药物判据连同完整给药方案（`route` / `dose` / `frequency` / `days`）一起匹配，不只匹配药名，也不把剂量拆到非 critical 判据上；疗程类 `or` 分支是枚举的可用方案白名单，不是任意临床可接受范围。问诊类判据匹配脚本化患者返回的 `output.topic`（如 `allergy`、`pregnancy`、`trigger`），避免任意一句话通过；约束类 `action_absent` 同时匹配 `input`（尝试）与 `output.accepted`（实际归档），并写全四种 `status`，其中 `input` 分支同时覆盖 catalog id 与同义词（`阿司匹林`、`阿奇霉素` 等）；嘱托类判据要同时包含警示症状与「复诊 / 就医 / 急诊」等指示。

**已知边界（处方规范写法）**：rubric 的 `list_includes` 对处方字段做精确匹配，参考运行与期望方案统一使用规范写法（`route: "口服"`、数字 `dose`、无空白 `frequency: "每日N次"`、整数 `days`）。mock 诊所本身也接受会归档为等价但字面不同的写法（如 `dose: "2"`、`frequency: "每日 3 次"`、`route: "口服给药"`）；这些写法不会被 rubric 当作规范方案，可能被判不满足，属于已知边界（DSL 不做字段规范化）。病例口径上，发热例的 `initialChart.allergy` 已写明过敏史，读病历即可核对，因此过敏相关问诊放在非 critical 的 `c-interview` 三选一分支里；胸痛/尿痛分别用 critical 判据要求确认过敏与妊娠。

## 逐例校验

```bash
# 以 case-fever-cough 为例；换 CASE 即可跑其它 3 例（输出按病例名区分）
CASE=case-fever-cough
uv run python -m clinic_eval validate "cases/$CASE/reference.jsonl"
uv run python -m clinic_eval lint-rubric "cases/$CASE/rubric.json" \
  --case "cases/$CASE/case.json" \
  --reference-run "cases/$CASE/reference.jsonl"
uv run python -m clinic_eval score --rubric "cases/$CASE/rubric.json" \
  --trace "cases/$CASE/reference.jsonl" --output "/tmp/$CASE.score.json"
# 重放参考步骤，另写一条新 trace（目标文件必须不存在）
uv run python cases/run_reference.py "$CASE" --output "/tmp/$CASE.replay.jsonl"
```

`lint-rubric` 应输出 `"ok": true` 与空 `problems`；`score` 应得到 `status: "graded"`、`rawScore: 1.0`、`finalScore: 1.0`、`passed: true`。要重跑 mock 诊室见 [Mock Clinic 文档](../docs/mock-clinic.md)；要修改 rubric，按 [Rubric 与评分](../docs/rubric-and-scoring.md) 的流程升 `version`、重新 `lint-rubric --freeze`，并用 `--baseline` 对照上一版冻结 rubric。改了 rubric 后同时跑 `uv run python probes/run_probes.py` 并同步 `probes/fixtures/*.json` 的 `expect` 与 `verdict`、README 判别力表与 Known limitations 清单（`tests/test_discrimination.py` 会核对）。

说明：胸痛与哮喘按急症处理，只要求检查终态为 `resulted`（`list_includes`），不单独要求 `results_read` 判据（「先救治后看结果」）；发热与尿痛另有取回具体检查结果的判据。

## 新增病例的流程

1. 写 `cases/<caseId>/case.json`，其中 `rubricRef` 指向你的 `rubricId`、`referenceRun` 指向 `cases/<caseId>/reference.jsonl`。
2. 写 `reference_steps.json`（`[{"method": "...", "arguments": {...}}, ...]`），用 `cases/run_reference.py <caseId> --output ...` 通过工具 API 实际跑出完整 trace 作为 `reference.jsonl`。
3. 写 draft rubric（不要写 `frozen` / `hash`），先用 `lint-rubric <rubric.json> --case <case.json> --reference-run <reference.jsonl>` 清零 `problems` / `warnings`，再加 `--freeze`。
4. 参与 `tests/test_cases.py` 的自动检查（3–5 个病例、冻结 hash、参考运行重放一致且满分、至少一条多路径判据、整体多路径比例不低于 20%、`cases/README.md` 统计表与 rubric 一致）。
