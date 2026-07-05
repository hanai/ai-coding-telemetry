#!/usr/bin/env python3
"""Import AI token price history into VictoriaMetrics.

Pure functions: load_price_file, validate, expand_samples, render_prometheus.
Side effects: push/delete via the victoriametrics container (or --vm-url).
"""
from __future__ import annotations
import argparse
import datetime as dt
from dataclasses import dataclass, field

PRICE_METRIC = "llm_token_price_usd_per_million"
RULE_INFO_METRIC = "llm_token_price_rule_info"
IMPORT_TS_METRIC = "llm_price_import_timestamp_seconds"
KNOWN_TOKEN_TYPES = {"input", "output", "cache_read", "cache_write", "reasoning_output"}
# `client` is optional: a rule that omits it is a wildcard expanded to every client
# in the top-level `clients:` list (see _expand_client_wildcards). Only model and
# token_type are intrinsically required.
REQUIRED_MATCH_KEYS = ("model", "token_type")


class ValidationError(Exception):
    pass


@dataclass
class Rule:
    id: str
    match: dict
    effective_from: dt.datetime  # tz-aware UTC
    usd_per_million: float

    def key(self) -> tuple:
        """Pricing-key identity: all match labels (sorted), excluding nothing.

        Two rules with the same key but different effective_from form a stepped
        series; same key AND same effective_from is ambiguous.
        """
        return tuple(sorted(self.match.items()))


def load_price_file(path: str) -> dict:
    import yaml

    # Keep ISO timestamps as raw strings so validate()/_parse_utc() can apply the
    # strict UTC checks; otherwise PyYAML implicitly resolves them to datetime.
    class _NoDatesLoader(yaml.SafeLoader):
        pass

    _NoDatesLoader.yaml_implicit_resolvers = {
        ch: [(tag, regexp) for tag, regexp in resolvers
             if tag != "tag:yaml.org,2002:timestamp"]
        for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    with open(path) as f:
        return yaml.load(f, Loader=_NoDatesLoader)


def _parse_utc(value) -> dt.datetime:
    if not isinstance(value, str):
        raise ValidationError(f"effective_from must be an ISO 8601 UTC string, got {value!r}")
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(v)
    except ValueError:
        raise ValidationError(f"effective_from is not ISO 8601 UTC: {value!r}")
    if parsed.tzinfo is None or parsed.utcoffset() != dt.timedelta(0):
        raise ValidationError(f"effective_from must be ISO 8601 UTC (e.g. 2026-06-01T00:00:00Z): {value!r}")
    return parsed.astimezone(dt.timezone.utc)


def validate(doc: dict) -> list[Rule]:
    if not isinstance(doc, dict) or "prices" not in doc:
        raise ValidationError("price file must be a mapping with a 'prices' list")
    rules: list[Rule] = []
    seen_ids: set[str] = set()
    seen_keys: dict[tuple, set[dt.datetime]] = {}
    for raw in doc["prices"]:
        rid = raw.get("id")
        if not rid or not isinstance(rid, str):
            raise ValidationError(f"every rule needs a stable string id: {raw!r}")
        if rid in seen_ids:
            raise ValidationError(f"duplicate id: {rid}")
        seen_ids.add(rid)

        match = raw.get("match")
        if not isinstance(match, dict):
            raise ValidationError(f"rule {rid}: match must be a mapping")
        for k in REQUIRED_MATCH_KEYS:
            if not match.get(k):
                raise ValidationError(f"rule {rid}: match.{k} is required")
        tt = match["token_type"]
        if tt not in KNOWN_TOKEN_TYPES and not tt.startswith("custom:"):
            raise ValidationError(
                f"rule {rid}: unknown token type {tt!r} "
                f"(known: {sorted(KNOWN_TOKEN_TYPES)} or custom:<raw>)"
            )

        price = raw.get("usd_per_million")
        if not isinstance(price, (int, float)) or isinstance(price, bool):
            raise ValidationError(f"rule {rid}: usd_per_million must be numeric")
        if price < 0:
            raise ValidationError(f"rule {rid}: usd_per_million must be non-negative")

        eff = _parse_utc(raw.get("effective_from"))
        rule = Rule(id=rid, match=dict(match), effective_from=eff, usd_per_million=float(price))

        if eff in seen_keys.get(rule.key(), set()):
            raise ValidationError(
                f"rule {rid}: ambiguous overlap — another rule has the same match key "
                f"and the same effective_from {raw.get('effective_from')}"
            )
        seen_keys.setdefault(rule.key(), set()).add(eff)
        rules.append(rule)
    return rules


def parse_clients(doc: dict) -> list[str]:
    """Read the optional top-level `clients:` list (the universe for wildcard rules).

    A price rule that omits `match.client` is expanded to one series per client in
    this list (see _expand_client_wildcards). Returns [] when not present.
    """
    raw = doc.get("clients", [])
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or not all(isinstance(c, str) and c for c in raw):
        raise ValidationError("top-level 'clients' must be a list of non-empty strings")
    out: list[str] = []
    for c in raw:
        if c not in out:
            out.append(c)
    return out


def _expand_client_wildcards(rules: list[Rule], clients: list[str]) -> list[Rule]:
    """Expand client-less (wildcard) rules to one rule per client in `clients`.

    Precedence: if an explicit rule already covers a (client, model, token_type[,
    selectors]) match, the wildcard is skipped for that client so the join stays
    one-to-one. (Wildcard and explicit rules are not merged into a single stepped
    series across effective_from; an explicit rule fully owns its client+key.)
    """
    explicit_match_keys = {
        tuple(sorted(r.match.items())) for r in rules if "client" in r.match
    }
    out: list[Rule] = []
    for r in rules:
        if "client" in r.match:
            out.append(r)
            continue
        if not clients:
            raise ValidationError(
                f"rule {r.id}: match omits 'client' but no top-level 'clients' list "
                f"is defined to expand it to"
            )
        for c in clients:
            synth_match = dict(r.match)
            synth_match["client"] = c
            if tuple(sorted(synth_match.items())) in explicit_match_keys:
                continue  # an explicit rule wins for this client+key
            out.append(Rule(id=r.id, match=synth_match,
                            effective_from=r.effective_from,
                            usd_per_million=r.usd_per_million))
    return out


@dataclass
class Sample:
    metric: str
    labels: dict
    value: float
    ts_ms: int


def _day_floor(d: dt.datetime) -> dt.datetime:
    return d.astimezone(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def expand_samples(rules: list[Rule], now: dt.datetime, max_days: int = 400,
                   clients: list[str] | None = None) -> list[Sample]:
    """Expand validated rules into VM samples.

    Client-less (wildcard) rules are first expanded to one rule per `clients` entry.
    Then emits, per pricing key, one continuous daily-stepped PRICE_METRIC series; plus
    a RULE_INFO_METRIC sample per rule at its effective_from; plus a single import marker.
    """
    rules = _expand_client_wildcards(rules, clients or [])
    now = now.astimezone(dt.timezone.utc)
    now_floor = _day_floor(now)
    samples: list[Sample] = []

    # Group rules by pricing key (all match labels).
    by_key: dict[tuple, list[Rule]] = {}
    for r in rules:
        by_key.setdefault(r.key(), []).append(r)

    for key, key_rules in by_key.items():
        key_rules = sorted(key_rules, key=lambda r: r.effective_from)
        start = _day_floor(key_rules[0].effective_from)
        # Build the full day list, then cap to the most recent max_days.
        days = []
        cur = start
        while cur <= now_floor:
            days.append(cur)
            cur = cur + dt.timedelta(days=1)
        if len(days) > max_days:
            dropped = len(days) - max_days
            print(f"[warn] key {dict(key)}: capping {len(days)} days to most recent "
                  f"{max_days} (dropped {dropped} oldest days)")
            days = days[-max_days:]

        labels = dict(key_rules[0].match)
        labels["currency"] = "USD"
        for day in days:
            active = None
            for r in key_rules:
                if _day_floor(r.effective_from) <= day:
                    active = r
                else:
                    break
            if active is None:
                continue
            samples.append(Sample(
                metric=PRICE_METRIC,
                labels=dict(labels),
                value=active.usd_per_million,
                ts_ms=int(day.timestamp() * 1000),
            ))

    # Rule info (traceability; never joined into cost).
    for r in rules:
        info_labels = dict(r.match)
        info_labels["currency"] = "USD"
        info_labels["rule_id"] = r.id
        samples.append(Sample(
            metric=RULE_INFO_METRIC,
            labels=info_labels,
            value=1.0,
            ts_ms=int(_day_floor(r.effective_from).timestamp() * 1000),
        ))

    # Import freshness marker.
    samples.append(Sample(
        metric=IMPORT_TS_METRIC,
        labels={},
        value=now.timestamp(),
        ts_ms=int(now.timestamp() * 1000),
    ))
    return samples


def _escape(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_prometheus(samples: list[Sample]) -> str:
    """Render samples in Prometheus exposition format with explicit ms timestamps."""
    lines = []
    for s in samples:
        if s.labels:
            inner = ",".join(f'{k}="{_escape(v)}"' for k, v in sorted(s.labels.items()))
            head = f"{s.metric}{{{inner}}}"
        else:
            head = s.metric
        lines.append(f"{head} {s.value} {s.ts_ms}")
    return "\n".join(lines) + "\n"


import subprocess

DELETE_MATCHERS = [PRICE_METRIC, RULE_INFO_METRIC, IMPORT_TS_METRIC]


def _docker_post(container: str, path: str, body: str):
    # Stream body into the container and POST it from inside (VM listens on 127.0.0.1:8428).
    cmd = ["docker", "exec", "-i", container, "sh", "-c",
           f"cat > /tmp/vm_import.txt && wget -qO- --post-file=/tmp/vm_import.txt "
           f"'http://127.0.0.1:8428{path}'"]
    subprocess.run(cmd, input=body.encode(), check=True)


def _docker_get(container: str, path: str):
    cmd = ["docker", "exec", container, "wget", "-qO-", f"http://127.0.0.1:8428{path}"]
    subprocess.run(cmd, check=True)


def _http_post(url: str, path: str, body: str):
    import urllib.request
    req = urllib.request.Request(url.rstrip("/") + path, data=body.encode(),
                                 method="POST")
    urllib.request.urlopen(req).read()


def _http_get(url: str, path: str):
    import urllib.request
    urllib.request.urlopen(url.rstrip("/") + path).read()


def delete_price_series(*, container=None, vm_url=None):
    qs = "".join(f"match[]={{__name__=%22{m}%22}}&" for m in DELETE_MATCHERS).rstrip("&")
    path = f"/api/v1/admin/tsdb/delete_series?{qs}"
    if vm_url:
        _http_get(vm_url, path)
    else:
        _docker_get(container, path)


def push_samples(text, *, container=None, vm_url=None):
    path = "/api/v1/import/prometheus"
    if vm_url:
        _http_post(vm_url, path, text)
    else:
        _docker_post(container, path, text)


def main(argv=None):
    p = argparse.ArgumentParser(description="Import AI price history into VictoriaMetrics.")
    p.add_argument("--prices", default="pricing/prices.yaml")
    p.add_argument("--rebuild", action="store_true",
                   help="delete existing price series before importing")
    p.add_argument("--dry-run", action="store_true",
                   help="print exposition text; do not touch VM")
    p.add_argument("--vm-container", default="victoriametrics")
    p.add_argument("--vm-url", default=None,
                   help="direct VM base URL (bypasses docker exec)")
    p.add_argument("--max-days", type=int, default=400)
    args = p.parse_args(argv)

    doc = load_price_file(args.prices)
    rules = validate(doc)
    clients = parse_clients(doc)
    now = dt.datetime.now(dt.timezone.utc)
    samples = expand_samples(rules, now=now, max_days=args.max_days, clients=clients)
    text = render_prometheus(samples)

    if args.dry_run:
        print(text, end="")
        print(f"[dry-run] {len(rules)} rules -> {len(samples)} samples", flush=True)
        return

    transport = {"vm_url": args.vm_url} if args.vm_url else {"container": args.vm_container}
    if args.rebuild:
        print("[import] deleting existing price series...")
        delete_price_series(**transport)
    print(f"[import] pushing {len(samples)} samples from {len(rules)} rules...")
    push_samples(text, **transport)
    print("[import] done.")


if __name__ == "__main__":  # pragma: no cover
    main()
