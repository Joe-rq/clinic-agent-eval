# CLAUDE.md — clinic-agent-eval 的 Agent 上手页

本文件写给在本仓工作的 AI agent（Claude Code 等）：30 秒了解项目、改哪里、怎么验证。人类入口见 [README.md](README.md)，方法与契约见 [docs/](docs/)。配套任务工作流：[`.claude/skills/clinic-eval/SKILL.md`](.claude/skills/clinic-eval/SKILL.md)。

## 一句话

一个零第三方依赖（Python 3.10+ 标准库 + uv）的临床问诊 agent 评测 harness：mock 诊室写出**服务端权威 trace** 和提交时强制写入的 `chart_snapshot`；评分器只读终态快照与提交前权威事件，用**冻结的加权 rubric DSL** 打分（critical 门控），并提供 trace 校验/分析/报告/脱敏/leak-scan、rubric lint、可选 LLM judge 与 `compare`。

`evaluation.rankable=false`：仓内 4 个合成病例与参考运行只用于证明 rubric 可达、做回归与演示，不是真实病例数据，也不是排行榜。

## 数据怎么流

```text
cases/<caseId>/case.json ──serve（Session）──▶ trace.jsonl（服务端写；submit 时追加 chart_snapshot → case_submitted → run_completed）
                                                   │
validate ─▶ analyze ─▶ report.md                   ├─▶ score --rubric cases/<id>/rubric.json ─▶ score.json ─▶ compare
                                                   └─▶ 缺/坏 snapshot 或 judge 不可判 → ungraded（不记 0）
leak-scan 扫目录树 / 全历史
cases/run_reference.py <caseId> --output <新路径> 重放 reference_steps.json 生成参考 trace
```

## 目录地图

| 路径 | 职责 |
|---|---|
| `clinic_eval/schema.py`、`validate.py`、`analyze.py`、`report.py`、`redact.py`、`privacy.py`、`failures.py`、`leakscan.py` | trace 链：事件信封/工具词表/快照布局、校验、工程轴失效与审计（E09/E12/E13/E14）、复盘报告、隐私识别与脱敏、leak-scan（文件/目录名/符号链接/`--history`） |
| `clinic_eval/casefile.py`、`clinic.py`、`serve.py`、`adapter.py` | mock 诊室：CaseSpec 解析、`Session` 会话引擎、工具 API `/api/<action>` + 简易网页 `/web/<action>`（同一 `Session`）、`HttpAdapter` + `run_steps` |
| `clinic_eval/rubric.py`、`score.py`、`judge.py`、`lint_rubric.py`、`compare.py` | 评分：rubric DSL 与冻结 hash、确定性评分与证据、可选 `SubprocessJudge` + 缓存、`lint-rubric`（结构/矛盾/目录/参考运行/`--baseline`/`--freeze`）、`compare`（score 或 summary） |
| `clinic_eval/cli.py`、`__main__.py`、`common.py`、`__init__.py` | 子命令分发与共享工具；退出码 `0` 正常 / `1` 有发现 / `2` 工具错误 |
| `cases/<caseId>/` | `case.json`、冻结 `rubric.json`、`reference_steps.json`、`reference.jsonl`；说明见 [cases/README.md](cases/README.md) |
| `cases/run_reference.py` | 重放参考步骤（`--mode tools|web`，步进时钟；除 `durationMs` 外事件信封与提交 trace 一致；目标已存在时拒绝覆盖） |
| `docs/` | `method.md`（四项方法决定与闸门审查）、`rubric-and-scoring.md`、`mock-clinic.md`、`trace-schema.md`、`failure-taxonomy.md` |
| `tests/` | stdlib `unittest`；`tests/helpers.py` 提供 trace/rubric/case 构造器；`tests/test_cases.py` 校验病例、重放、统计表与 CLI 流水线；`tests/test_discrimination.py` 校验判别力负例与 README 判别力表 |
| `probes/` | 判别力负例：`fixtures/01..08-*.json`（8 类 20 个作弊/失效探针，含 `verdict` 与逐条 `expect`）、`run_probes.py`（经 `Session` + `score_events` 重放并输出 README 的两张判别力表；已知漏洞清单见 `docs/method.md` §4.3） |
| `.github/workflows/ci.yml` | ruff format/check + 单测（ubuntu/macos × 3.10/3.12/3.13）+ `leak-scan . --history` 自检 |

## 硬不变量（别弄坏）

1. **只允许合成数据**：不出现真实患者、真人姓名、平台名称/域名/轮次/成绩/选择器、真实病例；不出现邮箱、手机号、令牌/私钥、本机绝对路径、`text` 页转储键、HTML 整页标记；测试里的敏感形态字符串必须在运行时拼接。提交前跑 `leak-scan .`（发布/涉及历史时加 `--history`）。
2. **评终态不评自述**：评分只采用权威事件（无 `source` 或 `source: "server"`）与提交前第一个成功 `chart_snapshot`；`source: "agent"` 忽略；提交后事件不算；`chart_snapshot` 不在工具 API，只由服务端 `Session._submit` 写入；缺/坏快照或 judge 不可判为 `ungraded`（分数字段 `null`，不是 0）。
3. **frozen rubric 不可原地修改**：语义内容规范 SHA-256 写入 `hash`；改内容必须 `version + 1`、重新 `lint-rubric --freeze`，并用 `--baseline` 对上一版；评分结果绑定 `rubricHash`/`rubricVersion`/`snapshotHash`，旧结果不随新 rubric 变。
4. **critical 门控**：`passed = raw >= 0.75 且 criticalMissed 为空`；任一 critical 未满足 `final = raw × 0.4` 且 `passed = false`（阈值用精确有理数比较）。`critical`/`weight` 由 `clinicalImpact`/`taskCentrality` 派生，显式写出时必须与派生值相等。
5. **零第三方运行依赖、默认离线**：只用 Python 3.10+ 标准库；LLM judge 默认关闭，只在 `--judge-cmd` 时启动本地子进程（不经 shell；肯定判定必须有逐字引用）。
6. **双接口同一引擎**：`/api/` 与 `/web/` 都走 `Session.invoke`；保持 `tests/test_serve.py` 的双接口等价测试。
7. **写出与覆盖保护**：输出原子写、`--output` 不得覆盖输入文件、`score` 拒绝覆盖不同 rubric hash/版本/id/病例的旧结果、trace 路径排他创建且被换文件后拒绝写入、输出文本/路径按隐私规则脱敏。不要为了“方便”绕过这些检查。

## 验证三件套（每次改完都跑）

```bash
uvx ruff@0.17.7 format --check . && uvx ruff@0.17.7 check .   # 开发期 lint，不进运行依赖
uv run python -W error::ResourceWarning -m unittest discover -s tests
uv run python -m clinic_eval leak-scan .
```

- 单测用 stdlib `unittest`，串行；测试下所有 `tests/test_*.py`（含 `test_cases.py`）。
- 改到隐私/历史/发布相关内容时加跑 `uv run python -m clinic_eval leak-scan . --history`。
- CI 会跑 Python 3.10 / 3.12 / 3.13 的 ubuntu + macOS 与全历史 self-scan；本地通过不等 CI 通过，推送后查看 CI。

## 常见任务

### A. 跑通或演示

```bash
CASE=case-fever-cough
mkdir -p /tmp/clinic-demo
uv run python -m clinic_eval validate "cases/$CASE/reference.jsonl"
uv run python -m clinic_eval analyze  "cases/$CASE/reference.jsonl" --output "/tmp/clinic-demo/$CASE.summary.json"
uv run python -m clinic_eval report   "/tmp/clinic-demo/$CASE.summary.json" --output "/tmp/clinic-demo/$CASE.retrospective.md"
uv run python -m clinic_eval score --rubric "cases/$CASE/rubric.json" --trace "cases/$CASE/reference.jsonl" --output "/tmp/clinic-demo/$CASE.score.json"
uv run python -m clinic_eval lint-rubric "cases/$CASE/rubric.json" --case "cases/$CASE/case.json" --reference-run "cases/$CASE/reference.jsonl"
uv run python cases/run_reference.py "$CASE" --output "/tmp/clinic-demo/$CASE.replayed.jsonl"
```

`serve` 的 `--trace` 目标必须不存在；换病例时换 `CASE`（输出按病例名区分）。

### B. 新增或修改合成病例

1. 写 `cases/<caseId>/case.json`：`rubricRef` 指向 `rubricId`、`referenceRun` 指向 `cases/<caseId>/reference.jsonl`；`catalog.tests` 与 `results` 必须一一覆盖；`patientScript` 的 `topic` 会被 rubric 用来验证真的问到了关键问题；内容不能命中隐私规则（CaseSpec 加载时会检查）。
2. 写 `reference_steps.json`（`[{"method": "...", "arguments": {...}}]`，方法名来自 `ADAPTER_METHODS`），跑出参考 trace；`run_reference.py` 目标已存在会拒绝，先输出到临时路径再替换。
3. 写 draft `rubric.json`（不带 `frozen`/`hash`）→ `lint-rubric <rubric.json> --case <case.json> --reference-run <reference.jsonl>` 清零 `problems`/`warnings` → 加 `--freeze` 写回 `frozen: true` 与 `hash`。
4. 同步 `cases/README.md` 统计表与总计行（`tests/test_cases.py` 逐格核对）；跑三件套。

修改已冻结 rubric：`version + 1` → 删旧 `frozen`/`hash`（或确保内容变化）→ 重写/重冻结 → 用上一版冻结 rubric 作为 `--baseline` 验证历史；旧的 `score` 结果保留旧 hash。改了 rubric 或 `docs/method.md` 的判别力口径后，跑 `uv run python probes/run_probes.py` 并同步更新 `probes/fixtures/*.json` 的 `expect` 与 `verdict`、README 判别力表、Known limitations 清单与「8 类 20 个」计数（`tests/test_discrimination.py` 会核对）。

### C. 修改评分 / lint / compare / trace 代码

- 先读对应测试与 [docs/rubric-and-scoring.md](docs/rubric-and-scoring.md)、[docs/trace-schema.md](docs/trace-schema.md)、[docs/method.md](docs/method.md)。
- 修 bug 先写复现测试再修；加功能先定义完成标准；保持 `check_score_result` / `check_summary` 的结构与关系校验、8 种条件证据形状、`possible` 三值逻辑、输出锁/身份与摘要复核不被削弱。
- 改字段或行为时同步文档与 CHANGELOG；文档里的字段名必须与代码输出一致。

### D. 文档或 agent 引导

- `CLAUDE.md`、`.claude/skills/`、README、`docs/`、`CHANGELOG.md` 都随仓公开；不写平台/真实病例/私有路径/邮箱等。
- 统计数字（判据数、critical、多路径比例）以 `cases/README.md` 和测试为准。

## 常见坑（写 rubric 与读 trace 时最容易错）

- `field_contains` / `evidence_quote`：区分大小写的子串匹配，不解析否定句；`initialChart` 预填字段单独当证据等于恒真。
- `action_exists`：默认只数 `status` 为 `success`/`partial`；`input`/`output` 过滤是 `json_contains` 语义（对象子集、列表成员匹配，标量严格比较——`"2"` 与 `2` 不相等）。
- `action_absent`：`output.accepted` 只匹配已收下的行；被拒绝行在 `output.rejected` 里只有 `index`/`reason`，没有条目名；要禁止尝试必须用 `input` 模式（`tests_ordered.names` / `prescriptions_issued.rows`）并覆盖 catalog id 与同义词，写全四种 `status`。
- 处方判据：`list_includes` 对 `route`/`dose`/`frequency`/`days` 精确匹配；mock 诊所接受并原样归档数字字符串 `dose`、带空白的 `frequency`、其它 `route` 措辞，这些等价写法不会匹配规范值（Known limitation，见 `cases/README.md` 与 `docs/method.md`）。
- `results_read`：没开检查就调用会得到 `status: "ready"` + 空结果；判据要要求 `results` 含具体检查名，或依赖 `list_includes tests` 的 `status: "resulted"`。
- `c-dx` 不要写 `certainty: confirmed OR possible` 这种恒真分支；多路径要是真实替代方案/措辞，且不要被同一组里的更宽分支包含。
- `analyze` 摘要的 `failures[]` 字段是 `{ts, failureId, tool, source, reason}`（不是 `code`/`evidence`）；`report` 只输出工程轴；临床轴看 `score` 的 `criteria[]`；`compare` 只比较同类文档、不检查 `judgeVersion`、评分表不含 `category` 列。
- trace JSON 拒绝重复键、`NaN`/`Infinity`、溢出或不能往返的浮点；时间戳 RFC 3339 且最多 6 位小数、单调不减。

## 建议阅读顺序

1. 本文件
2. [docs/method.md](docs/method.md)（四个方法决定与闸门漏洞审查）
3. 按任务选读：[docs/rubric-and-scoring.md](docs/rubric-and-scoring.md) / [docs/mock-clinic.md](docs/mock-clinic.md) / [docs/trace-schema.md](docs/trace-schema.md) / [docs/failure-taxonomy.md](docs/failure-taxonomy.md)
4. [cases/README.md](cases/README.md) 与对应 `cases/<caseId>/rubric.json`、`tests/test_cases.py`
5. `probes/`（判别力负例 fixture/runner）、README「判别力证据」与 [docs/method.md](docs/method.md) §4.3（已知漏洞）

## 对外与发布

v0.1.0 起功能冻结：只接受 bug 修复与判别力证据补充，不扩展 DSL、病例或平台功能。本仓库是公开作品集；`evaluation.rankable=false`、合成数据声明与「不是真实诊疗/不是排行榜」边界不要改掉。不要把任何私有评估数据、禁用词表或旧身份信息带进来；改为 public/private、自动合并 PR 或改写历史前，先得到用户明确指令。
