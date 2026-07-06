# Dashboards

Two provisioned dashboards split cleanly by datasource and retention:

- **`ai-usage-cost.json`** ("AI Tool Token Usage & Cost") — usage & cost, from
  VictoriaMetrics counters (100y retention). Documented in detail below.
- **`ai-agent-behavior.json`** ("AI Agent Behavior & Reliability") — tool-call
  success rate, duration percentiles, and recent failures, from `tool_result`
  events in **Loki** (60d retention — panels have no data past that horizon).
  Two symmetric sections, one per client; tool-name vocabularies are **not**
  normalized across clients (Claude `Bash`/`Edit` vs Codex
  `exec_command`/`apply_patch`), deliberately. Event filters: Claude
  `body="claude_code.tool_result"` (job `claude-code`); Codex
  `attributes_event_name="codex.tool_result"` (`service_name=~"codex.*"`).
  Both carry `success`, `tool_name`, `duration_ms` attributes; failure detail
  is `error_type` (Claude) / `output` (Codex). The per-tool table's query B
  uses an `or <calls> * 0` zero-fallback so tools with no successes in range
  still join. This dashboard is intentionally **outside** the cost dashboard's
  `WITH`-prelude invariants and its tests.

# AI Usage & Cost dashboard — data model and invariants

`ai-usage-cost.json` ("AI Tool Token Usage & Cost") reports token usage and
estimated cost for two clients — **Claude Code** and **Codex** — from raw
counters in VictoriaMetrics (VM), joined against price facts written by
`pricing/import_prices.py`. Cost is computed entirely at query time; no derived
cost metric is stored.

This file documents the facts you must know to read or extend the dashboard
correctly. They are not obvious from the JSON alone and were verified against
live VM data.

## The two raw usage metrics

Both are cumulative counters. They have **different shapes**, which is the whole
reason the queries look complicated.

### `claude_code_token_usage_tokens_total` (job `claude-code`)

- Token category lives in the **`type`** label (not `token_type`).
- `type` values for this metric: **`input`, `output`, `cacheCreation`, `cacheRead`** —
  four **mutually exclusive** categories.
- There is **no `total`** series. Total tokens = `input + output + cacheCreation + cacheRead`.
- No `client` label; the dashboard synthesizes `client="claude_code"`.

### `codex_turn_token_usage_sum` (job `codex_cli_rs`)

- Token category lives in the **`token_type`** label.
- `token_type` values: `input`, `cached_input`, `output`, `reasoning_output`, `total`.
- Key relationships (verified on live data, e.g. gpt-5.5: input 24,804,649 +
  output 402,866 == total 25,207,515):
  - **`total == input + output`** (Codex only — Claude has no `total`).
  - **`cached_input ⊆ input`** — `input` already *includes* the cached tokens;
    `cached_input` is reported separately so cache reads can be priced lower.
  - **`reasoning_output ⊆ output`** — reasoning tokens are a subset of `output`,
    already counted and priced within it.
- Carries selector labels such as `auth_mode` (e.g. `Chatgpt`), `model`,
  `session_source`, etc.

> ⚠️ Because `cached_input ⊆ input` and `reasoning_output ⊆ output`, the **only**
> correct way to total Codex usage is `input + output`. Summing
> `token_type != "total"` re-adds `cached_input` and **double-counts**. This was a
> real bug in the by-model pie charts; it is now guarded by a test (see below).

## Normalization (the shared WITH prelude)

Every "real" panel maps both metrics onto a common shape
`{client, model, token_type}` with a unified `token_type` vocabulary
(`input`, `output`, `cache_read`, `cache_write`, `reasoning_output`):

- **Claude**: `type → token_type`, then value remap `cacheRead → cache_read`,
  `cacheCreation → cache_write`; set `client="claude_code"`. The four types are
  disjoint, so they pass straight through.
- **Codex**: emit three normalized series —
  - `input` = `input − cached_input` (uncached input; a zero-fallback `or input*0`
    keeps models that have no `cached_input` series from dropping out),
  - `cache_read` = `cached_input`,
  - `output` = `output`.
  `auth_mode` and other selectors are aggregated away by `sum by(model)`.

Codex does **not** emit `cache_write` (no cache-creation concept) or a separate
normalized `reasoning_output` (it lives inside `output`).

Every fragment-bearing target (KPIs, Today, Trends, Leaderboard, Unpriced
diagnostic, cost cross-check — 22 targets) expresses this as a MetricsQL
`WITH` prelude defining named building blocks, followed by a one-line body:

```
WITH (
  claude_usage = <Claude branch, normalized>,
  cx_input / cx_cached / cx_output = <Codex per-type increases>,
  codex_usage = <Codex three normalized series>,
  usage_all = label_match(claude_usage or codex_usage, "client", "$client"),
  usage     = label_match(usage_all, "token_type", "$token_type"),
  price     = last_over_time(llm_token_price_usd_per_million[14d]),
  cost      = usage * on(client,model,token_type) group_left() (price/1e6)
)
sum by (client,model) (cost)        <- only this body line varies per panel
```

`usage_all` exists for the leaderboard's per-type columns, which pin
`token_type` to a literal instead of the `$token_type` variable. Note `WITH`
scope is a **single query string** — Grafana sends each target independently
and the Prometheus protocol has no server-side function store — so the prelude
is still repeated per target. Consistency across the copies is enforced by
tests, not by the engine: the prelude must be byte-identical (window-agnostic)
in every target that carries it.

## Cost

`cost = normalized_tokens × on(client,model,token_type) group_left()
(last_over_time(llm_token_price_usd_per_million[14d]) / 1e6)`.

- The join key is exactly the label set shared by usage and price:
  `(client, model, token_type)`. The price series must be **unique** per key, or
  `group_left()` errors with "many-to-one". Today this holds because no price
  rule uses extra selectors. **If you ever price by `auth_mode`**, you must (a)
  stop aggregating `auth_mode` away in the Codex normalization and (b) add it to
  the join key — otherwise the cost panels break.
- The `[14d]` lookback tolerates gaps in the daily-stepped price series. If the
  importer stops for >14 days, cost silently goes to zero (the "Last price
  import" panel is the canary).
- The range KPIs ("Estimated cost", "Avg cost / day") multiply whole-range usage
  by the **current** price, so they slightly misprice ranges that span a price
  change. The daily cost timeseries prices each day correctly. With stable prices
  the two agree.
- The **"Cost cross-check"** panel (Pricing diagnostics) plots computed daily
  cost against Claude Code's own cost counter
  (`claude_code_cost_usage_USD_total`). Only Claude Code emits such a counter —
  Codex has no equivalent — so the computed side is
  `sum(label_match(cost,"client","claude_code"))` on top of the shared prelude
  (kept verbatim, so the consistency test still covers it).
  A persistent gap means `prices.yaml` disagrees with Anthropic's own pricing;
  the most common cause is a model with usage but no price rules, which also
  appears in "Unpriced tokens".

## Deliberate quirks

- **By-model pie charts** ignore the `$token_type` variable and use simpler
  per-window sums (`[1d]/[7d]/[30d]/[365d]`), not the full normalization. Their
  Codex side is `token_type=~"input|output"`; their Claude side sums all four
  types. They are an overview, intentionally outside the shared fragment.
- **Two day semantics**: the "Today (UTC)" stat panels are calendar-day-to-date
  (UTC, via `[$__interval] offset -$__interval`); the model-share pies ("Last
  24h/7d/30d/365d") are trailing windows ending now, not calendar-aligned. All
  day boundaries are **UTC**.
- **Cache hit rate** panels (Caching row) are hand-rolled per-client ratios,
  intentionally outside the shared fragment: claude_code =
  `cacheRead / (input + cacheRead + cacheCreation)`, codex =
  `cached_input / input` (valid because `cached_input ⊆ input`). A ratio needs
  the unfiltered type mix, so these panels ignore the Token type filter;
  Client and Model still apply.
- **`reasoning_output`** is intentionally absent from totals, cost, and the
  leaderboard (it is a subset of `output`). The Codex `reasoning_output` price
  rules in `pricing/prices.yaml` are therefore redundant but harmless. It is kept
  in the diagnostic panel's known-type set only so it is not flagged as
  "unknown".

## Invariants enforced by tests

`pricing/tests/test_ai_usage_dashboard.py` is the single source of truth that
keeps the repeated prelude honest. If you edit the dashboard, run
`uv run pytest pricing/tests/ -q`. The tests assert:

- Daily-trend panels (including the daily cache hit rate) use a 1d step and
  anchor rollups to the bucket start (`offset -$__interval`).
- Usage rollups use `increase_pure` (not `increase`).
- By-model pies total Codex as `input|output`, never `!="total"`
  (the double-count guard).
- Every target that touches the usage metrics either carries the `WITH`
  prelude or belongs to the documented exception panels (pies, unknown-type
  diagnostic, cache hit rate), and the prelude is **byte-identical**
  (window-agnostic) across every target that carries it — a divergence in any
  one copy fails CI.
- The leaderboard has no `reasoning_output` column.

**Limitation:** these tests guarantee the *existing* shared prelude stays
consistent; they do **not** prove that a brand-new panel with hand-rolled math is
correct. When adding a panel, copy the `WITH` prelude verbatim and write only
the body line. The structurally complete fix (a recording rule that
materializes one normalized metric) was considered and deferred for being higher
risk — vmalert's replay mode could backfill history, but it would still force a
redesign of the counter semantics the `$__range` panels rely on.

## Provisioning

The dashboard is provisioned read-only (`docker-compose.yml` mounts
`config/grafana/dashboards` into Grafana). Bump the top-level `version` field on
every change so Grafana reloads it.
