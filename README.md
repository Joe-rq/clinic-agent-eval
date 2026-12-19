# clinic-agent-eval

**English summary:** A self-contained evaluation harness for clinical consultation agents. Server-authoritative traces with a mandatory final chart snapshot; a trace validator/analyzer/reporter/redactor and leak scanner; a mock clinic (tool API plus a simple web page driven by one session engine); a frozen weighted rubric DSL with a deterministic grader (critical-criterion gating, three-valued optional LLM judge with verbatim-quote checks and caching); a rubric linter/reference-run checker and a score/summary comparator; four synthetic cases with frozen rubrics and reference runs; a two-axis failure taxonomy and methodology notes. Standard library only (Python 3.10+), no network by default. `evaluation.rankable=false`: it is a method demo and regression harness, not a leaderboard.

## 是什么 / 不是什么

| 是 | 不是 |
|---|---|
| 本地、零第三方依赖的临床问诊 agent 评测 harness（Python 3.10+ 标准库 + uv） | 真实患者诊疗系统或面向真人的医疗建议工具 |
| 服务端权威 trace、提交时强制写入 `chart_snapshot`，评分只读病历终态与提交前权威事件 | 只按 agent 自述打分的评分器 |
| 同一会话引擎驱动的工具 API 与简易本地网页（`/api/` 与 `/web/`） | 真实竞赛站点的适配器或浏览器自动化套件 |
| 冻结的加权 rubric DSL（critical 门控、AND/OR 多路径、可选逐字引用 LLM judge）、`lint-rubric`、`compare` | 排行榜、多模型大规模评测或通用 LLM judge 平台 |
| 4 个合成病例（含冻结 rubric 与参考运行）、双轴失效分类与评测方法文档 | 真实病例、真实成绩、平台数据或任何来源平台的名称/域名/轮次 |

`evaluation.rankable=false`：仓内合成病例与参考运行用于证明 rubric 可达、做回归与演示，不是真实病例数据，也不是排行榜成绩。所有病例均为合成文本，不含真人身份信息。

## 5 分钟 Quickstart

需要 Python 3.10+ 与 [uv](https://docs.astral.sh/uv/)，没有第三方运行依赖，默认不联网。

```bash
# 0. 进入仓库目录（git clone <repo-url> clinic-agent-eval && cd clinic-agent-eval）
CASE=case-fever-cough
mkdir -p /tmp/clinic-demo

# 1. 校验 + 分析 + 生成复盘（trace 为内置参考运行）
uv run python -m clinic_eval validate "cases/$CASE/reference.jsonl"
uv run python -m clinic_eval analyze  "cases/$CASE/reference.jsonl" \
  --output "/tmp/clinic-demo/$CASE.summary.json"
uv run python -m clinic_eval report   "/tmp/clinic-demo/$CASE.summary.json" \
  --output "/tmp/clinic-demo/$CASE.retrospective.md"

# 2. 用冻结 rubric 评分（应输出 passed: true、finalScore: 1.0）
uv run python -m clinic_eval score --rubric "cases/$CASE/rubric.json" \
  --trace "cases/$CASE/reference.jsonl" --output "/tmp/clinic-demo/$CASE.score.json"

# 3. 复核 rubric：结构 / 矛盾 / 目录引用 / 参考运行可达
uv run python -m clinic_eval lint-rubric "cases/$CASE/rubric.json" \
  --case "cases/$CASE/case.json" \
  --reference-run "cases/$CASE/reference.jsonl"

# 4. 单测与仓库自检
uv run python -m unittest discover -s tests
uv run python -m clinic_eval leak-scan .
```

跑完得到 `/tmp/clinic-demo/$CASE.retrospective.md`（工程轴复盘）与 `/tmp/clinic-demo/$CASE.score.json`（逐条判据、权重、证据与 `finalScore`）。其它 3 个病例把 `CASE=case-fever-cough` 换成 `cases/README.md` 里的目录名重新执行即可；输出按病例名区分，不会互相覆盖。同一病例重跑前先清空 `/tmp/clinic-demo` 或换输出名，因为 `score` 不会覆盖与本 rubric 版本/病例不符的旧结果。

要看 mock 诊室，另开终端启动并按打印出的 URL 访问（`/api/<action>` 为 JSON 工具 API，`/web/<action>` 为简易网页调用的同一动作集）：

```bash
uv run python -m clinic_eval serve --case cases/case-fever-cough/case.json --trace /tmp/clinic-demo/trace.jsonl
```

`--trace` 指向的文件必须不存在（重复演示请换一个文件名或先删除旧文件）。要重放参考步骤另写一条新 trace：

```bash
uv run python cases/run_reference.py case-fever-cough --output /tmp/clinic-demo/case-fever-cough.replayed.jsonl
```

（换病例时同时换 `--output` 的文件名。）

退出码分三种：`0` 正常；`1` 命令跑完了，但有东西要报告（校验有错、lint 有问题、扫描有命中）；`2` 工具自己没跑起来（输入读不了、参数不对、结果文件不允许覆盖）。读不了的输入不会被算成「没问题」。

## 内置合成病例

| `caseId` | 主诉 | critical 判据 |
|---|---|---|
| `case-fever-cough` | 发热咳嗽3天，咳黄痰 | 胸片结果、社区获得性肺炎诊断、覆盖抗生素（3 条） |
| `case-chest-pain` | 胸骨后压榨性疼痛1小时 | 读病历并确认过敏史、未尝试或开具阿司匹林、替代抗血小板、ACS 诊断、急诊转诊（5 条） |
| `case-dysuria` | 尿频、尿急、尿痛2天 | 读病历并确认妊娠、急性膀胱炎诊断、一线口服抗生素（3 条） |
| `case-asthma` | 喘息、胸闷3小时 | 哮喘急性发作诊断、沙丁胺醇、全身激素（3 条） |

每个病例目录（`cases/<caseId>/`）含 `case.json`、冻结的 `rubric.json`（`version: 1`、`frozen: true`、`hash`）、`reference_steps.json` 与 `reference.jsonl`（由 mock 诊室工具 API 实际运行脚本化步骤产生，可用 `cases/run_reference.py` 重放）。逐例说明、判据统计与新增病例流程见 [cases/README.md](cases/README.md)。

## 命令一览

```bash
uv run python -m clinic_eval validate  <trace.jsonl>                                # 校验 trace
uv run python -m clinic_eval analyze   <trace.jsonl> [--metadata run.json] [--output summary.json]
uv run python -m clinic_eval report    <summary.json> --output report.md [--baseline <baseline.json>]
uv run python -m clinic_eval redact    <trace.jsonl> --output redacted.jsonl
uv run python -m clinic_eval leak-scan . [--denylist <file>] [--exclude <dir>] [--history]
uv run python -m clinic_eval serve --case <case.json> --trace <trace.jsonl> [--run-id ...] [--budget-seconds ...]
uv run python -m clinic_eval score --rubric <rubric.json> --trace <trace.jsonl> [--output score.json] [--judge-cmd ...]
uv run python -m clinic_eval lint-rubric <rubric.json> [--case <case.json>] [--reference-run <trace.jsonl>] [--baseline <old.json>] [--freeze]
uv run python -m clinic_eval compare <baseline.json> <current.json> [--output delta.md]
uv run python -m unittest discover -s tests -v                  # 单测
```

## 发布前自检

`leak-scan` 用内置规则（邮箱、手机号、令牌、私钥头、个人家目录路径）加一份外部禁用词表扫描目录树：文件内容、文件名与目录名、符号链接的目标文本；JSON 中键为 `hash` 且值为 64 位小写十六进制的机器摘要不按内置自由文本规则扫描（外部禁用词表仍可命中）；结构化的 Cookie / Set-Cookie 字段（含对象、嵌套数组、header 键值对）直接产生固定摘要的 token 命中，已脱敏占位符不算凭据，JSON 解码命中的摘要统一用固定占位符；历史扫描对 JSON/JSONL 内容同样做结构化扫描（必要时读取对应提交的完整文件）。`--history` 再把每个提交的信息与 diff 扫一遍，包括后来删掉的文件和行；命中会给出提交、文件与行号。浅克隆的历史不完整，直接被拒绝（退出码 2），不会报 clean。

只有每个文件都被当作文本读过，结果才算 clean。二进制文件、非 UTF-8 编码、超过 2 MB、读不了、嵌套的仓库、历史里的二进制 diff 与解不了码的行，都列在 `notScanned` 里并让结果变脏：图片或 PDF 里有没有东西，工具读不了，要人来看。输出里的命中内容与路径一律打码（包括 `notScanned` 里的文件名和 `root`），可以贴进 CI 日志。

禁用词表一行一条：`#` 开头是注释，`re:` 开头是正则，其余是不分大小写的字面量。它写的就是不能公开的词，所以要放在要发布的目录之外。

不在扫描范围内：`.git` 目录本身（交给 `--history`）、依赖与缓存目录（`.venv`、`node_modules`、`build`、`dist` 等）、**提交的作者与提交者身份**（`--history` 扫提交信息与 diff，不读 git author/committer 元数据）。因此发布前要人工核对提交身份配置，确保历史提交的作者/提交者不是个人邮箱或账号标识，再对照私有禁用词表跑一次 `leak-scan . --history --denylist <文件>`。

## 文档

- [Agent 上手：CLAUDE.md](CLAUDE.md)（项目技能：[`.claude/skills/clinic-eval/SKILL.md`](.claude/skills/clinic-eval/SKILL.md)）
- [评测方法：终态、双轴、配对与闸门](docs/method.md)
- [Trace Schema v1](docs/trace-schema.md)
- [Mock Clinic（合成病例会话引擎）](docs/mock-clinic.md)
- [Rubric 与评分（lint-rubric / score / compare）](docs/rubric-and-scoring.md)
- [双轴失效分类](docs/failure-taxonomy.md)
- [合成病例目录](cases/README.md)
