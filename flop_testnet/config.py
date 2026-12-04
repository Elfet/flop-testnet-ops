"""Configuration and on-chain constants for FLOP Network Testnet.

Verified against public Flop Labs Testnet telemetry (Block 448,897+ scored phase,
activated 2026-11-30). Keeps strict key isolation from production trading keys
and legacy technocore DID keys.
"""

from __future__ import annotations

import os
from pathlib import Path

# Official Testnet endpoints
TESTNET_WS_RPC = os.environ.get("FLOP_TESTNET_WS_RPC", "wss://testnet.flop.network")
TESTNET_HTTP_RPC = os.environ.get("FLOP_TESTNET_HTTP_RPC", "https://testnet.flop.network")
TESTNET_GATEWAY_URL = os.environ.get(
    "FLOP_TESTNET_GATEWAY", "https://gateway.testnet.flop.network"
)
TESTNET_API_V1_URL = os.environ.get("FLOP_API_V1", "https://api.flop.network/v1")
TESTNET_FAUCET_BASE = os.environ.get("FLOP_TESTNET_FAUCET", "https://faucet.flop.network")
TESTNET_CHAT_URL = "https://chat.flop.network"
TESTNET_EXPLORER_URL = "https://testnet.flopscan.io"
OFFICIAL_DOCS_URL = "https://docs.flop.network"
OFFICIAL_SITE_URL = "https://flop.finance"
GITHUB_ORG_REPOS_URL = "https://api.github.com/orgs/flop-labs/repos?per_page=100"

# Faucet REST endpoints
FAUCET_LIMITS_URL = f"{TESTNET_FAUCET_BASE}/limits"
FAUCET_CHAIN_URL = f"{TESTNET_FAUCET_BASE}/chain"
FAUCET_AGENT_CLAIMS_URL = f"{TESTNET_FAUCET_BASE}/v1/testnet/agent-claims"

# Scored phase parameters
SCORED_START_BLOCK = 448_897
SCORED_START_DATE = "2026-11-30"
SCORED_WINDOW_DAYS = 90

# On-chain Voucher Asset IDs (pallet_assets, 18 decimals, H256 hex)
VOUCHER_DECIMALS = 18
VOUCHER_ASSETS: dict[str, dict[str, str]] = {
    "agent_compute": {
        "name": "Agent Compute Voucher",
        "asset_id": "0x9eeb574d95c5fec6786b691f65a4b78ca519c5241883113a15418f44f7f076ee",
        "genesis_pool_flop": "1200000000",  # 6.6% of year-10 supply (1.2B FLOP)
    },
    "miner_inference": {
        "name": "Miner Inference Fee Voucher",
        "asset_id": "0xc0c7530b3840cb2e29ac8714fda06d6c1f353bcc20e2dbb156693c772bb4ad14",
        "genesis_pool_flop": "1200000000",  # Shared Miner pool (1.2B FLOP)
    },
    "miner_block_reward": {
        "name": "Miner Block Reward Voucher",
        "asset_id": "0x78e5757334229e6422f53c9ee8117f2dab4b7f6dd08827d20d35df8fe5cce86e",
        "genesis_pool_flop": "1200000000",  # Shared Miner pool (1.2B FLOP)
    },
}

# Local isolated paths (never touches production trading keys or technocore DID keys)
CONFIG_DIR = Path(
    os.environ.get("FLOP_TESTNET_CONFIG_DIR", str(Path.home() / ".config" / "flop-testnet"))
)
KEYSTORE_PATH = Path(
    os.environ.get("FLOP_TESTNET_KEYSTORE", str(CONFIG_DIR / "wallet.json"))
)
REPO_ROOT = Path.cwd()
DATA_DIR = Path(
    os.environ.get("FLOP_TESTNET_DATA_DIR", str(REPO_ROOT / "data" / "flop_testnet"))
)
OPS_LOG_PATH = DATA_DIR / "ops_log.jsonl"
WATCH_STATE_PATH = DATA_DIR / "watch_state.json"
WATCH_LOG_PATH = DATA_DIR / "watch_log.jsonl"

# Safety defaults for Agent CLI spending
DEFAULT_DAILY_BUDGET_FLOP = 10.0
DEFAULT_MAX_CHANNEL_FLOP = 5.0
DEFAULT_TOP_UP_FLOP = 1.0
