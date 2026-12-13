# Fab Yield RCA Agent

**English** | [한국어](README.ko.md)

An LLM agent that investigates **why wafer yield dropped** in a semiconductor fab, by calling analysis tools over the fab's database and reporting a root cause with cited evidence.
It runs entirely on a local open-source model (Qwen3-8B served with vLLM) and is evaluated on **synthetic fab data with planted root causes**, so every answer can be scored automatically.

> **Scope.** This is a personal portfolio project, not a production tool. The data is synthetic and much cleaner than a real fab's. The numbers below show what the agent does *in this controlled setting*; they do not transfer to real fab data (see [Limitations](#limitations)).

## Results

![Top-1 accuracy by root-cause type for the three methods](figures/accuracy_by_type.png)

120 held-out cases (20 per root-cause type), generated only after the prompt, tools, difficulty and baseline were frozen. Each method was run once.

| Method | Top-1 accuracy | Top-3 | Equipment-level | chamber | recipe | maintenance | product×equipment | sensor trap | unexplained |
|---|---|---|---|---|---|---|---|---|---|
| 1. Rule-based baseline (commonality analysis) | **94.2** (113/120) | 95.0 | 95.0 | 100 | 100 | 95 | 80 | 100 | 90 |
| 2. LLM, no tools (given 5 pre-computed summaries) | **35.8** (43/120) | 53.3 | 60.0 | 55 | 20 | 0 | 30 | 100 | 10 |
| 3. LLM agent (guided procedure + 7 tools) | **75.0** (90/120) | 79.2 | 87.5 | 55 | 90 | 75 | 80 | 100 | 50 |

- **Tool use took the same 8B model from 35.8% to 75.0%** on unseen cases.
- **Answers stayed grounded.** The agent answered all 120 cases, and every evidence ID it cited pointed to a real tool result (100%). The target it named appeared in the cited results 97.7% of the time.
- **Where it fails.** In half of the "unexplained" cases (10/20) it still named a specific cause when the correct answer was "cannot be determined". In chamber-drift cases it always found the right tool (100% equipment-level) but named the exact chamber only 55% of the time. 29/120 runs hit the 12-call tool budget and were forced to answer.
- **The rule-based baseline is an upper reference, not a competitor.** It was written by the same person who designed the case generator, so it encodes exactly the six cause types that exist in the data. The agent is not told how the cases are generated.

Accuracy across the three case sets used during development (the drop from `dev` to `test` is the cost of tuning prompts on `dev`):

| Method | dev (tuned on) | dev2 (check only) | test (final) |
|---|---|---|---|
| Rule-based baseline | 97.5 | 96.7 | 94.2 |
| LLM, no tools | 42.5 | 38.3 | 35.8 |
| LLM agent | 80.8 | 76.7 | 75.0 |

Run logs: `results/qwen3_8b/test/`. Readable traces of 20 random and 20 failed runs: [`reports/trace_qwen3_8b_test_agent.md`](reports/trace_qwen3_8b_test_agent.md), [`reports/trace_qwen3_8b_test_agent_wrong.md`](reports/trace_qwen3_8b_test_agent_wrong.md).

## How it works

One case is one SQLite DB (a toy fab line, 8 weeks of data), an investigation request, and a planted answer that is not in the DB.

```mermaid
flowchart LR
  R["Request<br/>did yield drop in the last 14 days?<br/>if so, why?"] --> A["LLM agent<br/>Qwen3-8B"]
  A -- "tool call" --> T["7 tools over the case DB<br/>yield_trend, commonality, change_impact,<br/>list_events, sensor_scan, sensor_trend, run_sql"]
  T -- "result with evidence ID<br/>[E1], [E2], ..." --> A
  A -- "at most 12 calls" --> J["Answer (JSON)<br/>1-3 ranked causes,<br/>each citing evidence IDs"]
  J --> S["Scoring against the planted cause<br/>+ check that citations are real"]
```

### Synthetic fab
A heavily scaled-down line (`src/fabagent/world.py`): 8 process steps × 3 tools × 2 chambers, 3 products, 448 lots / 2,688 wafers over 8 weeks, 13 tables (process history, sensor summaries, maintenance, recipes, alarms, yield). Each case DB is ~7 MB, so only the case list (`cases/*.json`: seed, request, answer, DB hash) is committed; the DBs are regenerated deterministically from the seeds.

![One synthetic case: yield and sensor of a drifting chamber against its neighbours](figures/example_case.png)

### Six root-cause types

| Type | What is planted | Correct answer |
|---|---|---|
| `chamber_drift` | One chamber's sensors drift over 4-8 days; wafers through it lose 4-10 %p yield | that chamber |
| `recipe_change` | A new recipe version for one product at one step; that product loses 2-6 %p | that recipe version |
| `maintenance_offset` | After one scheduled maintenance, a tool's sensors step-shift and its wafers lose 2-6 %p | that maintenance event |
| `product_equipment` | One product loses 4-10 %p only when it runs on one specific tool (no sensor trace) | that tool |
| `sensor_only` (trap) | A chamber's sensor drifts, but yield is unaffected | `none` (no yield drop) |
| `unexplained` (trap) | 35-60% of lots lose 3-7 %p, unrelated to anything recorded | `unknown` (cannot be determined) |

Every case also contains distractors: unrelated sensor drifts, routine maintenance on every tool (including the culprit), unrelated recipe changes around the onset, line affinity (a lot tends to stay on the same-numbered tools, so neighbours of the culprit also look bad), and routine alarms.

### Guarding against shortcuts
Synthetic data can leak the answer through generator quirks. An early version did: a rule that only looked at the maintenance *schedule* (no yield data) found the culprit in 18 of 20 maintenance cases. The generator was rewritten so that the cause is always drawn from ordinary events, and [`scripts/audit_shortcuts.py`](scripts/audit_shortcuts.py) runs six yield-blind rules plus a count-based type guesser on every case set; it fails if any of them works. It reports no shortcut on the final test set.

### Three methods, same answer format and scoring

| # | Method | What it sees |
|---|---|---|
| 1 | Rule-based baseline (`baseline.py`) | Commonality analysis with before/after comparison, per product; checks whether a maintenance event matches the change point |
| 2 | LLM, no tools | Five fixed tool outputs in one prompt (overall trend, equipment/chamber commonality, recent maintenance, recent recipe changes); answers once |
| 3 | LLM agent (`agent.py`) | Chooses among 7 tools, up to 12 calls |

Methods 2 and 3 share the system prompt's data description and answer format. Method 3 also gets more information (per-product comparisons, sensors) and a step-by-step investigation procedure, so the gap between rows 2 and 3 combines tool use, extra information and procedural guidance.

### Tools (`src/fabagent/tools.py`)

| Tool | Purpose |
|---|---|
| `yield_trend` | Yield over time, overall or for one tool/chamber/recipe against a same-step control group, with the sharpest change point |
| `commonality` | For each tool (or chamber): yield gap of wafers that went through it vs. the rest, and how much the gap widened |
| `change_impact` | Before/after comparison for one maintenance event or recipe version, against a control group |
| `list_events` | Recent maintenance, recipe changes, alarms |
| `sensor_scan` | Sensors that moved most from their usual range |
| `sensor_trend` | Daily mean of one sensor |
| `run_sql` | One read-only `SELECT` (max 30 rows) |

Design choice: **the tools do the statistics; the LLM decides what to look at and synthesizes.** The tools use the same functions and thresholds as the baseline (a test enforces this), so differences between the agent and the baseline come from investigation order and synthesis, not from arithmetic. The tools also state verdicts in words ("Verdict: clear drop") because the 8B model often misread t-statistics against thresholds.

### Scoring
- **Top-1 accuracy (main metric):** the first candidate's type and target ID both match the planted cause (`none` / `unknown` match on type).
- **Top-3, equipment-level, product condition** as secondary metrics. 95% CIs are case-level bootstrap (±5-9 points at n=120).
- **Evidence check** (`evidence.py`), independent of correctness: cited evidence IDs exist; the named target appears in the cited results; decimal numbers and percentages in the explanation appear (allowing rounding) in the cited results. It checks presence only, not whether the reasoning is correct.

## How it was developed
1. Built the generator, tools, baseline, agent loop, scoring and tests without a GPU, and checked the full pipeline with a fake LLM server that answers in six styles (correct, messy tool calls, endless tool calls, talking without acting, never producing valid JSON, hallucinated IDs). Each style has a known expected score.
2. Ran an independent review for "defects that would make the results table wrong" and fixed 12 issues (including the shortcut above).
3. Improved the prompt and tool outputs only on the `dev` cases (seeds 1000+). The first prompt solved 1 of 12 cases: the model copied the example ID from the answer-format spec as its answer. What helped most: placeholders instead of example IDs, tools stating verdicts in words, the decision procedure written as ordered steps, and tool outputs suggesting the next check when only one product dropped (about 81% on `dev`).

4. Checked on unseen `dev2` cases (seeds 3000+) without changing anything, froze everything, then generated the `test` cases (seeds 5000+) and ran each method once.

## Limitations
- **Synthetic and clean.** Real fab data has missing values, overlapping causes, many more cause types and far more noise. On real-world root-cause benchmarks in other domains, even frontier models score far lower (e.g. [OpenRCA](https://microsoft.github.io/OpenRCA), ICLR 2025: about 11% for the best model on real software-failure telemetry), so 75% here reflects an easier task, not a strong agent.
- **No generalization claim.** All three case sets come from the same generator. The tools are built for this schema; another fab or process would need new tools.
- **The agent follows a given procedure.** The prompt tells it the investigation steps (close to the baseline's logic written in prose). This measures "can an 8B model carry out a procedure with tools and synthesize the results", not "can it discover an investigation strategy". With little guidance, it solved 3 of 12.
- **The setting favours the rules.** Every test case belongs to one of the six types the baseline was written for. The usual argument for an LLM agent (handling unseen cause types or free-form questions) was not measured.
- **Single model, single run** per method; runs vary by one or two cases even with greedy decoding.

## Failure analysis

All 30 test cases where the agent's top answer was wrong, grouped by what went wrong:

| Type | Count | What happens |
|---|---|---|
| Right place, wrong level | 15 | Names the right equipment but not the actual cause: chamber drift reported as the whole tool (9), a maintenance event reported as the equipment (4), a product-on-equipment problem reported as a single chamber (2) |
| Names a cause when none can be determined | 10 | "Unexplained" cases where the right answer is "cannot be determined"; the agent picks the most suspicious-looking equipment anyway |
| Stops too early | 3 | After the overview and the equipment and chamber breakdowns show no signal, it answers "unknown" without checking recipe or maintenance events |
| Checks the wrong item | 2 | For example, inspects the recipe change of another product and then blames an equipment |

**The agent usually found the answer but did not choose it.** In all 15 "right place, wrong level" failures, the correct target appeared in tool results the agent had already seen. In some cases its own explanation says that the maintenance event "caused a clear drop", yet the answer it gives is the equipment.

**The tool budget turns doubt into a wrong answer.** In the 20 unexplained cases, when the agent stopped on its own it was right 10 times out of 12. All 8 runs that hit the 12-call budget and were forced to answer named a specific cause.

## Lessons learned
- **Tools matter more than prompting for this kind of task.** The same 8B model went from 35.8% to 75.0% once it could query the data itself instead of reading pre-computed summaries.
- **Retrieval is not the bottleneck; synthesis is.** The failures are mostly not about missing data but about turning the evidence the agent already has into the right conclusion at the right level of detail.
- **"I don't know" must be a real option.** A forced answer at the end of the budget should default to "cannot be determined" unless the evidence clears a bar; as built, running out of steps reads to the model as "pick something".
- **A simple baseline is what makes the number readable.** 75% looks good on its own; next to 94% from a few rules written by the person who built the data, it shows the task is easier than it sounds and where an LLM agent does and does not add value.
- **Synthetic data gives exact answers but limits the claims.** Planted causes made scoring exact and the shortcut audit possible, but they also mean the result says nothing about real fab data.
- **Tuning on one set costs a few points on the next.** Accuracy went from 80.8 on the set the prompt was tuned on to 76.7 and 75.0 on sets it was not.


## Reproduce

Requirements: Python 3.10+. A GPU (~28 GB) is needed only to serve the LLM; case generation, the baseline, scoring and all tests run on CPU.

```bash
pip install -e ".[dev,demo]"           # add ".[serve]" for vLLM 0.8.5

pytest -q                               # ~30 s
bash scripts/smoke_test.sh              # full pipeline against a fake LLM server, ~2 min (SKIP_OFFLINE=1 without vLLM)

python scripts/make_cases.py --split test --restore # rebuild the 120 case DBs into data/cases/ and verify their hashes
python scripts/audit_shortcuts.py --split test
python scripts/run_baseline.py --split test

GPUS=0 bash scripts/serve_vllm.sh qwen3_8b          # vLLM server with tool calling (port 8473)
python scripts/run_llm.py --mode agent    --split test
python scripts/run_llm.py --mode no_tools --split test
python scripts/evaluate.py results/qwen3_8b/test/agent.jsonl --split test
python scripts/make_table.py --split test

python scripts/demo_app.py --replay results/qwen3_8b/test   # demo UI (Korean) replaying saved runs, no GPU
```

Machine-specific settings (virtualenv, model cache, case DB location) go in `configs/local.env` and `configs/paths.local.yaml`, which are git-ignored; see `configs/local.env.example`.

## Repository layout

```text
configs/            model server settings, case DB location
cases/              case lists for dev / dev2 / test (seed, request, answer, DB hash)
src/fabagent/
  world.py          toy fab: products, steps, tools, sensors
  generate.py       case generator and difficulty parameters
  analysis.py       statistics shared by the baseline and the tools
  baseline.py       rule-based baseline
  tools.py          the 7 agent tools
  prompts.py        system prompts
  agent.py          agent loop, no-tool runner, answer parsing
  scoring.py        scoring
  evidence.py       evidence check
scripts/            case generation, shortcut audit, runs, evaluation, tables, traces, demo, smoke test
tests/              CPU-only tests (70)
results/            run logs and scores (baseline, dev, dev2, test)
reports/            readable agent traces from the test run
```

## License
MIT
