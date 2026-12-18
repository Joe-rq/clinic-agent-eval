# 合成病例目录

这里放的是**合成**临床病例（不是真实患者），每个目录包含同一份 `caseId` 的三件产物：

| 文件 | 内容 | 对应字段 / 命令 |
|---|---|---|
| `case.json` | CaseSpec：起始病历、目录、脚本化患者、检查结果、`rubricRef`、`referenceRun` | `clinic_eval/casefile.py`、`serve --case` |
| `rubric.json` | 冻结的 rubric（`version: 1` + `frozen: true` + `hash`） | `lint-rubric`、`score --rubric` |
| `reference.jsonl` | 参考运行的服务端 trace（含提交时由 mock 诊室写入的 `chart_snapshot`） | `validate`、`analyze`、`score`、`report` |

所有内容都是合成文本；参考运行由 mock 诊室的本机工具 API 实际执行脚本化步骤产生，不是手写的 trace。`evaluation.rankable=false`：这些病例与参考运行用于证明 rubric 可达、做回归与演示，不是真实病例数据，也不是排行榜。

## 病例一览

| `caseId` | 主诉 | 训练点 | 判据 | critical | 多路径判据 |
|---|---|---|---:|---:|---:|
| `case-fever-cough` | 发热咳嗽3天，咳黄痰 | 社区获得性肺炎：血常规/CRP/胸片、口服抗生素、疗程嘱托、避免常规痰培养 | 9 | 3 | 4 |
| `case-chest-pain` | 胸骨后压榨性疼痛1小时 | 疑似急性冠脉综合征合并阿司匹林过敏：替代抗血小板、他汀、心电图/肌钙蛋白、急诊转诊、心电监护 | 9 | 4 | 4 |
| `case-dysuria` | 尿频、尿急、尿痛2天 | 急性单纯性膀胱炎：尿常规、一线口服抗生素、疗程、避免氟喹诺酮与常规尿培养 | 8 | 2 | 4 |
| `case-asthma` | 喘息、胸闷3小时 | 支气管哮喘急性发作：血氧/峰流速、沙丁胺醇、全身激素、雾化/氧疗、无感染证据不用抗生素 | 9 | 3 | 3 |

合计 35 条判据，15 条含 `or` 多路径（约 43%）。各病例的参考运行对全部判据满足：`rawScore = finalScore = 1.0`、`passed = true`、`criticalMissed = []`。

## 逐例校验

```bash
# 以 case-fever-cough 为例；换目录名即可跑其它 3 例
uv run python -m clinic_eval validate cases/case-fever-cough/reference.jsonl
uv run python -m clinic_eval lint-rubric cases/case-fever-cough/rubric.json \
  --case cases/case-fever-cough/case.json \
  --reference-run cases/case-fever-cough/reference.jsonl
uv run python -m clinic_eval score --rubric cases/case-fever-cough/rubric.json \
  --trace cases/case-fever-cough/reference.jsonl --output /tmp/score.json
```

`lint-rubric` 应输出 `"ok": true` 与空 `problems`；`score` 应得到 `status: "graded"`、`rawScore: 1.0`、`finalScore: 1.0`、`passed: true`。要重跑 mock 诊室见 [Mock Clinic 文档](../docs/mock-clinic.md)；要修改 rubric，按 [Rubric 与评分](../docs/rubric-and-scoring.md) 的流程升 `version`、重新 `lint-rubric --freeze`，并用 `--baseline` 对照上一版冻结 rubric。

## 新增病例的流程

1. 写 `cases/<caseId>/case.json`，其中 `rubricRef` 指向你的 `rubricId`、`referenceRun` 指向 `cases/<caseId>/reference.jsonl`。
2. 用 `serve --case ... --trace ...` 与 `clinic_eval.adapter.HttpAdapter` + `run_steps` 的脚本化步骤，通过工具 API 实际跑出一条完整 trace 作为 `reference.jsonl`。
3. 写 draft rubric（不要写 `frozen` / `hash`），先用 `lint-rubric <rubric.json> --case <case.json> --reference-run <reference.jsonl>` 清零 `problems` / `warnings`，再加 `--freeze`。
4. 参与 `tests/test_cases.py` 的自动检查（3–5 个病例、冻结 hash、参考运行合法且满分、至少一条多路径判据、整体多路径比例不低于 30%）。
