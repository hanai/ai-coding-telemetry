import sys, os, pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import import_prices as ip


def _rule(**over):
    base = {
        "id": "r1",
        "match": {"client": "codex", "model": "gpt-5.5", "token_type": "input"},
        "effective_from": "2026-06-01T00:00:00Z",
        "usd_per_million": 1.25,
    }
    base.update(over)
    return base


def test_validate_accepts_minimal_valid_doc():
    doc = {"version": 1, "prices": [_rule()]}
    rules = ip.validate(doc)
    assert len(rules) == 1
    assert rules[0].id == "r1"
    assert rules[0].usd_per_million == 1.25
    assert rules[0].match["token_type"] == "input"


def test_validate_rejects_duplicate_ids():
    doc = {"version": 1, "prices": [_rule(), _rule()]}
    with pytest.raises(ip.ValidationError, match="duplicate id"):
        ip.validate(doc)


def test_validate_rejects_missing_match_key():
    bad = _rule(match={"client": "codex", "model": "gpt-5.5"})  # no token_type
    with pytest.raises(ip.ValidationError, match="token_type"):
        ip.validate({"version": 1, "prices": [bad]})


def test_validate_rejects_non_utc_effective_from():
    with pytest.raises(ip.ValidationError, match="ISO 8601 UTC"):
        ip.validate({"version": 1, "prices": [_rule(effective_from="2026-06-01")]})


def test_validate_rejects_negative_price():
    with pytest.raises(ip.ValidationError, match="non-negative"):
        ip.validate({"version": 1, "prices": [_rule(usd_per_million=-1)]})


def test_validate_rejects_unknown_token_type():
    bad = _rule(match={"client": "codex", "model": "gpt-5.5", "token_type": "weird"})
    with pytest.raises(ip.ValidationError, match="unknown token type"):
        ip.validate({"version": 1, "prices": [bad]})


def test_validate_accepts_custom_token_type():
    ok = _rule(match={"client": "codex", "model": "gpt-5.5", "token_type": "custom:foo"})
    rules = ip.validate({"version": 1, "prices": [ok]})
    assert rules[0].match["token_type"] == "custom:foo"


def test_validate_rejects_ambiguous_overlap_same_key_same_date():
    a = _rule(id="a")
    b = _rule(id="b")  # identical match + identical effective_from
    with pytest.raises(ip.ValidationError, match="ambiguous"):
        ip.validate({"version": 1, "prices": [a, b]})


def test_validate_allows_same_key_different_dates():
    a = _rule(id="a", effective_from="2026-06-01T00:00:00Z")
    b = _rule(id="b", effective_from="2026-07-01T00:00:00Z")
    rules = ip.validate({"version": 1, "prices": [a, b]})
    assert len(rules) == 2


def test_validate_rejects_ambiguous_overlap_nonadjacent():
    a = _rule(id="a", effective_from="2026-06-01T00:00:00Z")
    b = _rule(id="b", effective_from="2026-07-01T00:00:00Z")
    c = _rule(id="c", effective_from="2026-06-01T00:00:00Z")  # dup of a's key+date, non-adjacent
    with pytest.raises(ip.ValidationError, match="ambiguous"):
        ip.validate({"version": 1, "prices": [a, b, c]})


import datetime as dt


def _now(y, m, d):
    return dt.datetime(y, m, d, 12, 0, 0, tzinfo=dt.timezone.utc)


def test_expand_emits_one_sample_per_day_per_key():
    rules = ip.validate({"version": 1, "prices": [_rule(effective_from="2026-06-01T00:00:00Z")]})
    samples = ip.expand_samples(rules, now=_now(2026, 6, 3))
    # 2026-06-01, 06-02, 06-03 -> 3 samples
    price_samples = [s for s in samples if s.metric == ip.PRICE_METRIC]
    assert len(price_samples) == 3
    assert {s.value for s in price_samples} == {1.25}
    ts_days = sorted({dt.datetime.utcfromtimestamp(s.ts_ms / 1000).date() for s in price_samples})
    assert ts_days == [dt.date(2026, 6, 1), dt.date(2026, 6, 2), dt.date(2026, 6, 3)]


def test_expand_steps_value_at_historical_change():
    a = _rule(id="a", effective_from="2026-06-01T00:00:00Z", usd_per_million=1.0)
    b = _rule(id="b", effective_from="2026-06-03T00:00:00Z", usd_per_million=2.0)
    rules = ip.validate({"version": 1, "prices": [a, b]})
    samples = [s for s in ip.expand_samples(rules, now=_now(2026, 6, 4)) if s.metric == ip.PRICE_METRIC]
    by_day = {dt.datetime.utcfromtimestamp(s.ts_ms / 1000).date(): s.value for s in samples}
    assert by_day[dt.date(2026, 6, 1)] == 1.0
    assert by_day[dt.date(2026, 6, 2)] == 1.0
    assert by_day[dt.date(2026, 6, 3)] == 2.0
    assert by_day[dt.date(2026, 6, 4)] == 2.0
    # one series only -> exactly one sample per day
    assert len(samples) == 4


def test_expand_price_sample_labels():
    rules = ip.validate({"version": 1, "prices": [_rule()]})
    s = [x for x in ip.expand_samples(rules, now=_now(2026, 6, 1)) if x.metric == ip.PRICE_METRIC][0]
    assert s.labels["client"] == "codex"
    assert s.labels["model"] == "gpt-5.5"
    assert s.labels["token_type"] == "input"
    assert s.labels["currency"] == "USD"
    assert "rule_id" not in s.labels  # rule_id is NOT on the joinable series


def test_expand_emits_rule_info_and_import_marker():
    rules = ip.validate({"version": 1, "prices": [_rule()]})
    samples = ip.expand_samples(rules, now=_now(2026, 6, 2))
    info = [s for s in samples if s.metric == ip.RULE_INFO_METRIC]
    assert len(info) == 1
    assert info[0].labels["rule_id"] == "r1"
    assert info[0].value == 1.0
    marker = [s for s in samples if s.metric == ip.IMPORT_TS_METRIC]
    assert len(marker) == 1
    assert marker[0].value == _now(2026, 6, 2).timestamp()


def test_expand_respects_max_days_cap():
    rules = ip.validate({"version": 1, "prices": [_rule(effective_from="2020-01-01T00:00:00Z")]})
    samples = [s for s in ip.expand_samples(rules, now=_now(2026, 6, 1), max_days=5)
               if s.metric == ip.PRICE_METRIC]
    assert len(samples) == 5  # capped to most recent 5 days


def test_render_prometheus_line_format():
    s = ip.Sample(
        metric=ip.PRICE_METRIC,
        labels={"client": "codex", "model": "gpt-5.5", "token_type": "input", "currency": "USD"},
        value=1.25,
        ts_ms=1780272000000,
    )
    text = ip.render_prometheus([s])
    line = text.strip()
    assert line.startswith(ip.PRICE_METRIC + "{")
    assert 'client="codex"' in line
    assert 'currency="USD"' in line
    assert line.endswith(" 1.25 1780272000000")


def test_render_prometheus_sorts_labels_and_escapes():
    s = ip.Sample(metric="m", labels={"b": "2", "a": 'x"y'}, value=1.0, ts_ms=1000)
    line = ip.render_prometheus([s]).strip()
    assert line == 'm{a="x\\"y",b="2"} 1.0 1000'


def test_render_prometheus_no_labels():
    s = ip.Sample(metric=ip.IMPORT_TS_METRIC, labels={}, value=42.0, ts_ms=1000)
    assert ip.render_prometheus([s]).strip() == "llm_price_import_timestamp_seconds 42.0 1000"


# --- client-optional (wildcard) rules ---

def test_validate_accepts_rule_without_client():
    r = _rule(match={"model": "glm-5.2", "token_type": "input"})
    rules = ip.validate({"version": 1, "prices": [r]})
    assert "client" not in rules[0].match
    assert rules[0].match["model"] == "glm-5.2"


def test_validate_rejects_missing_model():
    bad = _rule(match={"client": "codex", "token_type": "input"})  # no model
    with pytest.raises(ip.ValidationError, match="model"):
        ip.validate({"version": 1, "prices": [bad]})


def test_parse_clients_reads_and_dedupes():
    assert ip.parse_clients({"clients": ["claude_code", "codex", "claude_code"]}) == ["claude_code", "codex"]


def test_parse_clients_default_empty():
    assert ip.parse_clients({}) == []
    assert ip.parse_clients({"clients": None}) == []


def test_parse_clients_rejects_non_list():
    with pytest.raises(ip.ValidationError, match="clients"):
        ip.parse_clients({"clients": "codex"})


def test_expand_wildcard_expands_to_each_client():
    r = _rule(match={"model": "glm-5.2", "token_type": "input"}, effective_from="2026-06-01T00:00:00Z")
    rules = ip.validate({"version": 1, "prices": [r]})
    samples = [s for s in ip.expand_samples(rules, now=_now(2026, 6, 1),
                                            clients=["claude_code", "codex"])
               if s.metric == ip.PRICE_METRIC]
    assert {s.labels["client"] for s in samples} == {"claude_code", "codex"}
    assert all(s.labels["model"] == "glm-5.2" for s in samples)
    assert len(samples) == 2  # one day x two clients


def test_expand_wildcard_explicit_rule_takes_precedence():
    wild = _rule(id="w", match={"model": "glm-5.2", "token_type": "input"}, usd_per_million=1.40)
    explicit = _rule(id="e", match={"client": "codex", "model": "glm-5.2", "token_type": "input"},
                     usd_per_million=9.99)
    rules = ip.validate({"version": 1, "prices": [wild, explicit]})
    samples = [s for s in ip.expand_samples(rules, now=_now(2026, 6, 1),
                                            clients=["claude_code", "codex"])
               if s.metric == ip.PRICE_METRIC]
    by_client = {s.labels["client"]: s.value for s in samples}
    assert by_client["codex"] == 9.99        # explicit wins
    assert by_client["claude_code"] == 1.40  # wildcard fills the rest
    assert len(samples) == 2


def test_expand_wildcard_without_clients_list_errors():
    r = _rule(match={"model": "glm-5.2", "token_type": "input"})
    rules = ip.validate({"version": 1, "prices": [r]})
    with pytest.raises(ip.ValidationError, match="clients"):
        ip.expand_samples(rules, now=_now(2026, 6, 1), clients=[])
