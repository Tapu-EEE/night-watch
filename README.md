  # Night Watch — Byte City Bank real-time rule engine

RUET CSE Fest 2K27 · BYTE CITY AI Hackathon · Mission 01

One HTTP service with `GET /health` and `POST /decide`. It keeps every night (session) in memory,
puts events back in `seq` order, answers duplicates from its own record, gives up a lost seq after
`gap_timeout_ms`, keeps an exact ledger (debits, holds, releases, captures, INTERNAL credits, freezes),
computes every built-in fact and feature of the keyword table, and turns the desk's spoken English
rules into exact rules with an LLM.

## Files

| File | What it does |
|---|---|
| `main.py` | FastAPI app, per-session store, ordering / duplicates / gap timeout, decision pipeline, ledger, analyst verdicts |
| `validation.py` | 400 errors: MALFORMED_JSON, MISSING_FIELD, INVALID_FIELD, UNKNOWN_TYPE |
| `features.py` | Every `f.*` feature of the keyword table, defined as data (types, key, window, current-event, filter) |
| `engine.py` | Built-in facts, strict-typed operators, condition evaluation, rule ordering, `facts` output |
| `compiler.py` | English rule text → compiled rule via any OpenAI-compatible API (or Anthropic). One call per ruleset, cached per text; outcome words (decision / reason / freeze / stop) are also read deterministically |
| `tests/` | Night 0 replay, scenario tests, hand-compiled rules for offline testing |

## Design notes

- **One worker only.** All state is in memory; run `--workers 1`.
- **Ordering.** Each event waits on a future until its seq's turn. When the next seq is missing and later
  events are waiting, a timer of `gap_timeout_ms` starts; when it fires that seq is given up and a later copy gets `409 STALE_SEQ`.
- **Atomic processing.** Processing has no `await`, so a rush of requests on one account is serialised by seq and
  the balance can never go negative.
- **Rules compile in parallel with waiting.** A RULES_UPDATE starts compiling as soon as it arrives; events after it wait for it.
- **Several matched rules.** Final decision = most severe (DECLINE > HOLD > APPROVE); `reason_codes` = reasons of the
  matched rules in evaluation order without duplicates and without NONE (`["NONE"]` if none is left); freeze if any matched DECLINE rule freezes.
- **Duplicates** are compared without `received_at` (network metadata that no rule uses).

## Run locally

```bash
pip install -r requirements.txt
export LLM_API_KEY=...            # Gemini / Groq / OpenAI key
uvicorn main:app --port 8000 --workers 1
python tests/replay.py tests/Night_Watch_Night_0.json
```

Offline test without an LLM (uses hand-compiled rules):

```bash
RULES_OVERRIDE_FILE=tests/rules_override_for_tests.json uvicorn main:app --port 8000 --workers 1
python tests/replay.py tests/Night_Watch_Night_0.json
python tests/scenarios.py
```

## LLM configuration (environment variables)

| Variable | Default | Notes |
|---|---|---|
| `LLM_API_KEY` | — | required |
| `LLM_PROVIDER` | `openai` | `openai` = any OpenAI-compatible API; `anthropic` for Claude |
| `LLM_BASE_URL` | Gemini OpenAI-compatible endpoint | Groq: `https://api.groq.com/openai/v1`, OpenAI: `https://api.openai.com/v1` |
| `LLM_MODEL` | `gemini-2.5-flash` | |
| `LLM_EXTRA_JSON` | `{}` | extra request fields, e.g. `{"reasoning_effort":"low"}` |
| `COMPILE_BUDGET_S` | `7.0` | must stay under the 8 s request limit |

## Deploy (Render)

New → Web Service → connect this repo. Build `pip install -r requirements.txt`,
start `uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1`, add `LLM_API_KEY`. (`render.yaml` included.)
