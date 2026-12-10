#!/usr/bin/env node
/**
 * Recover escrowed FLOP from an expired PendingAck channel via
 * `computeChannel.expireForceOpen(channelId)`.
 *
 * Usage:
 *   FLOP_KEY_PASSWORD='...' node tools/flop_testnet/recover_channel.mjs <channel_id_hex> [keystore_path]
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const npmRoot = process.env.FLOP_CLI_MODULES || path.join(execFileSync("npm", ["root", "-g"], { encoding: "utf8" }).trim(), "@flop-labs/cli/node_modules");
const CLI_MODULES = npmRoot;
const { ApiPromise, WsProvider } = require(path.join(CLI_MODULES, "@polkadot/api"));
const { Keyring } = require(path.join(CLI_MODULES, "@polkadot/keyring"));
const { cryptoWaitReady } = require(path.join(CLI_MODULES, "@polkadot/util-crypto"));

const channelId = process.argv[2];
const keystorePath =
  process.argv[3] || path.join(os.homedir(), ".config/flop-testnet/wallet.json");
const passwordEnv = process.env.FLOP_KEY_PASSWORD;

if (!channelId) {
  console.error("Usage: node recover_channel.mjs <channel_id_hex> [keystore_path]");
  process.exit(2);
}
if (!passwordEnv) {
  console.error("ERROR: FLOP_KEY_PASSWORD environment variable is required.");
  process.exit(2);
}

await cryptoWaitReady();
const jsonKey = JSON.parse(fs.readFileSync(keystorePath, "utf8"));
const keyring = new Keyring({ type: "sr25519", ss58Format: 42 });
const pair = keyring.addFromJson(jsonKey);
pair.decodePkcs8(passwordEnv);

const api = await ApiPromise.create({
  provider: new WsProvider("wss://testnet.flop.network"),
  noInitWarn: true,
});

try {
  const head = (await api.rpc.chain.getHeader()).number.toNumber();
  const chOpt = await api.query.computeChannel.channels(channelId);
  if (chOpt.isNone) {
    console.log(JSON.stringify({ ok: false, reason: "channel_not_found", channelId, head }));
    process.exit(1);
  }
  const ch = chOpt.unwrap().toHuman();
  console.error(`Channel ${channelId} at head=${head}, state=${JSON.stringify(ch.state)}`);

  const isOpen = ch.state === "Open" || (typeof ch.state === "object" && ch.state !== null && "Open" in ch.state);
  const tx = isOpen
    ? api.tx.computeChannel.timeout(channelId)
    : api.tx.computeChannel.expireForceOpen(channelId);
  const result = await new Promise((resolve, reject) => {
    let unsub = null;
    const timer = setTimeout(() => {
      if (unsub) unsub();
      reject(new Error("Timed out waiting for expireForceOpen inclusion"));
    }, 90_000);

    tx.signAndSend(pair, ({ status, dispatchError, txHash }) => {
      if (status.isInBlock || status.isFinalized) {
        clearTimeout(timer);
        if (unsub) unsub();
        if (dispatchError) {
          let msg = dispatchError.toString();
          if (dispatchError.isModule) {
            const decoded = api.registry.findMetaError(dispatchError.asModule);
            msg = `${decoded.section}.${decoded.name}: ${decoded.docs.join(" ")}`;
          }
          reject(new Error(msg));
        } else {
          resolve({ ok: true, txHash: txHash.toHex(), status: status.type });
        }
      }
    })
      .then((u) => {
        unsub = u;
      })
      .catch((e) => {
        clearTimeout(timer);
        reject(e);
      });
  });

  console.log(JSON.stringify({ ...result, channelId, head }, null, 2));
} finally {
  await api.disconnect();
}
