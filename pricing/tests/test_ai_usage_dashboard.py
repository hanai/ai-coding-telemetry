import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DASHBOARD = ROOT / "config" / "grafana" / "dashboards" / "ai-usage-cost.json"
USAGE_METRICS = (
    "claude_code_token_usage_tokens_total",
    "codex_turn_token_usage_sum",
)


def _usage_target_expressions():
    dashboard = json.loads(DASHBOARD.read_text())
    for panel in dashboard["panels"]:
        for target in panel.get("targets") or []:
            expr = target.get("expr", "")
            if any(metric in expr for metric in USAGE_METRICS):
                yield panel["title"], target["refId"], expr


def test_dashboard_version_advances_for_provisioned_updates():
    dashboard = json.loads(DASHBOARD.read_text())

    assert dashboard["version"] >= 3


# The daily-trend panels are identified by id, not title. Titles carry a
# "(daily)" vs "(auto interval)" suffix for readers, but the Activity section
# holds copies of the same charts at auto resolution, and ids are the stable
# contract that pins down the 1d-stepped originals. 72 is the daily cache
# hit rate chart in the Caching row.
DAILY_TREND_PANEL_IDS = {11, 12, 13, 14, 72}


def test_daily_trend_panels_force_daily_query_step():
    dashboard = json.loads(DASHBOARD.read_text())
    offenders = [
        panel["title"]
        for panel in dashboard["panels"]
        if panel.get("id") in DAILY_TREND_PANEL_IDS and panel.get("interval") != "1d"
    ]

    assert offenders == []


def test_daily_trend_rollups_are_anchored_to_bucket_start():
    dashboard = json.loads(DASHBOARD.read_text())
    offenders = []
    for panel in dashboard["panels"]:
        if panel.get("id") not in DAILY_TREND_PANEL_IDS:
            continue
        for target in panel.get("targets") or []:
            expr = target.get("expr", "")
            if "increase_pure(" in expr and "offset -$__interval" not in expr:
                offenders.append(f"{panel['title']} #{target['refId']}")

    assert offenders == []


def test_usage_rollups_include_initial_sparse_counter_samples():
    offenders = [
        f"{title} #{ref_id}"
        for title, ref_id, expr in _usage_target_expressions()
        if "increase(" in expr or "increase_pure(" not in expr
    ]

    assert offenders == []


# --- Single-source-of-truth invariants for the client normalization ----------
#
# The claude+codex normalization that maps both clients onto a shared
# {client, model, token_type} shape lives in a MetricsQL WITH prelude that is
# physically repeated in every fragment-bearing target (WITH scope is a single
# query string; the panel body below it is a one-liner). These tests are the
# enforcement mechanism that keeps every copy in agreement, so a divergence
# like the codex cached_input double-count cannot be reintroduced in one panel
# while the others stay correct.

# Codex `input` already INCLUDES `cached_input`, and `total` == input + output,
# with `reasoning_output` being a subset of `output`. So the only correct way to
# sum codex usage as a total is input + output. Summing `token_type!="total"`
# would re-add cached_input (double count); that pattern is banned in any panel
# that totals tokens by model.
# Matcher order inside {} is not significant (e.g. host_name may precede
# token_type), so bind the selector to the metric with a regex instead of a
# literal prefix.
CODEX_TOTAL_FRAGMENT = re.compile(
    r'codex_turn_token_usage_sum\{[^}]*token_type=~"input\|output"'
)
CODEX_DOUBLE_COUNT_TRAP = 'token_type!="total"'


def test_by_model_pies_total_codex_as_input_plus_output():
    dashboard = json.loads(DASHBOARD.read_text())
    offenders = []
    for panel in dashboard["panels"]:
        if panel.get("type") != "piechart":
            continue
        title = panel.get("title", "")
        for target in panel.get("targets") or []:
            expr = target.get("expr", "")
            if "codex_turn_token_usage_sum" not in expr:
                continue
            if CODEX_DOUBLE_COUNT_TRAP in expr or not CODEX_TOTAL_FRAGMENT.search(expr):
                offenders.append(f"{title} #{target['refId']}")

    assert offenders == []


# Panels allowed to reference the usage metrics WITHOUT the shared WITH
# prelude: the by-model pies (simple overview sums, see README), the
# unknown-token-type diagnostic (needs the pre-normalization type vocabulary),
# and the cache hit-rate panels (per-client ratios on the raw metrics).
NON_PRELUDE_PANEL_IDS = {51, 52, 53, 54, 32, 71, 72}


def _prelude_core(expr: str) -> str:
    """Extract the WITH prelude, window-agnostic, for equality comparison.

    Both rollup-window forms are collapsed to a placeholder so targets
    differing only by window/body still compare equal.
    """
    w = (expr.replace("[$__range]", "[W]")
             .replace("[$__interval] offset -$__interval", "[W]"))
    start = w.index("WITH (")
    end = w.index("\n)\n", start)
    return w[start:end]


def test_normalization_prelude_is_identical_across_panels():
    dashboard = json.loads(DASHBOARD.read_text())
    cores = {}
    offenders = []
    for panel in dashboard["panels"]:
        if panel.get("id") in NON_PRELUDE_PANEL_IDS:
            continue
        for target in panel.get("targets") or []:
            expr = target.get("expr", "")
            if not any(metric in expr for metric in USAGE_METRICS):
                continue
            if not expr.startswith("WITH ("):
                offenders.append(f"{panel.get('title')} #{target['refId']}")
                continue
            cores.setdefault(_prelude_core(expr), []).append(
                f"{panel.get('title')} #{target['refId']}"
            )

    assert offenders == [], (
        f"fragment-bearing targets missing the WITH prelude: {offenders}"
    )
    assert len(cores) == 1, (
        "client normalization prelude has diverged into "
        f"{len(cores)} variants: {list(cores.values())}"
    )


def test_leaderboard_has_no_reasoning_out_column():
    # reasoning_output is a subset of codex `output` (already counted/priced via
    # output), so it must not appear as its own leaderboard column.
    dashboard = json.loads(DASHBOARD.read_text())
    leaderboard = next(
        p for p in dashboard["panels"] if p.get("id") == 21
    )
    ref_ids = {t["refId"] for t in leaderboard.get("targets") or []}
    assert "RO" not in ref_ids
    renames = leaderboard["transformations"][1]["options"]["renameByName"]
    assert "Value #RO" not in renames
