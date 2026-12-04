#!/usr/bin/env python3
"""FLOP Testnet telemetry & opportunity watcher (3-hour Discord report ready).

Monitors:
1. On-chain head block & global Voucher supply/holder growth (dilution speed)
2. Personal wallet Voucher balance & estimated Genesis FLOP share
3. Faucet `/limits` pool status + Miner/Validator sponsor capacity
4. Gateway model supply counts (tracks underserved blue-ocean models)
5. Official `flop-labs` GitHub org repositories

Logs snapshots to `data/flop_testnet/watch_log.jsonl` and posts either
diff-only alerts or full periodic summaries (`--always-notify`) to
`ALERT_WEBHOOK_URL`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flop_testnet.config import (
    DATA_DIR,
    GITHUB_ORG_REPOS_URL,
    TESTNET_HTTP_RPC,
    WATCH_LOG_PATH,
    WATCH_STATE_PATH,
)
from flop_testnet.onchain import (
    fetch_chain_status,
    fetch_gateway_models,
    fetch_global_voucher_stats,
    http_get_json,
)

TRACKED_MODELS = (
    "qwen/qwen3-32b-fp8",
    "qwen/qwen2.5-coder-7b-instruct",
    "qwen/qwen3-30b-a3b-fp8",
    "qwen/qwen3-8b",
)


def fetch_github_repos() -> list[str]:
    repos = http_get_json(GITHUB_ORG_REPOS_URL)
    return sorted(r["name"] for r in repos if isinstance(r, dict) and "name" in r)


def summarize_model_counts(models_payload: dict[str, Any]) -> dict[str, int]:
    items = (
        models_payload.get("sources", {})
        .get("gateway", {})
        .get("data", {})
        .get("data", [])
    )
    counts: dict[str, int] = {}
    for it in items:
        mid = it.get("id")
        ps = (it.get("x-flop") or {}).get("price_sources") or []
        if mid:
            counts[mid] = len(ps)
    return counts


def collect_snapshot(
    rpc_url: str = TESTNET_HTTP_RPC, address: str | None = None
) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "chain": fetch_chain_status(rpc_url=rpc_url),
    }
    try:
        snap["vouchers"] = fetch_global_voucher_stats(rpc_url=rpc_url, my_address=address)
    except Exception as exc:
        snap["vouchers_error"] = str(exc)

    try:
        snap["model_miners"] = summarize_model_counts(fetch_gateway_models())
    except Exception as exc:
        snap["model_miners_error"] = str(exc)

    try:
        snap["github_repos"] = fetch_github_repos()
    except Exception as exc:
        snap["github_repos_error"] = str(exc)

    return snap


def diff_snapshots(prev: dict[str, Any] | None, curr: dict[str, Any]) -> list[str]:
    """Return human-readable high-signal alerts between previous and current snapshot."""
    if not prev:
        return ["INITIAL_SNAPSHOT: FLOP Testnet watcher initialized."]

    alerts: list[str] = []

    # 1. New GitHub repositories under flop-labs
    prev_repos = set(prev.get("github_repos") or [])
    curr_repos = set(curr.get("github_repos") or [])
    added_repos = sorted(curr_repos - prev_repos)
    if added_repos:
        alerts.append(f"NEW_GH_REPOS: {', '.join(added_repos)}")

    # 2. Validator automatic onboarding reopened
    prev_val = (
        prev.get("chain", {})
        .get("faucet_limits", {})
        .get("sponsor", {})
        .get("validator", {})
        .get("automatic", {})
        .get("open")
    )
    curr_val = (
        curr.get("chain", {})
        .get("faucet_limits", {})
        .get("sponsor", {})
        .get("validator", {})
        .get("automatic", {})
        .get("open")
    )
    if prev_val is False and curr_val is True:
        alerts.append("VALIDATOR_SPONSOR_REOPENED: automatic validator sponsorship is now OPEN!")

    # 3. Faucet daily cap / agent pool limit changes
    prev_lim = prev.get("chain", {}).get("faucet_limits")
    curr_lim = curr.get("chain", {}).get("faucet_limits")
    if isinstance(prev_lim, dict) and isinstance(curr_lim, dict):
        p_cap = prev_lim.get("faucet", {}).get("agent", {}).get("rolling24HourCapFlop")
        c_cap = curr_lim.get("faucet", {}).get("agent", {}).get("rolling24HourCapFlop")
        if p_cap != c_cap:
            alerts.append(f"FAUCET_DAILY_CAP_CHANGED: {p_cap} -> {c_cap} FLOP")
        elif prev_lim.get("daily") != curr_lim.get("daily"):
            alerts.append("FAUCET_LIMITS_CHANGED: faucet /limits payload changed")

    # 4. Personal voucher balance & global holder milestones + Block Reward activation
    prev_g = prev.get("vouchers", {}).get("global", {})
    curr_g = curr.get("vouchers", {}).get("global", {})
    for slug in ("agent_compute", "miner_inference", "miner_block_reward"):
        pb = prev_g.get(slug, {}).get("my_balance")
        cb = curr_g.get(slug, {}).get("my_balance")
        if pb is not None and cb is not None and pb != cb:
            share = curr_g.get(slug, {}).get("my_share_pct", "?")
            alerts.append(f"VOUCHER_UPDATED[{slug}]: {pb} -> {cb} (share {share})")

        ph = prev_g.get(slug, {}).get("holders")
        ch = curr_g.get(slug, {}).get("holders")
        if slug == "miner_block_reward" and ph == 0 and isinstance(ch, int) and ch > 0:
            alerts.append(f"BLOCK_REWARD_ACTIVATED: miner_block_reward holders={ch}!")
        elif isinstance(ph, int) and isinstance(ch, int) and (ch // 500) > (ph // 500):
            alerts.append(f"GLOBAL_HOLDERS_MILESTONE[{slug}]: {ph} -> {ch}")

    return alerts


def format_discord_report(curr: dict[str, Any], alerts: list[str]) -> str:
    chain = curr.get("chain", {})
    head = chain.get("head_block", "?")
    fl = chain.get("faucet_limits") or {}
    miner_sp = fl.get("sponsor", {}).get("miner", {})
    miner_cap = miner_sp.get("capacity", {})
    val_sp = fl.get("sponsor", {}).get("validator", {})
    val_status = val_sp.get("status", "?")

    vg = curr.get("vouchers", {}).get("global", {})
    ac = vg.get("agent_compute", {})
    mi = vg.get("miner_inference", {})
    mb = vg.get("miner_block_reward", {})

    lines = [
        f"**[FLOP Testnet 3h Report]** Block `{head}`",
        (
            f"- **Agent Voucher**: total `{ac.get('total_supply', '?')}` "
            f"({ac.get('holders', '?')} holders) | **Mine**: `{ac.get('my_balance', 'n/a')}` "
            f"({ac.get('my_share_pct', 'n/a')})"
        ),
        (
            f"- **Miner Inf Voucher**: total `{mi.get('total_supply', '?')}` "
            f"({mi.get('holders', '?')} earners) | **Block Reward**: `{mb.get('total_supply', '?')}` "
            f"({mb.get('holders', '?')} earners)"
        ),
        (
            f"- **Sponsors**: Miner active `{miner_cap.get('active', '?')}/{miner_cap.get('max', '?')}` "
            f"(daily new `{miner_sp.get('dailyNewSponsorships', {}).get('used', '?')}/"
            f"{miner_sp.get('dailyNewSponsorships', {}).get('limit', '?')}`) | Validator `{val_status}`"
        ),
    ]

    mm = curr.get("model_miners") or {}
    if mm:
        m_parts = [f"`{m.split('/')[-1]}`:{mm.get(m, '?')}" for m in TRACKED_MODELS]
        lines.append("- **Model Miners**: " + " / ".join(m_parts))

    if alerts:
        lines.append("**Alerts:**")
        for a in alerts[:10]:
            lines.append(f"  - {a}")

    return "\n".join(lines)[:1950]


def send_webhook(message: str, webhook_url: str) -> None:
    if not message or not webhook_url:
        return
    payload = json.dumps({"content": message}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "flop-testnet-watch/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15.0):
        pass


def load_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FLOP Testnet telemetry watcher")
    parser.add_argument("--rpc", default=TESTNET_HTTP_RPC)
    parser.add_argument(
        "--address",
        default=os.environ.get("FLOP_TESTNET_ADDRESS"),
        help="Optional SS58 address to monitor personal Voucher balance",
    )
    parser.add_argument("--state-file", default=str(WATCH_STATE_PATH))
    parser.add_argument("--log-file", default=str(WATCH_LOG_PATH))
    parser.add_argument(
        "--always-notify",
        action="store_true",
        help="Send periodic summary report to Discord webhook even when no diff alert fired",
    )
    parser.add_argument("--no-webhook", action="store_true")
    args = parser.parse_args(argv)

    state_path = Path(args.state_file)
    log_path = Path(args.log_file)
    prev = load_state(state_path)
    curr = collect_snapshot(rpc_url=args.rpc, address=args.address)
    alerts = diff_snapshots(prev, curr)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"snapshot": curr, "alerts": alerts}, ensure_ascii=False) + "\n")
    save_state(state_path, curr)

    webhook_url = "" if args.no_webhook else os.environ.get("ALERT_WEBHOOK_URL", "")
    if webhook_url and (alerts or args.always_notify):
        try:
            send_webhook(format_discord_report(curr, alerts), webhook_url)
        except Exception as exc:
            print(f"WARN: webhook delivery failed: {exc}", file=sys.stderr)

    print(
        json.dumps(
            {
                "alerts": alerts,
                "head_block": curr["chain"].get("head_block"),
                "model_miners": curr.get("model_miners"),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
