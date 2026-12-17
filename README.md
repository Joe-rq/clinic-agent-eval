# clinic-agent-eval

**English summary:** A self-contained, rubric-graded evaluation harness for clinical consultation agents. It ships a mock clinic (tool API and a simple web page driven by one session engine), server-authoritative traces with a mandatory final chart snapshot, a weighted rubric format with critical-criterion gating, a two-axis failure taxonomy (harness + clinical), and reproducible synthetic cases. Standard library only. `evaluation.rankable=false`: it is a method demo and regression harness, not a leaderboard.

---

> 状态：建设中。trace 工具链已到位；mock 诊室、rubric 评分器与合成病例在后续 PR 陆续补齐，README 最后统一重写。

## 现在可以运行

```bash
uv run python -m clinic_eval validate  <trace.jsonl>            # 校验 trace
uv run python -m clinic_eval analyze   <trace.jsonl>            # 逐病例摘要
uv run python -m clinic_eval report    <summary.json> --output report.md
uv run python -m clinic_eval redact    <trace.jsonl> --output redacted.jsonl
uv run python -m clinic_eval leak-scan . [--denylist <file>] [--exclude <dir>] [--history]
uv run python -m unittest discover -s tests -v                  # 单测
```

需要 Python 3.10+ 与 [uv](https://docs.astral.sh/uv/)，没有第三方运行依赖。

## 文档

- [Trace Schema v1](docs/trace-schema.md)
- [双轴失效分类](docs/failure-taxonomy.md)
