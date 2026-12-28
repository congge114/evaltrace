# EvalTrace — Local-First LLM Evals, Prompt Arena & Agent Trace Studio

<p>
  <strong>Lightweight, zero-infrastructure LLM evaluation, concurrent load benchmarking, prompt arena, and distributed trace waterfall — all persisted in local SQLite.</strong>
</p>

<p>
  <code>FastAPI</code> · <code>React 19 + Vite</code> · <code>SQLite WAL</code> · <code>OpenAI / Anthropic / Ollama</code> · <code>Zero-Dep Python SDK</code> · <code>CLI CI Gate</code>
</p>

---

**EvalTrace** 是面向 AI 应用与 Agent 工程师的**本地优先轻量级评测、压测与链路观测台**——用一套极简架构整合 **Promptfoo 声明式评测 + 并发压测对比 + Jaeger 风格 Agent 瀑布流 + LangSmith 线上链路转回归用例闭环**，开箱即用、零外部数据库依赖。

## 核心亮点（v1.0）

| 模块 | 能力说明 |
| :--- | :--- |
| **声明式评测与多协议压测** | 支持 YAML / JSON 定义测试集、多目标并发压测（按 Target 独立限流、复用 HTTP 连接池、Warmup 预热、Repeat / Pass@k 稳定性采样、随时 Cancel、Markdown/JSON/CSV 报告导出）。原生支持 **OpenAI 兼容协议**（OpenAI / DeepSeek / vLLM / SGLang / OpenRouter）、**Anthropic Messages API**、**Ollama 本地模型** 及零成本 **`mock`** 演示适配器。 |
| **五类校验器 + 裁判异常隔离** | 内置 `exact`、`regex`、`json_schema`、`tool_call`（断言预期工具名、参数 Schema、禁止多余调用与调用次数上限）以及 `llm_judge`（严格区分裁判故障 `indeterminate` 与模型低分，避免误报退化）。 |
| **金丝雀退化 Diff & 跨 Run 漂移对比** | 自动对齐 Baseline vs Canary 逐用例输出与行级 Diff，高亮退化（Regressed）用例与一键复测（`×1 / ×3 / ×5`）；支持跨历史 Run 逐用例对比及脱敏后的 **System Prompt / 推理参数快照 Diff**。 |
| **Agent 瓶颈分析 & 原生 SVG 可视化** | 精确采集 `TTFT / E2E` 的 **P50 / P95 / P99**、单请求/聚合 TPS、Token 成本、**LLM vs Tool 耗时占比拆解**；内置 **Agent 工具瓶颈榜**、**Tag 能力维度退化分析**、**延迟分位对比图**、**质量-速度 Pareto 散点图**与**历史趋势图**。 |
| **Prompt & Model Arena 实时演练场** | 无需手写 YAML，同屏并排对比 2–4 个模型或 Prompt 变体，支持一键**连通性测速**、行级输出 Diff、实时 Trace 瀑布图，以及一键沉淀为测试集用例。 |
| **Live Trace Explorer & 一键转回归用例** | 提供 `POST /api/traces/ingest` 与**零依赖 Python SDK（`sdk/evaltrace.py`）**实时采集线上/本地 Agent 链路；在统一瀑布流中排查工具超时与报错堆栈，**1 键把任意故障 Trace 转化为可复现的回归测试用例（Trace → Eval Case）**。 |
| **CLI 回归门禁 & 现代交互体验** | 内置 `python -m backend.cli run` CI 卡口（支持 `--max-regressions` / `--min-pass-rate` / `--max-p95-ms`，超阈退出码 `2`）；Web 端支持**浅色/深色主题切换**、**`⌘K` / `Ctrl+K` 全局命令面板**与 **3 套开箱模板库**。 |

## 系统架构

```mermaid
flowchart LR
  subgraph Input["评测与接入入口"]
    YAML["YAML / JSON 测试集"]
    UI["Web Studio (React + Vite)"]
    SDK["Python SDK (sdk/evaltrace.py)"]
    CLI["CLI CI 门禁 (backend/cli.py)"]
  end

  subgraph Engine["FastAPI 核心引擎"]
    Runner["并发压测引擎\n(独立限流 / Warmup / Repeat)"]
    Providers["多协议适配器\nOpenAI · Anthropic · Ollama · Mock"]
    Evals["校验器引擎\nexact · regex · json_schema · tool_call · llm_judge"]
    Ingest["Live Trace Ingest & Promote"]
    Analytics["指标聚合 · 退化 Diff · 工具瓶颈榜 · Tag 分析"]
  end

  DB[("SQLite (WAL)\ndata/evals.db")]

  YAML --> UI
  UI --> Runner
  CLI --> Runner
  Runner --> Providers
  Providers --> Evals
  Evals --> Analytics
  Analytics --> DB
  SDK --> Ingest
  Ingest --> DB
  DB --> UI
```

---

## 1 分钟快速启动（Quick Start）

### 方式 A：一键启动脚本（推荐）

```bash
git clone https://github.com/congge114/evaltrace.git
cd evaltrace
./start.sh
```

脚本会自动创建 `backend/.venv`、安装依赖、构建前端并在 **`http://127.0.0.1:8000`** 启动完整 Studio（首次启动会自动导入示例测试集，无需 API Key 即可零成本体验完整闭环）。

### 方式 B：前后端热更新开发模式

```bash
# 1. 后端（Python 3.11+）
python3.11 -m venv backend/.venv
backend/.venv/bin/pip install -r backend/requirements.txt
PYTHONPATH=. backend/.venv/bin/uvicorn backend.app.main:app --reload --port 8000

# 2. 前端（新终端，自动代理 /api 到 8000）
cd frontend && npm install && npm run dev
```

---

## 5 行代码接入外部 Agent 实时链路（零依赖 Python SDK）

`sdk/evaltrace.py` 仅依赖 Python 标准库，可直接复制到任意 Agent / FastAPI / LangGraph 项目中上报实时链路：

```python
from sdk.evaltrace import EvalTraceClient

tracer = EvalTraceClient(endpoint="http://127.0.0.1:8000", service_name="support-agent")

with tracer.trace("order.refund", input_text="订单 ORD-10086 能否退款？", tags=["prod"]) as tr:
    with tr.span("tool:get_order_status", kind="tool", input_data={"order_id": "ORD-10086"}) as sp:
        sp.set_output({"status": "delivered", "days": 3})
    with tr.span("llm.answer", kind="llm", model="gpt-4o-mini") as sp:
        sp.set_tokens(input_tokens=320, output_tokens=48, ttft_ms=118.4)
        sp.set_output("已签收 3 天，支持 7 天无理由全额退款。")
    tr.set_output("已签收 3 天，支持 7 天无理由全额退款。")
```

运行内置演示脚本体验实时上报：

```bash
PYTHONPATH=. backend/.venv/bin/python sdk/example_agent.py
```

随后在 Web 界面的 **实时链路 Traces** 中即可查看瀑布图，并点击 **「转为回归用例」** 直接沉淀到测试集。

---

## CI / 本地回归门禁（CLI）

```bash
PYTHONPATH=. backend/.venv/bin/python -m backend.cli run \
  examples/sample-canary-suite.yaml \
  --concurrency 4 \
  --repeat 2 \
  --label ci-release-check \
  --max-regressions 0 \
  --min-pass-rate 0.85 \
  --max-p95-ms 2000 \
  --json-out report.json
```

- 全部门禁通过：退出码 `0`
- 触发任一退化 / 通过率 / 延迟红线：退出码 `2` 并打印具体违规项（适合直接接入 GitHub Actions / GitLab CI）

---

## 目录结构

```text
.
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI 路由、SSE 进度、Arena、Trace Ingest & Promote
│   │   ├── db.py                    # SQLite (WAL) 存储与幂等列迁移
│   │   ├── schemas.py               # YAML/JSON 测试集与接口 Pydantic 模型
│   │   ├── providers/               # openai_compat / anthropic / ollama / mock 连接池适配器
│   │   ├── evaluators/              # exact / regex / json_schema / tool_call / llm_judge
│   │   └── runner/                  # 并发压测执行器、Span 追踪、指标聚合、工具榜、报告导出
│   ├── cli.py                       # CLI 回归门禁入口
│   ├── requirements.txt
│   └── tests/test_evals_core.py     # 29 项单元测试与端到端集成测试
├── frontend/
│   └── src/
│       ├── App.tsx                  # 应用壳、SSE 退避重连、主题切换与全局状态
│       └── components/
│           ├── SuitesView.tsx       # 模板库、YAML/JSON 编辑器、目标连通测速与压测启动
│           ├── RunObservatoryView.tsx # 汇总表、退化 Diff、工具瓶颈榜、Tag 分析与跨 Run 对比
│           ├── ChartsPanel.tsx      # 原生 SVG 延迟分位图、Pareto 散点图与历史趋势图
│           ├── PlaygroundView.tsx   # Prompt & Model Arena 同屏实时对比演练场
│           ├── TraceExplorerView.tsx# 统一实时链路浏览器与 SDK 接入卡片
│           ├── TraceDialog.tsx      # 毫秒时间轴瀑布流 + 一键转回归用例
│           └── CommandPalette.tsx   # ⌘K / Ctrl+K 全局命令面板
├── sdk/
│   ├── evaltrace.py                 # 零依赖 Python Tracing SDK
│   └── example_agent.py             # SDK 实时上报示例
├── examples/
│   ├── sample-canary-suite.yaml     # 售后 Agent 工具调用与量化金丝雀示例
│   ├── prompt-drift-matrix.yaml     # Prompt 漂移矩阵示例
│   └── rag-groundedness-suite.yaml  # RAG 检索与引用忠实度示例
├── .github/workflows/ci.yml         # GitHub Actions 自动化测试与门禁流水线
├── start.sh                         # 一键启动脚本
├── Makefile
└── LICENSE                          # MIT
```

## 运行测试

```bash
make test   # 运行 29 项后端/SDK/CLI 测试
make build  # 运行 TypeScript 类型检查与 Vite 构建
make gate   # 运行 CLI 回归门禁自检
```

## License

MIT © [congge114](https://github.com/congge114)
