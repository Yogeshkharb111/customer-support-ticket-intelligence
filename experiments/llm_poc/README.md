# Support ticket LLM proof of concept

The benchmark loads the supplied workbook into a disposable SQLite file, computes independent reference answers, and evaluates two named OpenRouter free routes. Running without flags uses local SQL and HTTP mocks. The [evaluation report](../../docs/llm_evaluation.html) and [benchmark ledger](results.json) preserve the completed run.

## Reproduce locally

From the project root, use Python 3.11 or later with openpyxl, httpx, jsonschema, and python-dotenv installed in your environment.

```powershell
python -B experiments/llm_poc/run_benchmark.py
python -B experiments/llm_poc/render_report.py
```

The first command verifies the reference answers and failure policy without consuming quota. The second regenerates the HTML from the saved ledger.

A live reproduction requires an OpenRouter key in the ignored local `.env`. Use a fresh output path to preserve the original evidence. Each live run is capped at 20 completion requests and checks available daily free allowance before starting.

```powershell
python -B experiments/llm_poc/run_benchmark.py --live --output experiments/llm_poc/new-results.json
python -B experiments/llm_poc/render_report.py --input experiments/llm_poc/new-results.json --output docs/new-llm-evaluation.html
```

The ledger records attempts before dispatch and stores sanitized HTTP outcomes, typed intents, local answers and reported cost. The benchmark uses the two fixed free model IDs in `cases.py`. The application itself enables only Nemotron.
