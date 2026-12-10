#!/usr/bin/env python3
"""Safe Agent operations wrapper for FLOP Network Testnet (`@flop-labs/cli`).

Enforces:
- Isolated Testnet keystore (`~/.config/flop-testnet/wallet.json`), never touching
  production keys or `~/.config/flop-technocore/identity.json`.
- Anti-Sybil guardrails: warns/blocks self-mining flags, verifies real spend
  before rollover, and logs all actions with on-chain Voucher verification.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from flop_testnet.config import (
    CONFIG_DIR,
    DATA_DIR,
    DEFAULT_DAILY_BUDGET_FLOP,
    DEFAULT_MAX_CHANNEL_FLOP,
    DEFAULT_TOP_UP_FLOP,
    FAUCET_LIMITS_URL,
    KEYSTORE_PATH,
    OPS_LOG_PATH,
    TESTNET_GATEWAY_URL,
    TESTNET_HTTP_RPC,
    TESTNET_WS_RPC,
)
from flop_testnet.onchain import (
    fetch_account_vouchers,
    fetch_global_voucher_stats,
    http_get_json,
)


def _append_log(event: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), **event}
    with OPS_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _resolve_flop_cmd() -> list[str]:
    flop_bin = shutil.which("flop")
    if flop_bin:
        return [flop_bin]
    for candidate in (
        Path.home() / ".npm-global" / "bin" / "flop",
        Path.home() / ".local" / "bin" / "flop",
        Path("/usr/local/bin/flop"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate)]
    npx_bin = shutil.which("npx")
    if npx_bin:
        return [npx_bin, "--yes", "--package", "@flop-labs/cli", "flop"]
    raise RuntimeError(
        "Neither `flop` nor `npx` found in PATH. Install Node.js 22+ and run: "
        "npm install --global @flop-labs/cli"
    )


def _ensure_password_env(env_name: str) -> None:
    if not os.environ.get(env_name):
        raise RuntimeError(
            f"Environment variable `{env_name}` is not set. "
            f"Export a strong passphrase before running key/wallet commands: "
            f"export {env_name}='...'"
        )


def cmd_init_wallet(args: argparse.Namespace) -> int:
    _ensure_password_env(args.password_env)
    keystore = Path(args.keystore)
    if keystore.exists() and not args.force:
        print(
            f"Keystore already exists at {keystore}. Refusing to overwrite (pass --force to override).",
            file=sys.stderr,
        )
        return 1

    keystore.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(keystore.parent, 0o700)

    cmd = _resolve_flop_cmd() + [
        "keys",
        "generate",
        "--out",
        str(keystore),
        "--password-env",
        args.password_env,
    ]
    if args.dry_run:
        print("DRY_RUN:", " ".join(cmd))
        return 0

    proc = subprocess.run(cmd, check=False, text=True, capture_output=True)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    if proc.returncode == 0 and keystore.exists():
        os.chmod(keystore, 0o600)
        _append_log({"action": "init_wallet", "keystore": str(keystore), "ok": True})
    return proc.returncode


def cmd_faucet_status(args: argparse.Namespace) -> int:
    limits = http_get_json(FAUCET_LIMITS_URL)
    out: dict[str, Any] = {"faucet_limits": limits}
    if args.address:
        out["vouchers"] = fetch_account_vouchers(args.address, rpc_url=args.rpc)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


_RETRY_AFTER_RE = re.compile(r"retry\s+(?:after|in)\s+(\d+)\s*s", re.IGNORECASE)
_NEXT_NONCE_RE = re.compile(r"--nonce\s+(\d+)")


def parse_faucet_busy_retry(stderr: str) -> tuple[int, str | None] | None:
    """Parse transient Faucet errors (HTTP 503 faucet_busy or Cloudflare HTML) for retry."""
    is_busy = "503" in stderr or "faucet_busy" in stderr
    is_cf_html = "cf-error-details" in stderr or "</html>" in stderr.lower()
    if not is_busy and not is_cf_html:
        return None
    m_nonce = _NEXT_NONCE_RE.search(stderr)
    next_nonce = m_nonce.group(1) if m_nonce else None
    if is_cf_html and not is_busy:
        # Workaround for flop-labs/network#2754 (CLI misclassifies Cloudflare HTML as 3600s)
        return 20, next_nonce
    m_wait = _RETRY_AFTER_RE.search(stderr)
    wait_s = int(m_wait.group(1)) if m_wait else 10
    return max(2, min(wait_s, 120)), next_nonce


def cmd_faucet_claim(args: argparse.Namespace) -> int:
    _ensure_password_env(args.password_env)
    keystore = Path(args.keystore)
    if not keystore.exists() and not args.dry_run:
        raise RuntimeError(f"Keystore not found: {keystore}. Run `init-wallet` first.")

    base_cmd = _resolve_flop_cmd() + [
        "--network",
        "testnet",
        "--keystore",
        str(keystore),
        "--password-env",
        args.password_env,
        "faucet",
        "request",
        args.address,
    ]
    if args.dry_run:
        print("DRY_RUN:", " ".join(base_cmd))
        return 0

    nonce: str | None = args.nonce
    max_attempts = max(1, args.max_retries + 1)
    last_rc = 1

    for attempt in range(1, max_attempts + 1):
        cmd = list(base_cmd)
        if nonce:
            cmd += ["--nonce", str(nonce)]

        proc = subprocess.run(cmd, check=False, text=True, capture_output=True)
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        last_rc = proc.returncode
        _append_log(
            {
                "action": "faucet_claim",
                "attempt": attempt,
                "nonce": nonce,
                "address": args.address,
                "returncode": proc.returncode,
                "stdout_tail": proc.stdout[-500:],
                "stderr_tail": proc.stderr[-500:],
            }
        )
        if proc.returncode == 0:
            return 0

        retry_info = parse_faucet_busy_retry(proc.stderr)
        if retry_info is None or attempt >= max_attempts:
            return proc.returncode

        wait_s, next_nonce = retry_info
        nonce = next_nonce
        print(
            f"[faucet-claim] queue busy (attempt {attempt}/{max_attempts}); "
            f"retrying in {wait_s}s with nonce={nonce}...",
            file=sys.stderr,
        )
        time.sleep(wait_s)

    return last_rc


def pick_independent_miner(
    model_id: str | None = None,
    models_cache_path: Path | None = None,
    exclude_addresses: set[str] | None = None,
) -> tuple[str, str]:
    """Select a random independent miner (miner_address, model_id) from last_models.json.

    Never selects any address listed in `exclude_addresses` or `FLOP_MY_MINER_ADDRESSES`
    to strictly prevent self-mining.
    """
    cache = models_cache_path or (DATA_DIR / "last_models.json")
    if not cache.exists():
        raise RuntimeError(
            f"Models cache not found at {cache}. Run `python3 -m flop_testnet.onchain models` first."
        )
    excluded = set(exclude_addresses or set())
    env_excl = os.environ.get("FLOP_MY_MINER_ADDRESSES", "")
    for item in env_excl.split(","):
        if item.strip():
            excluded.add(item.strip())

    payload = json.loads(cache.read_text(encoding="utf-8"))
    models = payload.get("sources", {}).get("gateway", {}).get("data", {}).get("data", [])
    candidates: list[tuple[str, str]] = []
    for entry in models:
        mid = entry.get("id")
        if model_id and mid != model_id:
            continue
        for ps in (entry.get("x-flop") or {}).get("price_sources") or []:
            addr = ps.get("miner_address")
            if addr and addr not in excluded:
                candidates.append((addr, mid))
    if not candidates:
        raise RuntimeError(
            f"No eligible independent miners found in {cache} for model={model_id!r}."
        )
    return random.choice(candidates)


def cmd_launch_agent(args: argparse.Namespace) -> int:
    """Launch Claude Code or Codex routed through FLOP Testnet with budget caps."""
    _ensure_password_env(args.password_env)
    keystore = Path(args.keystore)
    if not keystore.exists() and not args.dry_run:
        raise RuntimeError(f"Keystore not found: {keystore}. Run `init-wallet` first.")

    miner_addr = args.miner
    model_id = args.model
    if miner_addr and not args.ack_independent_miner:
        raise RuntimeError(
            "ANTI-SYBIL GUARD: Pinning `--miner` is blocked unless `--ack-independent-miner` "
            "is explicitly passed. Self-mining is strictly banned on Testnet and causes disqualification."
        )
    if not miner_addr and args.auto_pick_miner:
        miner_addr, picked_model = pick_independent_miner(model_id=model_id)
        model_id = model_id or picked_model
        print(
            f"[auto-pick] Selected independent miner {miner_addr} for model {model_id}",
            file=sys.stderr,
        )

    before_bal = None
    if args.address and not args.dry_run:
        try:
            before_bal = Decimal(
                fetch_account_vouchers(args.address, rpc_url=args.rpc)["vouchers"][
                    "agent_compute"
                ]["balance"]
            )
        except Exception:
            before_bal = None

    cmd = _resolve_flop_cmd() + [
        "--network",
        "testnet",
        "--keystore",
        str(keystore),
        "--password-env",
        args.password_env,
        "launch",
        args.agent,
        "--pay",
        args.pay,
        "--budget-flop",
        str(args.budget_flop),
        "--max-channel-flop",
        str(args.max_channel_flop),
        "--top-up-flop",
        str(args.top_up_flop),
    ]
    if args.gateway:
        cmd += ["--gateway", args.gateway]
    if miner_addr:
        cmd += ["--miner", miner_addr]
    if args.endpoint:
        cmd += ["--endpoint", args.endpoint]
    if model_id:
        cmd += ["--model", model_id]

    if args.dry_run:
        print("DRY_RUN:", " ".join(cmd))
        return 0

    proc = subprocess.run(cmd, check=False)

    after_bal = None
    delta = None
    if args.address:
        try:
            after_bal = Decimal(
                fetch_account_vouchers(args.address, rpc_url=args.rpc)["vouchers"][
                    "agent_compute"
                ]["balance"]
            )
            if before_bal is not None:
                delta = after_bal - before_bal
        except Exception:
            after_bal = None

    _append_log(
        {
            "action": f"launch_{args.agent}",
            "address": args.address,
            "budget_flop": args.budget_flop,
            "returncode": proc.returncode,
            "agent_voucher_before": str(before_bal) if before_bal is not None else None,
            "agent_voucher_after": str(after_bal) if after_bal is not None else None,
            "agent_voucher_delta": str(delta) if delta is not None else None,
        }
    )
    if delta is not None:
        print(
            f"[on-chain verify] Agent Compute Voucher delta: +{delta} (total: {after_bal})",
            file=sys.stderr,
        )
    return proc.returncode


def cmd_session_run(args: argparse.Namespace) -> int:
    """Run a single verified inference session via `flop session run` and verify on-chain Voucher."""
    _ensure_password_env(args.password_env)
    keystore = Path(args.keystore)
    if not keystore.exists() and not args.dry_run:
        raise RuntimeError(f"Keystore not found: {keystore}. Run `init-wallet` first.")

    excluded = {
        x.strip() for x in os.environ.get("FLOP_MY_MINER_ADDRESSES", "").split(",") if x.strip()
    }
    if args.miner in excluded:
        raise RuntimeError(
            "ANTI-SYBIL GUARD: Target `--miner` is listed in FLOP_MY_MINER_ADDRESSES. "
            "Self-mining is banned on Testnet."
        )

    before_bal = None
    if args.address and not args.dry_run:
        try:
            before_bal = Decimal(
                fetch_account_vouchers(args.address, rpc_url=args.rpc)["vouchers"][
                    "agent_compute"
                ]["balance"]
            )
        except Exception:
            before_bal = None

    ws_rpc = args.rpc
    if ws_rpc.startswith("https://"):
        ws_rpc = TESTNET_WS_RPC

    cmd = _resolve_flop_cmd() + [
        "--network",
        "testnet",
        "--rpc",
        ws_rpc,
        "--rpc-timeout",
        "30000",
        "--keystore",
        str(keystore),
        "--password-env",
        args.password_env,
        "session",
        "run",
        "--via",
        args.via,
        "--miner",
        args.miner,
        "--endpoint",
        args.endpoint,
        "--model",
        args.model,
        "--max-flop",
        str(args.max_flop),
        "--max-tokens",
        str(args.max_tokens),
        "--prompt",
        args.prompt,
        "--json",
    ]
    if args.dry_run:
        print("DRY_RUN:", " ".join(cmd))
        return 0

    proc = subprocess.run(cmd, check=False, text=True, capture_output=True)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)

    after_bal = None
    delta = None
    if args.address:
        try:
            after_bal = Decimal(
                fetch_account_vouchers(args.address, rpc_url=args.rpc)["vouchers"][
                    "agent_compute"
                ]["balance"]
            )
            if before_bal is not None:
                delta = after_bal - before_bal
        except Exception:
            after_bal = None

    _append_log(
        {
            "action": "session_run",
            "address": args.address,
            "miner": args.miner,
            "model": args.model,
            "max_flop": args.max_flop,
            "returncode": proc.returncode,
            "agent_voucher_before": str(before_bal) if before_bal is not None else None,
            "agent_voucher_after": str(after_bal) if after_bal is not None else None,
            "agent_voucher_delta": str(delta) if delta is not None else None,
            "stdout_tail": proc.stdout[-500:],
            "stderr_tail": proc.stderr[-500:],
        }
    )
    if delta is not None:
        print(
            f"[on-chain verify] Agent Compute Voucher delta: +{delta} (total: {after_bal})",
            file=sys.stderr,
        )
    return proc.returncode


_ISSUE_1884_COMMENTS_URL = (
    "https://api.github.com/repos/flop-labs/network/issues/1884/comments?per_page=100"
)
_SS58_RE = re.compile(r"\b(5[1-9A-HJ-NP-Za-km-z]{46,48})\b")
_HTTPS_URL_RE = re.compile(r"(https://[A-Za-z0-9._-]+(?::\d+)?(?:/[A-Za-z0-9._/-]*)?)")
_MODEL_SLUG_RE = re.compile(r"\b(qwen/[a-z0-9._-]+)\b", re.IGNORECASE)


def extract_miner_offers_from_text(text: str) -> list[dict[str, str]]:
    """Extract (miner, endpoint, model) tuples from issue comment text."""
    miners = _SS58_RE.findall(text)
    urls = [
        u.rstrip(".,);`\"'")
        for u in _HTTPS_URL_RE.findall(text)
        if not any(
            skip in u.lower()
            for skip in (
                "github.com",
                "flop.finance",
                "docs.flop.network",
                "testnet.flop.network",
                "faucet.flop.network",
                "flopscan.io",
            )
        )
    ]
    models = _MODEL_SLUG_RE.findall(text)
    if not miners or not urls:
        return []
    model = models[0].lower() if models else "qwen/qwen3-8b"
    out: list[dict[str, str]] = []
    for m_addr, ep in zip(miners, urls):
        out.append({"miner": m_addr, "endpoint": ep, "model": model})
    return out


def check_miner_endpoint_health(endpoint: str, timeout: float = 5.0) -> tuple[bool, int | str]:
    """Healthy FLOP direct miner endpoints return HTTP 401 to unauthenticated GET."""
    req = urllib.request.Request(endpoint, headers={"User-Agent": "flop-testnet-ops/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (resp.status == 401), resp.status
    except urllib.error.HTTPError as exc:
        return (exc.code == 401), exc.code
    except Exception as exc:
        return False, str(exc)


_MODEL_SIZE_RANK = (
    ("32b", 60),
    ("30b", 55),
    ("14b", 40),
    ("8b", 25),
    ("7b", 20),
    ("4b", 10),
    ("1.7b", 5),
)


def _model_gn_priority(model_id: str) -> int:
    low = (model_id or "").lower()
    for token, score in _MODEL_SIZE_RANK:
        if token in low:
            return score
    return 15


def discover_healthy_miners(
    max_results: int = 5,
    exclude_addresses: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch community testnet miner endpoints from flop-labs/network#1884 and health-check them.

    Sorted by model parameter size descending so larger models (higher G_n per token under the
    Dec 9 `min(escrow, G_n * fixed_price)` voucher rule) are preferred first.
    """
    excluded = set(exclude_addresses or set())
    for item in os.environ.get("FLOP_MY_MINER_ADDRESSES", "").split(","):
        if item.strip():
            excluded.add(item.strip())

    comments = http_get_json(_ISSUE_1884_COMMENTS_URL)
    seen: set[tuple[str, str]] = set()
    candidates: list[dict[str, str]] = []
    # Prefer newest comments first
    for c in reversed(comments if isinstance(comments, list) else []):
        body = c.get("body") or ""
        for entry in extract_miner_offers_from_text(body):
            key = (entry["miner"], entry["endpoint"])
            if entry["miner"] in excluded or key in seen:
                continue
            seen.add(key)
            candidates.append(entry)

    # Sort larger models first to maximize G_n processed per FLOP
    candidates.sort(key=lambda c: _model_gn_priority(c.get("model", "")), reverse=True)

    healthy: list[dict[str, Any]] = []
    for cand in candidates:
        ok, status = check_miner_endpoint_health(cand["endpoint"])
        if ok:
            healthy.append({**cand, "http_status": status})
            if len(healthy) >= max_results:
                break
    return healthy


def cmd_discover_miners(args: argparse.Namespace) -> int:
    healthy = discover_healthy_miners(max_results=args.limit)
    print(json.dumps({"healthy_miners": healthy}, indent=2, ensure_ascii=False))
    return 0 if healthy else 1


def cmd_auto_spend(args: argparse.Namespace) -> int:
    """Discover a live independent miner and spend Testnet FLOP via `session run`."""
    _ensure_password_env(args.password_env)
    keystore = Path(args.keystore)
    if not keystore.exists() and not args.dry_run:
        raise RuntimeError(f"Keystore not found: {keystore}. Run `init-wallet` first.")

    healthy = discover_healthy_miners(max_results=args.try_miners)
    if not healthy:
        raise RuntimeError(
            "No healthy independent miner endpoints found from flop-labs/network#1884."
        )

    for idx, cand in enumerate(healthy, start=1):
        print(
            f"[auto-spend {idx}/{len(healthy)}] Trying miner={cand['miner']} "
            f"endpoint={cand['endpoint']} model={cand['model']} (HTTP {cand['http_status']})",
            file=sys.stderr,
        )
        run_args = argparse.Namespace(
            rpc=args.rpc,
            keystore=args.keystore,
            password_env=args.password_env,
            address=args.address,
            miner=cand["miner"],
            endpoint=cand["endpoint"],
            model=args.model or cand["model"],
            prompt=args.prompt,
            max_flop=args.max_flop,
            max_tokens=args.max_tokens,
            via=args.via,
            dry_run=args.dry_run,
        )
        rc = cmd_session_run(run_args)
        if rc == 0:
            return 0
    return 1


def cmd_report(args: argparse.Namespace) -> int:
    stats = fetch_global_voucher_stats(rpc_url=args.rpc, my_address=args.address)
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FLOP Testnet Agent operations wrapper")
    parser.add_argument("--rpc", default=TESTNET_HTTP_RPC, help="Testnet HTTP RPC URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-wallet", help="Generate isolated Testnet keystore")
    p_init.add_argument("--keystore", default=str(KEYSTORE_PATH))
    p_init.add_argument("--password-env", default="FLOP_KEY_PASSWORD")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--dry-run", action="store_true")
    p_init.set_defaults(func=cmd_init_wallet)

    p_fs = sub.add_parser("faucet-status", help="Check faucet limits and optional voucher balance")
    p_fs.add_argument("--address", default=None)
    p_fs.set_defaults(func=cmd_faucet_status)

    p_fc = sub.add_parser("faucet-claim", help="Request Testnet FLOP from official faucet via CLI")
    p_fc.add_argument("--address", required=True)
    p_fc.add_argument("--keystore", default=str(KEYSTORE_PATH))
    p_fc.add_argument("--password-env", default="FLOP_KEY_PASSWORD")
    p_fc.add_argument("--nonce", default=None, help="Optional explicit nonce")
    p_fc.add_argument(
        "--max-retries",
        type=int,
        default=15,
        help="Auto-retry count on HTTP 503 faucet_busy honoring server retry-after & nonce",
    )
    p_fc.add_argument("--dry-run", action="store_true")
    p_fc.set_defaults(func=cmd_faucet_claim)

    p_la = sub.add_parser("launch", help="Launch Claude Code or Codex on FLOP Testnet")
    p_la.add_argument("agent", choices=["claude", "codex"])
    p_la.add_argument("--keystore", default=str(KEYSTORE_PATH))
    p_la.add_argument("--password-env", default="FLOP_KEY_PASSWORD")
    p_la.add_argument("--address", default=None, help="SS58 address for on-chain voucher verification")
    p_la.add_argument("--pay", default="wallet", help="Payment mode passed to `flop launch` (e.g. wallet or gateway)")
    p_la.add_argument("--gateway", default=None, help=f"Optional gateway URL (e.g. {TESTNET_GATEWAY_URL})")
    p_la.add_argument("--budget-flop", type=float, default=DEFAULT_DAILY_BUDGET_FLOP)
    p_la.add_argument("--max-channel-flop", type=float, default=DEFAULT_MAX_CHANNEL_FLOP)
    p_la.add_argument("--top-up-flop", type=float, default=DEFAULT_TOP_UP_FLOP)
    p_la.add_argument("--miner", default=None)
    p_la.add_argument(
        "--auto-pick-miner",
        action="store_true",
        help="Randomly pick an independent miner from data/flop_testnet/last_models.json (excludes FLOP_MY_MINER_ADDRESSES)",
    )
    p_la.add_argument("--endpoint", default=None)
    p_la.add_argument("--model", default=None)
    p_la.add_argument(
        "--ack-independent-miner",
        action="store_true",
        help="Confirm pinned miner is NOT controlled by you (Anti-Sybil requirement)",
    )
    p_la.add_argument("--dry-run", action="store_true")
    p_la.set_defaults(func=cmd_launch_agent)

    p_sr = sub.add_parser("session-run", help="Run a single verified inference session via `flop session run`")
    p_sr.add_argument("--keystore", default=str(KEYSTORE_PATH))
    p_sr.add_argument("--password-env", default="FLOP_KEY_PASSWORD")
    p_sr.add_argument("--address", default=None, help="SS58 address for on-chain voucher verification")
    p_sr.add_argument("--miner", required=True)
    p_sr.add_argument("--endpoint", required=True)
    p_sr.add_argument("--model", required=True)
    p_sr.add_argument("--prompt", required=True)
    p_sr.add_argument("--max-flop", type=float, default=0.9)
    p_sr.add_argument("--max-tokens", type=int, default=4096)
    p_sr.add_argument("--via", choices=["auto", "offer", "force"], default="auto")
    p_sr.add_argument("--dry-run", action="store_true")
    p_sr.set_defaults(func=cmd_session_run)

    p_dm = sub.add_parser(
        "discover-miners",
        help="Discover & health-check live independent testnet miners from flop-labs/network#1884",
    )
    p_dm.add_argument("--limit", type=int, default=5)
    p_dm.set_defaults(func=cmd_discover_miners)

    p_as = sub.add_parser(
        "auto-spend",
        help="Auto-discover a live independent miner and spend Testnet FLOP via `session run`",
    )
    p_as.add_argument("--keystore", default=str(KEYSTORE_PATH))
    p_as.add_argument("--password-env", default="FLOP_KEY_PASSWORD")
    p_as.add_argument("--address", default=None, help="SS58 address for on-chain voucher verification")
    p_as.add_argument("--model", default=None, help="Optional model override")
    p_as.add_argument(
        "--prompt",
        default="Summarize the key differences between Substrate pallet_assets and pallet_balances in 5 concise bullet points.",
    )
    p_as.add_argument("--max-flop", type=float, default=1.0)
    p_as.add_argument("--max-tokens", type=int, default=4096)
    p_as.add_argument("--via", choices=["auto", "offer", "force"], default="auto")
    p_as.add_argument("--try-miners", type=int, default=3)
    p_as.add_argument("--dry-run", action="store_true")
    p_as.set_defaults(func=cmd_auto_spend)

    p_rep = sub.add_parser("report", help="Print global voucher stats and your share")
    p_rep.add_argument("--address", default=None)
    p_rep.set_defaults(func=cmd_report)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
