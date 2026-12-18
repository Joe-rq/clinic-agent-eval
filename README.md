# clinic-agent-eval

**English summary:** A self-contained evaluation harness for clinical consultation agents (in progress). Shipped so far: server-authoritative traces with a mandatory final chart snapshot, a trace validator/analyzer/reporter/redactor and leak scanner, a mock clinic (tool API plus a simple web page driven by one session engine), and a frozen weighted rubric DSL with a deterministic grader (critical-criterion gating, three-valued optional LLM judge with verbatim-quote checks and caching), a rubric linter/reference-run checker and a score/summary comparator. Reproducible synthetic cases arrive in a later part; the two-axis failure taxonomy is defined in the docs, with the harness axis implemented. Standard library only. `evaluation.rankable=false`: it is a method demo and regression harness, not a leaderboard.

---

> 状态：建设中。trace 工具链、mock 诊室与 rubric 评分器已到位；合成病例与最终 README 在后续 PR 补齐。

## 现在可以运行

```bash
uv run python -m clinic_eval validate  <trace.jsonl>                                # 校验 trace
uv run python -m clinic_eval analyze   <trace.jsonl> [--metadata run.json]          # 逐病例摘要，写到 <trace>.summary.json
uv run python -m clinic_eval report    <summary.json> --output report.md [--baseline <baseline.json>]
uv run python -m clinic_eval redact    <trace.jsonl> --output redacted.jsonl
uv run python -m clinic_eval leak-scan . [--denylist <file>] [--exclude <dir>] [--history]
uv run python -m clinic_eval serve --case <case.json> --trace <trace.jsonl> [--run-id ...] [--budget-seconds ...]
uv run python -m clinic_eval score --rubric <rubric.json> --trace <trace.jsonl> [--output score.json] [--judge-cmd ...]
uv run python -m clinic_eval lint-rubric <rubric.json> [--case <case.json>] [--reference-run <trace.jsonl>] [--baseline <old.json>] [--freeze]
uv run python -m clinic_eval compare <baseline.json> <current.json> [--output delta.md]
uv run python -m unittest discover -s tests -v                  # 单测
```

需要 Python 3.10+ 与 [uv](https://docs.astral.sh/uv/)，没有第三方运行依赖，也不联网。

退出码分三种：`0` 正常；`1` 命令跑完了，但有东西要报告（校验有错、扫描有命中）；`2` 工具自己没跑起来（输入读不了、参数不对）。读不了的输入不会被算成「没问题」。

## 发布前自检

`leak-scan` 用内置规则（邮箱、手机号、令牌、私钥头、个人家目录路径）加一份外部禁用词表扫描目录树：文件内容、文件名与目录名、符号链接的目标文本；JSON 中键为 `hash` 且值为 64 位小写十六进制的机器摘要不按内置自由文本规则扫描（外部禁用词表仍可命中）；结构化的 Cookie / Set-Cookie 字段（含对象、嵌套数组、header 键值对）直接产生固定摘要的 token 命中，已脱敏占位符不算凭据，JSON 解码命中的摘要统一用固定占位符；历史扫描对 JSON/JSONL 内容同样做结构化扫描（必要时读取对应提交的完整文件）。`--history` 再把每个提交的信息与 diff 扫一遍，包括后来删掉的文件和行；命中会给出提交、文件与行号。浅克隆的历史不完整，直接被拒绝（退出码 2），不会报 clean。

只有每个文件都被当作文本读过，结果才算 clean。二进制文件、非 UTF-8 编码、超过 2 MB、读不了、嵌套的仓库、历史里的二进制 diff 与解不了码的行，都列在 `notScanned` 里并让结果变脏：图片或 PDF 里有没有东西，工具读不了，要人来看。输出里的命中内容与路径一律打码（包括 `notScanned` 里的文件名和 `root`），可以贴进 CI 日志。

禁用词表一行一条：`#` 开头是注释，`re:` 开头是正则，其余是不分大小写的字面量。它写的就是不能公开的词，所以要放在要发布的目录之外。

不在扫描范围内：`.git` 目录本身（交给 `--history`）、依赖与缓存目录（`.venv`、`node_modules`、`build`、`dist` 等）、提交的作者与提交者身份。

## 文档

- [Trace Schema v1](docs/trace-schema.md)
- [Mock Clinic（合成病例会话引擎）](docs/mock-clinic.md)
- [Rubric 与评分（lint-rubric / score / compare）](docs/rubric-and-scoring.md)
- [双轴失效分类](docs/failure-taxonomy.md)
