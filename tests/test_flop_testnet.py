"""Unit tests for tools/flop_testnet (offline, deterministic)."""

from __future__ import annotations

import hashlib
import os
import unittest
from decimal import Decimal
from unittest import mock

from flop_testnet import agent_ops, config, onchain, testnet_watch


def _encode_ss58(pubkey: bytes, prefix: int = 42) -> str:
    """Helper to encode a 32-byte pubkey as valid Substrate SS58 address."""
    assert len(pubkey) == 32 and 0 <= prefix < 64
    payload = bytes([prefix]) + pubkey
    checksum = hashlib.blake2b(b"SS58PRE" + payload, digest_size=64).digest()[:2]
    raw = payload + checksum
    num = int.from_bytes(raw, "big")
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    chars: list[str] = []
    while num > 0:
        num, rem = divmod(num, 58)
        chars.append(alphabet[rem])
    leading = len(raw) - len(raw.lstrip(b"\x00"))
    return ("1" * leading) + "".join(reversed(chars))


class TestOnchainEncoding(unittest.TestCase):
    def test_xxhash64_known_vectors(self) -> None:
        # Standard xxHash64 test vectors
        self.assertEqual(onchain.xxhash64(b"", 0), 0xEF46DB3751D8E999)
        # Little-endian first 8 bytes of Substrate twox_128("System") = 26aa394eea5630e0
        self.assertEqual(onchain.xxhash64(b"System", 0), 0xE03056EA4E39AA26)

    def test_twox128_system(self) -> None:
        # Known Substrate twox_128("System")
        self.assertEqual(
            onchain.twox_128(b"System").hex(),
            "26aa394eea5630e07c48ae0c9558cef7",
        )

    def test_ss58_decode_roundtrip_and_checksum(self) -> None:
        pubkey = bytes(range(32))
        addr = _encode_ss58(pubkey, prefix=42)
        self.assertEqual(onchain.ss58_decode(addr), pubkey)

        # Corrupt last char -> checksum mismatch
        bad_addr = addr[:-1] + ("1" if addr[-1] != "1" else "2")
        with self.assertRaises(ValueError):
            onchain.ss58_decode(bad_addr)

    def test_storage_key_lengths(self) -> None:
        addr = _encode_ss58(b"\x11" * 32, prefix=42)
        asset_id = config.VOUCHER_ASSETS["agent_compute"]["asset_id"]

        k_acc = onchain.storage_key_assets_account(asset_id, addr)
        self.assertTrue(k_acc.startswith("0x"))
        # 32B (twox128*2) + 48B (blake2_128_concat(32B)) + 48B (blake2_128_concat(32B)) = 128B = 256 hex chars
        self.assertEqual(len(k_acc) - 2, 256)

        k_asset = onchain.storage_key_assets_asset(asset_id)
        # 32B + 48B = 80B = 160 hex chars
        self.assertEqual(len(k_asset) - 2, 160)

    def test_decode_asset_account_and_details(self) -> None:
        # 12.5 tokens with 18 decimals
        raw_val = int(Decimal("12.5") * (Decimal(10) ** 18))
        raw_hex = "0x" + raw_val.to_bytes(16, "little").hex() + "00" * 16
        decoded = onchain.decode_asset_account_balance(raw_hex)
        self.assertEqual(decoded, raw_val)
        self.assertEqual(onchain.format_units(decoded), Decimal("12.5"))

        # AssetDetails mock: 128B addresses + 16B supply + 32B deposit/min + 1B bool + 4B accounts
        supply = int(Decimal("32900") * (Decimal(10) ** 18))
        accounts = 4123
        blob = (
            b"\x00" * 128
            + supply.to_bytes(16, "little")
            + b"\x00" * 32
            + b"\x01"
            + accounts.to_bytes(4, "little")
            + b"\x00" * 8
        )
        details = onchain.decode_asset_details("0x" + blob.hex())
        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details["supply_raw"], supply)
        self.assertEqual(details["accounts"], accounts)


class TestAgentOpsGuardrails(unittest.TestCase):
    def test_self_mining_guard_blocks_pinned_miner(self) -> None:
        with mock.patch.dict(os.environ, {"FLOP_KEY_PASSWORD": "dummy-password"}):
            rc = agent_ops.main(
                [
                    "launch",
                    "claude",
                    "--miner",
                    "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
                    "--dry-run",
                ]
            )
            self.assertEqual(rc, 1)

    def test_launch_dry_run_succeeds_without_miner_pin(self) -> None:
        with mock.patch.dict(os.environ, {"FLOP_KEY_PASSWORD": "dummy-password"}):
            with mock.patch.object(agent_ops, "_resolve_flop_cmd", return_value=["flop"]):
                rc = agent_ops.main(["launch", "claude", "--dry-run"])
                self.assertEqual(rc, 0)

    def test_parse_faucet_busy_retry(self) -> None:
        sample = (
            "Faucet request failed: HTTP 503 - The claim queue is full. "
            "(nonce 1796360165471, reason faucet_busy, retry after 8 s). "
            "Next: nothing was paid; retry in 8 s with: "
            "flop --network testnet faucet request 5Eoe... --nonce 1796360165472"
        )
        parsed = agent_ops.parse_faucet_busy_retry(sample)
        self.assertEqual(parsed, (8, "1796360165472"))
        # Cloudflare HTML error workaround (flop-labs/network#2754)
        cf_sample = "</div><!-- /#cf-error-details --></body></html> (nonce 999, retry after 3600 s)"
        self.assertEqual(agent_ops.parse_faucet_busy_retry(cf_sample), (20, None))
        self.assertIsNone(agent_ops.parse_faucet_busy_retry("Error: invalid signature"))

    def test_niche_model_rankings(self) -> None:
        mock_payload = {
            "sources": {
                "gateway": {
                    "data": {
                        "data": [
                            {"id": "qwen/qwen3-8b", "x-flop": {"quantization": "bf16", "capacity_tpm": 200000, "price_sources": [{}] * 500}},
                            {"id": "qwen/qwen3-32b-fp8", "x-flop": {"quantization": "fp8", "capacity_tpm": 1000000, "price_sources": [{}] * 3}},
                        ]
                    }
                }
            }
        }
        ranked = onchain.compute_niche_model_rankings(mock_payload)
        self.assertEqual(ranked[0]["model"], "qwen/qwen3-32b-fp8")
        self.assertEqual(ranked[0]["active_miners"], 3)
        self.assertGreater(ranked[0]["scarcity_score"], ranked[1]["scarcity_score"])

    def test_pick_independent_miner_excludes_own_addresses(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        mock_models = {
            "sources": {
                "gateway": {
                    "data": {
                        "data": [
                            {
                                "id": "qwen/qwen3-32b-fp8",
                                "x-flop": {
                                    "price_sources": [
                                        {"miner_address": "5MY_OWN_MINER"},
                                        {"miner_address": "5OTHER_MINER"},
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "last_models.json"
            p.write_text(json.dumps(mock_models), encoding="utf-8")
            with mock.patch.dict(os.environ, {"FLOP_MY_MINER_ADDRESSES": "5MY_OWN_MINER"}):
                addr, mid = agent_ops.pick_independent_miner(
                    model_id="qwen/qwen3-32b-fp8", models_cache_path=p
                )
                self.assertEqual(addr, "5OTHER_MINER")
                self.assertEqual(mid, "qwen/qwen3-32b-fp8")

    def test_extract_miner_offers_from_text(self) -> None:
        text = (
            "Miner online!\n"
            "--miner 5Ca6CcdQ3yjEqs3i1bSyyQaBX35uy2fXVD8sUZKwiu9Spz6V\n"
            "--endpoint https://miner-eu1.example.com:8645\n"
            "--model qwen/qwen3-14b\n"
            "Docs: https://docs.flop.network\n"
        )
        offers = agent_ops.extract_miner_offers_from_text(text)
        self.assertEqual(len(offers), 1)
        self.assertEqual(
            offers[0],
            {
                "miner": "5Ca6CcdQ3yjEqs3i1bSyyQaBX35uy2fXVD8sUZKwiu9Spz6V",
                "endpoint": "https://miner-eu1.example.com:8645",
                "model": "qwen/qwen3-14b",
            },
        )


class TestWatchDiff(unittest.TestCase):
    def test_diff_detects_repo_faucet_and_voucher_changes(self) -> None:
        prev = {
            "github_repos": ["technocore-chat"],
            "chain": {
                "faucet_limits": {
                    "daily": 10,
                    "faucet": {"agent": {"rolling24HourCapFlop": 10}},
                    "sponsor": {"validator": {"automatic": {"open": False}}},
                }
            },
            "vouchers": {
                "global": {
                    "agent_compute": {"my_balance": "10", "holders": 490, "my_share_pct": "0.03%"},
                    "miner_block_reward": {"holders": 0},
                }
            },
        }
        curr = {
            "github_repos": ["technocore-chat", "flop-node"],
            "chain": {
                "head_block": 740000,
                "faucet_limits": {
                    "daily": 20,
                    "faucet": {"agent": {"rolling24HourCapFlop": 20}},
                    "sponsor": {"validator": {"automatic": {"open": True}}},
                },
            },
            "vouchers": {
                "global": {
                    "agent_compute": {"my_balance": "20", "holders": 510, "my_share_pct": "0.05%"},
                    "miner_block_reward": {"holders": 12},
                }
            },
            "model_miners": {"qwen/qwen3-32b-fp8": 3, "qwen/qwen3-8b": 537},
        }
        alerts = testnet_watch.diff_snapshots(prev, curr)
        self.assertTrue(any("NEW_GH_REPOS: flop-node" in a for a in alerts))
        self.assertTrue(any("FAUCET_DAILY_CAP_CHANGED" in a for a in alerts))
        self.assertTrue(any("VALIDATOR_SPONSOR_REOPENED" in a for a in alerts))
        self.assertTrue(any("BLOCK_REWARD_ACTIVATED" in a for a in alerts))
        self.assertTrue(any("VOUCHER_UPDATED[agent_compute]" in a for a in alerts))
        self.assertTrue(any("GLOBAL_HOLDERS_MILESTONE[agent_compute]" in a for a in alerts))

        report = testnet_watch.format_discord_report(curr, alerts)
        self.assertIn("Block `740000`", report)
        self.assertIn("`qwen3-32b-fp8`:3", report)


if __name__ == "__main__":
    unittest.main()
