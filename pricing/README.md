# AI Price History

`prices.yaml` is the source of truth for estimated cost. The importer writes price
facts into VictoriaMetrics (VM) as `llm_token_price_usd_per_million`. Cost is computed
at query time in Grafana; no derived cost metrics are written.

Prices are the **equivalent API price** (USD per million tokens), sourced from the
LiteLLM price DB, preferring the official provider. Subscriptions are valued at the
equivalent API price.

## Where the importer runs

Run it on the **host** (this machine), from the repo root — NOT inside a container.
VM is not exposed to the host, so the script reaches VM by shelling into the running
`victoriametrics` container (`docker exec victoriametrics wget http://127.0.0.1:8428/...`).

Prerequisites:

- host `python3` with PyYAML (`python3 -c "import yaml"`)
- the `docker` CLI available on the host
- the `victoriametrics` container running (`docker ps`)

```bash
cd /path/to/telemetry   # repo root (the dir with docker-compose.yml)
python3 pricing/import_prices.py --rebuild
```

Preview without touching VM (reads files only — Docker not required):

```bash
python3 pricing/import_prices.py --dry-run
```

If you later expose VM on a host port, you can bypass `docker exec`:

```bash
python3 pricing/import_prices.py --rebuild --vm-url http://localhost:8428
```

## Updating prices

Edit `pricing/prices.yaml`, then re-run `python3 pricing/import_prices.py --rebuild`.
`--rebuild` deletes all price series and re-imports from the current file, so both
corrections and additions take effect cleanly with no stale samples. The dashboard
needs no changes — cost is recomputed at query time; new `model`/`client`/`token_type`
values are auto-discovered by the dashboard variables.

**A. Price changes from a date (keep history).** Add a NEW rule with a new `id`, the
SAME `match`, and a later `effective_from`. Leave the old rule in place. The importer
stitches same-key rules into one continuous daily-stepped series: usage before the new
date keeps the old price, usage on/after it uses the new one — historical cost is not
rewritten.

```yaml
  - id: codex-gpt55-input-2026-08-01
    match: {client: codex, model: gpt-5.5, token_type: input, auth_mode: Chatgpt}
    effective_from: 2026-08-01T00:00:00Z
    usd_per_million: 6.00
```

**B. Fix a wrong price (rewrite history).** Edit that rule's `usd_per_million` and
`--rebuild`.

**C. New model / client.** Add a new group of rules; no dashboard changes needed.

**C2. Client-independent price (omit `client`).** When a model costs the same no
matter which client drives it, drop `client` from `match`; the importer applies it to
every client in the top-level `clients:` list. Define that list once at the top of the
file:

```yaml
clients: [claude_code, codex]
prices:
  - id: glm52-input-2026-06-01
    match: {model: glm-5.2, token_type: input}   # no client -> all clients
    effective_from: 2026-06-01T00:00:00Z
    usd_per_million: 1.40
```

A client omitting a rule must appear in `clients:`; the importer errors otherwise. To
override one client, add an explicit `{client: ..., model: ..., token_type: ...}` rule
— it wins over the wildcard for that client (the two are not merged across dates).

**D. Add a missing token type (e.g. glm-5.2 cache_write).** Add the rule; the
"unpriced" diagnostic for it then disappears.

```yaml
  - id: claude-glm52-cachewrite-2026-06-01
    match: {client: claude_code, model: glm-5.2, token_type: cache_write}
    effective_from: 2026-06-01T00:00:00Z
    usd_per_million: 1.75
```

## Rules and validation

- `id` is globally unique and stable.
- `effective_from` is an ISO 8601 UTC timestamp (ends with `Z`).
- `usd_per_million` is numeric and non-negative.
- `match` requires `model` and `token_type` (plus optional selectors such as
  `auth_mode`). `client` is **optional**: omit it when the price is the same for
  every client, and the rule is expanded at import time to one series per client in
  the top-level `clients:` list. An explicit client-specific rule for the same
  `(client, model, token_type)` takes precedence over the wildcard for that client.
- `token_type` is in `{input, output, cache_read, cache_write, reasoning_output}` or
  written as `custom:<raw>`.
- The same `match` key may NOT have two rules with the same `effective_from`
  (ambiguous — the importer errors and refuses to write).

## Notes

- `--rebuild` deletes existing `llm_token_price_usd_per_million`,
  `llm_token_price_rule_info`, and `llm_price_import_timestamp_seconds` series, then
  re-imports. Safe for local dev; touches only the small price metrics, never the
  `claude_code_*` / `codex_*` telemetry.
- Each pricing key `(client, model, token_type[, selectors])` becomes ONE continuous
  daily-stepped series.
- After updating, optionally verify: `python3 -m pytest pricing/tests/ -q` and check
  the dashboard's "Last price import" panel refreshes.
