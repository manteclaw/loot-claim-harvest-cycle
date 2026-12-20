#!/usr/bin/env python3
"""Daily loot claim + harvest cycle for a Ripe Finance gov-vault LP position.

The setup this automates: you hold a DEX LP token (e.g. a RIPE/WETH
pool token) locked at max length in a governance vault (RipeGov,
via its Teller). The position accrues claimable "loot" — reward
tokens paid by the protocol's Lootbox. Claiming has a twist, and
the twist is the whole reason this script exists:

  Teller.claimLoot(you, shouldStake=false) does NOT pay out fully
  liquid. The protocol's claim config (MissionControl
  .getClaimLootConfig) sets an autoStakeRatio — 75% in the
  deployment this generalises. Only ~25% of the claim lands liquid
  in your wallet; ~75% is restaked for you as a NEW locked position
  in the reward TOKEN itself (a separate per-asset position in the
  same gov vault, locked for rewardsLockDuration, ~361 days).

Cycle:
  1. Claim the loot (Teller.claimLoot).
  2. Release the restaked reward-token position at the asset's exit
     fee (80% of its shares are burned; ~20% unlocks) and withdraw
     the remainder. Losing 80% of 75% sounds bad until you price the
     alternative: leaving small daily amounts locked for a year.
  3. Swap ALL reward tokens this cycle produced (wallet balance
     delta vs run start — never any pre-existing balance) to ETH on
     the DEX, with a 2% slippage guard against the router's own
     quote.
  4. Send the ETH proceeds to your main wallet and verify delivery
     by the recipient's balance delta.

SAFETY INVARIANT (the important part): releaseLock is
all-or-nothing per (user, asset) position — it cannot release
"only today's restake". It is therefore called ONLY when the
reward-token position was EMPTY (0 shares) at run start, which
guarantees everything released is this cycle's restaked claim. If
the position is non-empty at start, the release is SKIPPED and
flagged in the report. And the LP position is never touched at
all: no call in this script passes the LP asset to
releaseLock/withdraw, and the LP position's shares + unlock block
are read before and after the run and asserted unchanged — a
violation aborts the run loudly instead of reporting success.

Every send: eth_call simulate the exact calldata -> estimate gas
-> sign locally -> assert the signature recovers to the wallet ->
broadcast -> poll receipt -> read back. The key is loaded from
KEY_FILE inside the script only and never printed.

Output contract (scheduler-friendly):
  - prints exactly "NO_CLAIMABLE" and exits 0 when there is nothing
    to claim (a wrapper can stay silent on those days);
  - prints a "REPORT" block (JSON: amounts, USD values, gas, tx
    hashes) when value moved;
  - prints "ERROR ..." and exits 1 on failure.

Usage: claim_cycle.py [--plan]
  --plan = read-only: report the claimable amount, the claim
  config, the position state, and simulate the claim. No broadcasts.

Configuration: environment variables (see config.example.env).
Wallet addresses, key file, log/state paths and RPC endpoints are
placeholders you supply. The contract addresses default to the
public Ripe Finance deployment on Base and the Aerodrome
router/factory — public protocol contracts, overridable via env
if your deployment differs.

Dependencies: eth-utils, eth-account (RPC goes through curl).
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

from eth_account import Account
from eth_utils import keccak, to_checksum_address

# ---------------------------------------------------------------- config
def _addr(name, default="0x0000000000000000000000000000000000000000"):
    return os.environ.get(name, default)


def _rpcs():
    raw = os.environ.get("RPC_URLS", "")
    urls = [u.strip() for u in raw.split(",") if u.strip()]
    return urls or ["https://base-rpc.publicnode.com",
                    "https://mainnet.base.org"]


RPCS = _rpcs()
CHAIN = int(os.environ.get("CHAIN_ID", "8453"))            # default: Base
WALLET = _addr("WALLET_ADDRESS")                            # position owner
MAIN = _addr("MAIN_WALLET_ADDRESS")                         # harvest destination
KEY_FILE = os.environ.get("KEY_FILE", "./wallet.json")
LOG = os.environ.get("LOG_FILE", "./claim-cycle-log.jsonl")
STATE = os.environ.get("STATE_FILE", "./claim-cycle-state.json")

# Public protocol contracts (Ripe Finance on Base + Aerodrome).
# Defaults are the live deployment this generalises; override via
# env if yours differs.
RIPEGOV = _addr("RIPEGOV_ADDRESS", "0xe42b3dC546527EB70D741B185Dc57226cA01839D")
TELLER = _addr("TELLER_ADDRESS", "0xae87deB25Bc5030991Aa5E27Cbab38f37a112C13")
LOOTBOX = _addr("LOOTBOX_ADDRESS", "0x1f90ef42Da9B41502d2311300E13FAcf70c64be7")
MISSION_CONTROL = _addr("MISSION_CONTROL_ADDRESS",
                        "0x559e53f42b68b4995732dba4af300796761dbc19")
RIPE = _addr("REWARD_TOKEN_ADDRESS", "0x2a0a59d6b975828e781ecac125dba40d7ee5ddc0")
LP = _addr("LP_TOKEN_ADDRESS", "0x765824ad2ed0ecb70ecc25b0cf285832b335d6a9")
WETH = _addr("WETH_ADDRESS", "0x4200000000000000000000000000000000000006")
AERO_FACTORY = _addr("DEX_FACTORY_ADDRESS",
                     "0x420DD381b31aEf6683db6b902084cb0FFeCE40dA")
AERO_ROUTER = _addr("DEX_ROUTER_ADDRESS",
                    "0xcF77a3Ba9A5CA399B7c97c74d54e5b1Beb874E43")
RIPE_GOV_VAULT_ID = int(os.environ.get("GOV_VAULT_ID", "2"))
MAX_UINT = 2**256 - 1


# ---------------------------------------------------------------- RPC + ABI
def rpc(method, params):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params})
    last = None
    for url in RPCS:
        try:
            out = subprocess.run(
                ["curl", "-s", "-m", "30", "-X", "POST", url,
                 "-H", "Content-Type: application/json", "-d", payload],
                capture_output=True, text=True).stdout
            r = json.loads(out)
            if "error" in r:
                raise RuntimeError(str(r["error"]))
            return r["result"]
        except Exception as e:
            last = e
    raise RuntimeError(f"all RPCs failed: {last}")


def sel(sig): return "0x" + keccak(text=sig)[:4].hex()
def enc_addr(a): return a[2:].lower().rjust(64, "0")
def enc_u256(n): return hex(n)[2:].rjust(64, "0")


def call(to, data, frm=None, value=0):
    tx = {"to": to, "data": data}
    if frm:
        tx["from"] = frm
    if value:
        tx["value"] = hex(value)
    return rpc("eth_call", [tx, "latest"])


def u256(h): return int(h, 16) if h and h not in ("0x",) else 0


def bal(tok, who=None):
    return u256(call(tok, sel("balanceOf(address)") + enc_addr(who or WALLET)))


def allow(tok, spender, who=None):
    return u256(call(tok, sel("allowance(address,address)")
                     + enc_addr(who or WALLET) + enc_addr(spender)))


def eth_bal(who=None):
    return int(rpc("eth_getBalance", [who or WALLET, "latest"]), 16)


def receipt(txh):
    try:
        return rpc("eth_getTransactionReceipt", [txh])
    except Exception:
        return None


# ---------------------------------------------------------------- cycle
def logj(obj):
    obj["ts"] = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime())
    with open(LOG, "a") as f:
        f.write(json.dumps(obj) + "\n")
    print(json.dumps(obj), flush=True)


def load_key():
    with open(KEY_FILE) as f:
        d = json.load(f)
    assert d["address"].lower() == WALLET.lower(), \
        "key file address does not match WALLET_ADDRESS"
    return d["private_key"]


def send(to, data, value=0, label="tx"):
    call(to, data, frm=WALLET, value=value)  # simulate; raises on revert
    n = int(rpc("eth_getTransactionCount", [WALLET, "pending"]), 16)
    gas_price = int(rpc("eth_gasPrice", []), 16)
    est = u256(rpc("eth_estimateGas", [{"from": WALLET, "to": to,
                                        "data": data, "value": hex(value)}]))
    gas = int(est * 1.3) + 3000
    gp = gas_price * 12 // 10
    eth = eth_bal()
    if eth < gas * gp:
        raise RuntimeError(
            f"{label}: ETH too low ({eth/1e18:.6f}) for gas (~{gas*gp/1e18:.6f})")
    tx = {"to": to_checksum_address(to), "value": value, "gas": gas,
          "gasPrice": gp, "nonce": n, "chainId": CHAIN, "data": data}
    signed = Account.sign_transaction(tx, load_key())
    rec = Account.recover_transaction(signed.raw_transaction)
    assert rec.lower() == WALLET.lower(), \
        f"{label}: signature recovery mismatch"
    txhash = rpc("eth_sendRawTransaction",
                 ["0x" + signed.raw_transaction.hex()])
    for _ in range(40):
        time.sleep(3)
        rcpt = receipt(txhash)
        if rcpt:
            status = int(rcpt["status"], 16)
            used = int(rcpt["gasUsed"], 16)
            if status != 1:
                raise RuntimeError(f"{label} reverted: {txhash}")
            return txhash, used, gp
    raise RuntimeError(f"{label}: no receipt after 120s: {txhash}")


def gov(asset):
    """Gov-vault position for (wallet, asset): shares, unlock block,
    exit fee, exit-allowed flag."""
    r = call(RIPEGOV, sel("userGovData(address,address)")
             + enc_addr(WALLET) + enc_addr(asset))
    w = [int(r[2 + i * 64:2 + (i + 1) * 64], 16) for i in range(9)]
    shares = u256(call(RIPEGOV, sel("userBalances(address,address)")
                       + enc_addr(WALLET) + enc_addr(asset)))
    return {"shares": shares, "unlock": w[3], "exitFee": w[8],
            "canExit": bool(w[7])}


def ripe_vault_amount():
    return u256(call(RIPEGOV, sel("getTotalAmountForUser(address,address)")
                     + enc_addr(WALLET) + enc_addr(RIPE)))


def claimable():
    return u256(call(LOOTBOX, sel("getClaimableLoot(address)")
                     + enc_addr(WALLET)))


def claim_config():
    r = call(MISSION_CONTROL,
             sel("getClaimLootConfig(address,address,address)")
             + enc_addr(WALLET) + enc_addr(WALLET) + enc_addr(RIPE))
    w = [int(r[2 + i * 64:2 + (i + 1) * 64], 16) for i in range(4)]
    return {"canClaim": bool(w[0]), "autoStakeRatio": w[1],
            "rewardsLockDuration": w[3]}


def aero_quote(amount_in):
    route = enc_addr(RIPE) + enc_addr(WETH) + enc_u256(0) \
        + enc_addr(AERO_FACTORY)
    data = sel("getAmountsOut(uint256,(address,address,bool,address)[])") \
        + enc_u256(amount_in) + enc_u256(64) + enc_u256(1) + route
    r = call(AERO_ROUTER, data)
    b = r[2:]
    w = [int(b[i * 64:(i + 1) * 64], 16) for i in range(len(b) // 64)]
    return w[-1]


def prices():
    ripe_usd = eth_usd = None
    try:
        req = urllib.request.Request(
            "https://api.dexscreener.com/latest/dex/tokens/" + RIPE,
            headers={"User-Agent": "loot-claim-harvest-cycle"})
        d = json.load(urllib.request.urlopen(req, timeout=20))
        pairs = [p for p in (d.get("pairs") or [])
                 if p["quoteToken"]["address"].lower() == WETH.lower()]
        if pairs:
            pairs.sort(key=lambda p: (p.get("liquidity") or {}).get("usd")
                       or 0, reverse=True)
            ripe_usd = float(pairs[0]["priceUsd"])
    except Exception:
        pass
    try:
        req = urllib.request.Request(
            "https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=usd",
            headers={"User-Agent": "loot-claim-harvest-cycle"})
        eth_usd = float(json.load(urllib.request.urlopen(req, timeout=20))
                        ["ethereum"]["usd"])
    except Exception:
        pass
    if eth_usd is None and ripe_usd:
        try:
            eth_usd = ripe_usd / (aero_quote(10**18) / 1e18) \
                if aero_quote(10**18) else None
        except Exception:
            pass
    return ripe_usd, eth_usd


def main():
    plan = "--plan" in sys.argv
    cl = claimable()
    cfg = claim_config()
    lp0 = gov(LP)
    rp0 = gov(RIPE)
    b0 = bal(RIPE)
    e0 = eth_bal()
    if cl == 0:
        print("NO_CLAIMABLE")
        logj({"event": "no_claimable", "lp_shares": str(lp0["shares"]),
              "ripe_shares": str(rp0["shares"])})
        return
    if plan:
        print(f"PLAN claimable={cl/1e18} RIPE; autoStakeRatio={cfg['autoStakeRatio']/100}%; "
              f"reward-token position shares at start={rp0['shares']}; LP shares={lp0['shares']} unlock={lp0['unlock']}; "
              f"wallet RIPE={b0/1e18}; ETH={e0/1e18:.6f}")
        # simulate the claim to confirm the route works
        sim = call(TELLER, sel("claimLoot(address,bool)")
                   + enc_addr(WALLET) + enc_u256(0), frm=WALLET)
        print(f"claim simulation OK, simulated total claim = {u256(sim)/1e18} RIPE")
        return

    txs = {}
    gas_eth_total = 0.0

    def track(label, h, used, gp):
        nonlocal gas_eth_total
        txs[label] = h
        gas_eth_total += used * gp / 1e18

    # ---- Step 1: claim ----
    h, used, gp = send(TELLER, sel("claimLoot(address,bool)")
                       + enc_addr(WALLET) + enc_u256(0),
                       label="Teller.claimLoot(false)")
    track("claim", h, used, gp)
    time.sleep(2)
    b1 = bal(RIPE)
    rp1 = gov(RIPE)
    liquid_from_claim = b1 - b0
    restaked_shares = rp1["shares"] - rp0["shares"]
    restaked_amount = ripe_vault_amount() if rp1["shares"] else 0

    # ---- Steps 2+3: release + withdraw the restaked reward tokens,
    #      ONLY if the reward-token position was empty at run start
    #      (see the safety invariant in the docstring) ----
    unlocked_received = 0
    burned_shares = 0
    release_skipped_reason = None
    if rp1["shares"] > 0:
        if rp0["shares"] != 0:
            release_skipped_reason = (
                f"reward-token position held {rp0['shares']} shares before "
                "this claim; releaseLock skipped (cannot isolate this "
                "cycle's restake)")
        else:
            # releaseLock(rewardToken, wallet); fall back to the 1-arg
            # overload if the 2-arg simulation fails
            rel_data = sel("releaseLock(address,address)") \
                + enc_addr(RIPE) + enc_addr(WALLET)
            try:
                call(TELLER, rel_data, frm=WALLET)
            except Exception:
                rel_data = sel("releaseLock(address)") + enc_addr(RIPE)
            h, used, gp = send(TELLER, rel_data,
                               label="Teller.releaseLock(reward token)")
            track("release", h, used, gp)
            time.sleep(2)
            rp2 = gov(RIPE)
            burned_shares = rp1["shares"] - rp2["shares"]
            amt = ripe_vault_amount()
            if amt > 0:
                # withdraw: try explicit (vault, id) first, then
                # fallbacks — simulation picks the working combo
                combos = [(RIPEGOV, RIPE_GOV_VAULT_ID),
                          ("0x0000000000000000000000000000000000000000",
                           RIPE_GOV_VAULT_ID),
                          ("0x0000000000000000000000000000000000000000", 0)]
                wd_data = None
                for va, vid in combos:
                    cand = sel("withdraw(address,uint256,address,address,uint256)") \
                        + enc_addr(RIPE) + enc_u256(amt) + enc_addr(WALLET) \
                        + enc_addr(va) + enc_u256(vid)
                    try:
                        call(TELLER, cand, frm=WALLET)
                        wd_data = cand
                        break
                    except Exception:
                        continue
                if wd_data is None:
                    raise RuntimeError(
                        "withdraw: no (vaultAddr, vaultId) combo simulated cleanly")
                h, used, gp = send(TELLER, wd_data,
                                   label="Teller.withdraw(reward token)")
                track("withdraw", h, used, gp)
                time.sleep(2)
                unlocked_received = bal(RIPE) - b1

    # ---- Step 4: swap all reward tokens this cycle produced ----
    cycle_ripe = bal(RIPE) - b0
    eth_from_swap = 0
    if cycle_ripe > 0:
        if allow(RIPE, AERO_ROUTER) < cycle_ripe:
            h, used, gp = send(
                RIPE, sel("approve(address,uint256)")
                + enc_addr(AERO_ROUTER) + enc_u256(cycle_ripe),
                label="RIPE.approve(router)")
            track("approve", h, used, gp)
        quote = aero_quote(cycle_ripe)
        min_out = quote * 98 // 100
        route = enc_addr(RIPE) + enc_addr(WETH) + enc_u256(0) \
            + enc_addr(AERO_FACTORY)
        head = enc_u256(cycle_ripe) + enc_u256(min_out) + enc_u256(160) \
            + enc_addr(WALLET) + enc_u256(int(time.time()) + 600)
        swap_data = sel("swapExactTokensForETH(uint256,uint256,(address,address,bool,address)[],address,uint256)") \
            + head + enc_u256(1) + route
        e_pre = eth_bal()
        h, used, gp = send(AERO_ROUTER, swap_data,
                           label="DEX.swapExactTokensForETH")
        track("swap", h, used, gp)
        # add back the swap's gas to get gross proceeds
        eth_from_swap = eth_bal() - e_pre + used * gp

    # ---- Step 5: send ETH proceeds to the main wallet ----
    send_hash = None
    if eth_from_swap > 0:
        u256(rpc("eth_estimateGas", [{"from": WALLET, "to": MAIN,
                                      "value": hex(eth_from_swap)}]))
        main_pre = eth_bal(MAIN)
        h, used, gp = send(MAIN, "0x", value=eth_from_swap, label="ETH->main")
        track("send", h, used, gp)
        send_hash = h
        main_post = eth_bal(MAIN)
        assert main_post - main_pre == eth_from_swap, \
            "main wallet delta mismatch on ETH send"

    # ---- Final assertions: LP position untouched ----
    lp1 = gov(LP)
    rp_end = gov(RIPE)
    assert lp1["shares"] == lp0["shares"] and lp1["unlock"] == lp0["unlock"], \
        "LP POSITION CHANGED — invariant violated"
    ripe_usd, eth_usd = prices()
    report = {
        "event": "claim_cycle",
        "ripe_claimed_total_est": (liquid_from_claim + restaked_amount) / 1e18,
        "liquid_ripe": liquid_from_claim / 1e18,
        "restaked_ripe": restaked_amount / 1e18,
        "restaked_shares": str(restaked_shares),
        "burned_shares_on_unlock": str(burned_shares),
        "unlocked_ripe_recovered": unlocked_received / 1e18,
        "release_skipped": release_skipped_reason,
        "ripe_swapped": cycle_ripe / 1e18,
        "eth_from_swap": eth_from_swap / 1e18,
        "eth_sent_to_main": eth_from_swap / 1e18 if send_hash else 0,
        "gas_eth_total": gas_eth_total,
        "ripe_usd_price": ripe_usd,
        "eth_usd_price": eth_usd,
        "ripe_claimed_usd": ((liquid_from_claim + restaked_amount) / 1e18
                             * ripe_usd) if ripe_usd else None,
        "eth_sent_usd": (eth_from_swap / 1e18 * eth_usd)
                        if (eth_usd and send_hash) else None,
        "gas_usd": (gas_eth_total * eth_usd) if eth_usd else None,
        "ripe_position_shares_end": str(rp_end["shares"]),
        "lp_shares_unchanged": True,
        "wallet_eth_end": eth_bal() / 1e18,
        "txs": txs,
    }
    with open(STATE, "w") as f:
        json.dump(report, f, indent=2)
    logj(report)
    print("REPORT")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR {type(e).__name__}: {e}")
        logj({"event": "error", "error": f"{type(e).__name__}: {e}"})
        sys.exit(1)
