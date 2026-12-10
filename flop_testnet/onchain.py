#!/usr/bin/env python3
"""Zero-dependency Substrate on-chain telemetry & Voucher reader for FLOP Testnet.

Reads directly from FLOP Testnet JSON-RPC (`pallet_assets`) and Faucet endpoints
without requiring `substrate-interface` or third-party SCALE libraries.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from flop_testnet.config import (
    DATA_DIR,
    FAUCET_CHAIN_URL,
    FAUCET_LIMITS_URL,
    SCORED_START_BLOCK,
    TESTNET_API_V1_URL,
    TESTNET_GATEWAY_URL,
    TESTNET_HTTP_RPC,
    VOUCHER_ASSETS,
    VOUCHER_DECIMALS,
)

# ---------------------------------------------------------------------------
# Pure-Python xxHash64 / twox_128 + blake2_128_concat + SS58 decode
# ---------------------------------------------------------------------------

_PRIME64_1 = 11400714785074694791
_PRIME64_2 = 14029467366897019727
_PRIME64_3 = 1609587929392839161
_PRIME64_4 = 9650029242287828579
_PRIME64_5 = 2870177450012600261
_MASK64 = (1 << 64) - 1

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_MAP = {c: i for i, c in enumerate(_BASE58_ALPHABET)}


def _rotl64(val: int, r: int) -> int:
    return ((val << r) & _MASK64) | (val >> (64 - r))


def _xxh64_round(acc: int, inp: int) -> int:
    acc = (acc + inp * _PRIME64_2) & _MASK64
    acc = _rotl64(acc, 31)
    return (acc * _PRIME64_1) & _MASK64


def _xxh64_merge_round(acc: int, val: int) -> int:
    val = _xxh64_round(0, val)
    acc ^= val
    return (acc * _PRIME64_1 + _PRIME64_4) & _MASK64


def xxhash64(data: bytes, seed: int = 0) -> int:
    """Standard xxHash64 implementation matching Substrate's twox_64."""
    length = len(data)
    p = 0
    if length >= 32:
        v1 = (seed + _PRIME64_1 + _PRIME64_2) & _MASK64
        v2 = (seed + _PRIME64_2) & _MASK64
        v3 = seed & _MASK64
        v4 = (seed - _PRIME64_1) & _MASK64
        limit = length - 32
        while p <= limit:
            k1, k2, k3, k4 = struct.unpack_from("<4Q", data, p)
            v1 = _xxh64_round(v1, k1)
            v2 = _xxh64_round(v2, k2)
            v3 = _xxh64_round(v3, k3)
            v4 = _xxh64_round(v4, k4)
            p += 32
        h64 = (
            _rotl64(v1, 1) + _rotl64(v2, 7) + _rotl64(v3, 12) + _rotl64(v4, 18)
        ) & _MASK64
        h64 = _xxh64_merge_round(h64, v1)
        h64 = _xxh64_merge_round(h64, v2)
        h64 = _xxh64_merge_round(h64, v3)
        h64 = _xxh64_merge_round(h64, v4)
    else:
        h64 = (seed + _PRIME64_5) & _MASK64

    h64 = (h64 + length) & _MASK64

    while p + 8 <= length:
        k1 = struct.unpack_from("<Q", data, p)[0]
        k1 = _xxh64_round(0, k1)
        h64 ^= k1
        h64 = (_rotl64(h64, 27) * _PRIME64_1 + _PRIME64_4) & _MASK64
        p += 8

    if p + 4 <= length:
        k1 = struct.unpack_from("<I", data, p)[0]
        h64 ^= (k1 * _PRIME64_1) & _MASK64
        h64 = (_rotl64(h64, 23) * _PRIME64_2 + _PRIME64_3) & _MASK64
        p += 4

    while p < length:
        h64 ^= (data[p] * _PRIME64_5) & _MASK64
        h64 = (_rotl64(h64, 11) * _PRIME64_1) & _MASK64
        p += 1

    h64 ^= h64 >> 33
    h64 = (h64 * _PRIME64_2) & _MASK64
    h64 ^= h64 >> 29
    h64 = (h64 * _PRIME64_3) & _MASK64
    h64 ^= h64 >> 32
    return h64


def twox_128(data: bytes) -> bytes:
    """Substrate twox_128 storage key hash (seed 0 || seed 1, little-endian)."""
    return struct.pack("<QQ", xxhash64(data, 0), xxhash64(data, 1))


def blake2_128_concat(data: bytes) -> bytes:
    """Substrate Blake2_128Concat storage hasher."""
    digest = hashlib.blake2b(data, digest_size=16).digest()
    return digest + data


def ss58_decode(address: str) -> bytes:
    """Decode a Substrate SS58 address into its 32-byte AccountId32."""
    num = 0
    for ch in address:
        if ch not in _BASE58_MAP:
            raise ValueError(f"Invalid Base58 character in SS58 address: {ch!r}")
        num = num * 58 + _BASE58_MAP[ch]

    leading_zeros = len(address) - len(address.lstrip("1"))
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num > 0 else b""
    raw = (b"\x00" * leading_zeros) + raw

    if len(raw) < 35:
        raise ValueError(f"SS58 decoded length too short: {len(raw)}")

    first = raw[0]
    if first < 64:
        prefix_len = 1
    elif first < 128:
        prefix_len = 2
    else:
        raise ValueError(f"Unsupported SS58 prefix byte: {first}")

    checksum_len = 2
    pubkey = raw[prefix_len:-checksum_len]
    if len(pubkey) != 32:
        raise ValueError(f"Expected 32-byte AccountId32, got {len(pubkey)} bytes")

    expected_checksum = hashlib.blake2b(
        b"SS58PRE" + raw[:-checksum_len], digest_size=64
    ).digest()[:checksum_len]
    if raw[-checksum_len:] != expected_checksum:
        raise ValueError("SS58 checksum mismatch")
    return pubkey


def hex_to_bytes32(asset_id_hex: str) -> bytes:
    clean = asset_id_hex.lower().removeprefix("0x")
    raw = bytes.fromhex(clean)
    if len(raw) != 32:
        raise ValueError(f"Expected 32-byte AssetId, got {len(raw)} bytes")
    return raw


def storage_key_assets_account(
    asset_id_hex: str, ss58_address: str, pallet: str = "Assets"
) -> str:
    """Build Substrate storage key for `Assets::Account(asset_id, account_id)`."""
    prefix = twox_128(pallet.encode()) + twox_128(b"Account")
    k1 = blake2_128_concat(hex_to_bytes32(asset_id_hex))
    k2 = blake2_128_concat(ss58_decode(ss58_address))
    return "0x" + (prefix + k1 + k2).hex()


def storage_key_assets_asset(asset_id_hex: str, pallet: str = "Assets") -> str:
    """Build Substrate storage key for `Assets::Asset(asset_id)`."""
    prefix = twox_128(pallet.encode()) + twox_128(b"Asset")
    k1 = blake2_128_concat(hex_to_bytes32(asset_id_hex))
    return "0x" + (prefix + k1).hex()


def decode_asset_account_balance(raw_hex: str | None) -> int:
    """Decode `balance: u128` (first 16 bytes, little-endian) of `AssetAccount`."""
    if not raw_hex:
        return 0
    raw = bytes.fromhex(raw_hex.removeprefix("0x"))
    if len(raw) < 16:
        return 0
    return int.from_bytes(raw[:16], "little")


def decode_asset_details(raw_hex: str | None) -> dict[str, int] | None:
    """Decode key fields of `pallet_assets::AssetDetails` (SCALE).

    Standard Substrate `AssetDetails` layout:
      owner: AccountId32 (32B)
      issuer: AccountId32 (32B)
      admin: AccountId32 (32B)
      freezer: AccountId32 (32B)
      supply: u128 (16B)       -> offset 128..144
      deposit: u128 (16B)      -> offset 144..160
      min_balance: u128 (16B)  -> offset 160..176
      is_sufficient: bool (1B) -> offset 176
      accounts: u32 (4B)       -> offset 177..181
      sufficients: u32 (4B)    -> offset 181..185
      approvals: u32 (4B)      -> offset 185..189
    """
    if not raw_hex:
        return None
    raw = bytes.fromhex(raw_hex.removeprefix("0x"))
    if len(raw) < 181:
        return None
    supply = int.from_bytes(raw[128:144], "little")
    accounts = int.from_bytes(raw[177:181], "little")
    return {"supply_raw": supply, "accounts": accounts}


def format_units(raw_amount: int, decimals: int = VOUCHER_DECIMALS) -> Decimal:
    return Decimal(raw_amount) / (Decimal(10) ** decimals)


# ---------------------------------------------------------------------------
# HTTP / JSON-RPC helpers
# ---------------------------------------------------------------------------


def http_get_json(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "flop-testnet-ops/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def rpc_call(
    method: str, params: list[Any] | None = None, rpc_url: str = TESTNET_HTTP_RPC, timeout: float = 15.0
) -> Any:
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}
    ).encode("utf-8")
    req = urllib.request.Request(
        rpc_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "flop-testnet-ops/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if "error" in body:
        raise RuntimeError(f"RPC error ({method}): {body['error']}")
    return body.get("result")


def storage_key_next_fee_multiplier() -> str:
    """Build Substrate storage key for `TransactionPayment::NextFeeMultiplier`."""
    return "0x" + (twox_128(b"TransactionPayment") + twox_128(b"NextFeeMultiplier")).hex()


def fetch_fee_multiplier(rpc_url: str = TESTNET_HTTP_RPC) -> Decimal | None:
    """Read `TransactionPayment::NextFeeMultiplier` as a ratio (1.0 = baseline)."""
    raw_hex = rpc_call("state_getStorage", [storage_key_next_fee_multiplier()], rpc_url=rpc_url)
    if not raw_hex:
        return None
    raw = bytes.fromhex(raw_hex.removeprefix("0x"))
    if len(raw) < 16:
        return None
    val = int.from_bytes(raw[:16], "little")
    return Decimal(val) / (Decimal(10) ** 18)


def fetch_chain_status(rpc_url: str = TESTNET_HTTP_RPC) -> dict[str, Any]:
    out: dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "rpc_url": rpc_url,
        "scored_start_block": SCORED_START_BLOCK,
    }
    try:
        header = rpc_call("chain_getHeader", [], rpc_url=rpc_url)
        block_num = int(header["number"], 16)
        out["head_block"] = block_num
        out["scored_blocks_elapsed"] = max(0, block_num - SCORED_START_BLOCK)
        out["rpc_ok"] = True
    except Exception as exc:
        out["rpc_ok"] = False
        out["rpc_error"] = str(exc)

    for key, url in (("faucet_limits", FAUCET_LIMITS_URL), ("faucet_chain", FAUCET_CHAIN_URL)):
        try:
            out[key] = http_get_json(url)
        except Exception as exc:
            out[f"{key}_error"] = str(exc)
    return out


def fetch_account_vouchers(
    ss58_address: str, rpc_url: str = TESTNET_HTTP_RPC
) -> dict[str, Any]:
    results: dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "address": ss58_address,
        "vouchers": {},
    }
    for slug, meta in VOUCHER_ASSETS.items():
        key = storage_key_assets_account(meta["asset_id"], ss58_address)
        raw_hex = rpc_call("state_getStorage", [key], rpc_url=rpc_url)
        bal_raw = decode_asset_account_balance(raw_hex)
        results["vouchers"][slug] = {
            "name": meta["name"],
            "asset_id": meta["asset_id"],
            "balance_raw": str(bal_raw),
            "balance": str(format_units(bal_raw)),
        }
    return results


def fetch_global_voucher_stats(
    rpc_url: str = TESTNET_HTTP_RPC, my_address: str | None = None
) -> dict[str, Any]:
    """Query global voucher supply & holder counts, plus optional user share."""
    out: dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "global": {},
    }
    my_vouchers = fetch_account_vouchers(my_address, rpc_url=rpc_url)["vouchers"] if my_address else {}

    for slug, meta in VOUCHER_ASSETS.items():
        key = storage_key_assets_asset(meta["asset_id"])
        raw_hex = rpc_call("state_getStorage", [key], rpc_url=rpc_url)
        details = decode_asset_details(raw_hex)
        entry: dict[str, Any] = {
            "name": meta["name"],
            "asset_id": meta["asset_id"],
        }
        if details is not None:
            supply_dec = format_units(details["supply_raw"])
            entry["total_supply"] = str(supply_dec)
            entry["holders"] = details["accounts"]
            if slug in my_vouchers and supply_dec > 0:
                my_bal = Decimal(my_vouchers[slug]["balance"])
                share = my_bal / supply_dec
                pool_flop = Decimal(meta["genesis_pool_flop"])
                entry["my_balance"] = str(my_bal)
                entry["my_share_pct"] = f"{(share * 100):.6f}%"
                entry["est_genesis_flop_at_current_share"] = f"{(share * pool_flop):.2f}"
        else:
            entry["total_supply"] = None
            entry["holders"] = None
        out["global"][slug] = entry
    return out


def compute_niche_model_rankings(models_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Rank Testnet Gateway models by scarcity (fewest active miners first)."""
    items = (
        models_payload.get("sources", {})
        .get("gateway", {})
        .get("data", {})
        .get("data", [])
    )
    rows: list[dict[str, Any]] = []
    for it in items:
        mid = it.get("id")
        xf = it.get("x-flop") or {}
        ps = xf.get("price_sources") or []
        miners = len(ps)
        cap_tpm = int(xf.get("capacity_tpm") or 0)
        tpm_per_miner = round(cap_tpm / miners) if miners > 0 else 0
        quant = xf.get("quantization") or xf.get("registry_precision") or "?"
        # Simple scarcity score: higher = fewer competing miners
        scarcity_score = round(1000.0 / max(miners, 1), 2)
        rows.append(
            {
                "model": mid,
                "quantization": quant,
                "active_miners": miners,
                "capacity_tpm": cap_tpm,
                "tpm_per_miner": tpm_per_miner,
                "scarcity_score": scarcity_score,
            }
        )
    rows.sort(key=lambda r: (r["active_miners"], -r["capacity_tpm"]))
    return rows


def fetch_gateway_models() -> dict[str, Any]:
    """Probe OpenAI-compatible `/v1/models` endpoints to discover active models."""
    out: dict[str, Any] = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "sources": {}}
    for label, url in (
        ("gateway", f"{TESTNET_GATEWAY_URL}/v1/models"),
        ("api_v1", f"{TESTNET_API_V1_URL}/models"),
    ):
        try:
            out["sources"][label] = {"url": url, "data": http_get_json(url)}
        except Exception as exc:
            out["sources"][label] = {"url": url, "error": str(exc)}
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FLOP Testnet on-chain & voucher telemetry")
    parser.add_argument("--rpc", default=TESTNET_HTTP_RPC, help="HTTP JSON-RPC endpoint")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show chain head block & faucet pool limits")
    sub.add_parser("models", help="List available models from Testnet Gateway / API v1")
    sub.add_parser(
        "niche-models",
        help="Rank Testnet Gateway models by miner scarcity (blue-ocean finder)",
    )

    p_v = sub.add_parser("vouchers", help="Query on-chain Voucher balances for an SS58 address")
    p_v.add_argument("--address", required=True, help="SS58 wallet address")

    p_g = sub.add_parser("global-stats", help="Query global Voucher supply, holders, and optional share")
    p_g.add_argument("--address", default=None, help="Optional SS58 address to compute share")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "status":
            data = fetch_chain_status(rpc_url=args.rpc)
        elif args.cmd == "models":
            data = fetch_gateway_models()
        elif args.cmd == "niche-models":
            raw_models = fetch_gateway_models()
            data = {
                "timestamp_utc": raw_models["timestamp_utc"],
                "rankings": compute_niche_model_rankings(raw_models),
            }
        elif args.cmd == "vouchers":
            data = fetch_account_vouchers(args.address, rpc_url=args.rpc)
        elif args.cmd == "global-stats":
            data = fetch_global_voucher_stats(rpc_url=args.rpc, my_address=args.address)
        else:
            parser.error(f"Unknown command: {args.cmd}")
            return 2
        rendered = json.dumps(data, indent=2, ensure_ascii=False)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            (DATA_DIR / f"last_{args.cmd.replace('-', '_')}.json").write_text(
                rendered + "\n", encoding="utf-8"
            )
        except Exception:
            pass
        print(rendered)
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
