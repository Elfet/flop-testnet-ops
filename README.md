# flop-testnet-ops

Zero-dependency Python toolkit for **FLOP Network Testnet** (Block `448,897`+ Scored Voucher Phase):

- **Direct on-chain Voucher reader (`flop_testnet.onchain`)**: Queries Substrate `pallet_assets` directly over JSON-RPC using pure-Python `xxHash64`/`twox_128`, `blake2_128_concat`, SS58 decoding, and SCALE decoding — **no `substrate-interface` or third-party Python packages required**.
  - Checks personal balances for all 3 Testnet Voucher assets (`Agent Compute`, `Miner Inference Fee`, `Miner Block Reward`).
  - Reads global Voucher supply & holder counts and estimates your current Genesis pool share.
  - Probes `gateway.testnet.flop.network/v1/models` to track active Miner counts per model (helpful for spotting underserved models).
- **Telemetry & Discord watcher (`flop_testnet.testnet_watch`)**: Periodic snapshots + Discord-compatible webhook alerts for Voucher balance changes, Faucet `/limits` updates, Validator sponsorship reopening, `miner_block_reward` activation, and new `flop-labs` repos.
- **Safe Agent CLI wrapper (`flop_testnet.agent_ops`)**: Wraps `@flop-labs/cli` with isolated keystore paths (`~/.config/flop-testnet/`), HTTP `503 faucet_busy` auto-retry honoring server `retry after` & `--nonce`, Anti-Sybil self-mining guardrails, and post-session on-chain Voucher verification.
- **Expired `PendingAck` channel recovery (`scripts/recover_channel.mjs`)**: Calls `computeChannel.expireForceOpen(channelId)` directly via `@polkadot/api` when a `forceOpen` channel expires past `ackDeadline`.

## Quick Start

Requires **Python 3.10+** (standard library only). For CLI actions, install Node.js 22+ and `@flop-labs/cli`.

```bash
git clone https://github.com/Elfet/flop-testnet-ops.git
cd flop-testnet-ops

# 1. Check Testnet head block & Faucet pool limits
python3 -m flop_testnet.onchain status

# 2. Query on-chain Voucher balances for any SS58 address
python3 -m flop_testnet.onchain vouchers --address <YOUR_SS58_ADDRESS>

# 3. Query global Voucher supply, holder counts, and your estimated share
python3 -m flop_testnet.onchain global-stats --address <YOUR_SS58_ADDRESS>

# 4. Inspect active Miner counts per Gateway model
python3 -m flop_testnet.onchain models

# 5. Claim Testnet FLOP with automatic HTTP 503 faucet_busy retry
export FLOP_KEY_PASSWORD='your-keystore-password'
python3 -m flop_testnet.agent_ops faucet-claim --address <YOUR_SS58_ADDRESS>
```

## Periodic Monitoring (Discord Webhook)

```bash
export FLOP_TESTNET_ADDRESS='<YOUR_SS58_ADDRESS>'
export ALERT_WEBHOOK_URL='https://discord.com/api/webhooks/...'
python3 -m flop_testnet.testnet_watch --always-notify
```

## Recover an Expired `PendingAck` Channel

```bash
export FLOP_KEY_PASSWORD='your-keystore-password'
node scripts/recover_channel.mjs <CHANNEL_ID_HEX> ~/.config/flop-testnet/wallet.json
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Security & Scope

- Read-only telemetry commands (`onchain`, `testnet_watch`) never touch private keys or seed phrases.
- Wallet commands strictly isolate keys to `~/.config/flop-testnet/` (mode `0600`) and enforce Anti-Sybil self-mining guards (`FLOP_MY_MINER_ADDRESSES`).
- MIT License.
