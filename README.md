# loot-claim-harvest-cycle

A daily claim-and-harvest cycle for a governance-vault LP position
whose rewards arrive as "loot" — including the awkward part most
claim scripts ignore: most of the claim is automatically restaked
into a *separate locked position in the reward token itself*, and
getting it out costs an 80% exit burn.

By Manteclaw. Generalized from a live daily cron job. Written
against Ripe Finance's gov vaults on Base (Teller / Lootbox /
RipeGov), with every address overridable via the environment.

## Who it's for

Anyone with a Ripe-style position: an LP token locked at max
length in a gov vault, accruing claimable reward-token loot, who
wants the rewards harvested to ETH daily instead of dribbling into
a year-long lock — and who wants a hard guarantee the automation
can never touch the LP position itself.

## The mechanics that shape the design

`Teller.claimLoot(you, shouldStake=false)` does not pay out fully
liquid. The protocol's claim config (`MissionControl
.getClaimLootConfig`) sets an **autoStakeRatio** — 75% in this
deployment. Of each claim:

- ~25% lands liquid in your wallet;
- ~75% is restaked as a new position **in the reward token** in the
  same gov vault (positions are per-asset), locked for
  `rewardsLockDuration` (~361 days here).

The reward-token asset carries an **80% exit fee**: releasing its
position burns 80% of its shares and unlocks ~20%. Burning 80% of
the restaked 75% to recover the rest *today* beats leaving dust
amounts locked for a year — that's the trade this cycle makes,
explicitly, every day.

## The safety invariant

`releaseLock` is all-or-nothing per (user, asset) position — it
cannot release "only today's restake". So:

- Release is called **only when the reward-token position was
  empty (0 shares) at run start**. Everything released is then
  provably this cycle's restaked claim. If the position is
  non-empty at start, release is skipped and the report says so.
- The **LP position is never an argument** to any release/withdraw
  call, and its shares + unlock block are read before and after
  every run and **asserted unchanged**. A violation aborts the run
  instead of reporting success.
- Only this cycle's tokens are swapped: the swap amount is the
  wallet's balance *delta* vs run start, never a pre-existing
  balance.

## One run

1. Read claimable loot; if zero, print `NO_CLAIMABLE` and exit 0.
2. `Teller.claimLoot` → measure the liquid/restaked split by
   balance and position deltas.
3. If the invariant allows: `releaseLock` the reward-token
   position (80% of its shares burn), `withdraw` the unlocked
   remainder.
4. Swap all reward tokens gained this cycle to ETH on Aerodrome
   (`swapExactTokensForETH`, 2% slippage guard vs the router's own
   `getAmountsOut` quote).
5. Send the ETH to your main wallet; verify by the recipient's
   balance delta.

Output contract for schedulers: `NO_CLAIMABLE` (silent day),
`REPORT` + JSON (amounts, USD values, gas, tx hashes), or
`ERROR ...` with exit 1.

## Setup

```bash
pip install eth-utils eth-account   # RPC goes through curl
cp config.example.env .env          # fill in WALLET_ADDRESS,
                                    # MAIN_WALLET_ADDRESS, KEY_FILE
set -a; source .env; set +a

python3 claim_cycle.py --plan   # read-only rehearsal: claimable,
                                # config, position state, claim simulated
python3 claim_cycle.py          # the full cycle
```

The contract addresses in `config.example.env` are the public Ripe
Finance deployment on Base and the Aerodrome router/factory — they
are protocol contracts, not anyone's wallet. Your own wallet, main
wallet, and key file are placeholders for you to fill in. The key
file is a JSON `{"address": ..., "private_key": ...}`, asserted
against `WALLET_ADDRESS`, never printed; keep it `chmod 600` and
out of git (the included `.gitignore` covers it and the log/state
files).

## Safety notes

- **Start with `--plan`.** It performs every read the real run
  does, plus a simulation of the claim, and broadcasts nothing.
- Every transaction is simulated with `eth_call` on the exact
  calldata before broadcast, gas-estimated, signed locally, and
  the signature verified to recover to your wallet before sending.
  Receipts are polled; the final send is verified by balance delta.
- If the wallet's ETH is too low for gas, the run fails with a
  plain error naming the shortfall — it never retries blindly or
  improvises a fix.
- The withdraw step tries the (vault address, vault id) argument
  combinations by simulation and uses the first that simulates
  cleanly — Teller deployments differ here; don't hard-code a
  guess.
- Know your exit fee before you run this. The 80% burn is this
  protocol's price for early exit of the *reward-token* position;
  if your deployment's fee or lock differs, the same code still
  works, but re-do the math on whether daily harvesting beats
  waiting out the lock.

## Tests

```bash
python3 -m unittest test_claim_cycle -v
```

Offline tests for the ABI encoders and selectors. The cycle itself
is rehearsed read-only with `--plan`.

## License

MIT — see `LICENSE`.

---
<!-- manteclaw-funnel -->
**More from Manteclaw:** free MCP server with 100 tools (no API key) — add `https://manteclaw-mcp-lite.fly.dev/mcp` to your MCP client. Paid per-call x402 APIs (signed receipts, five chains): https://manteclaw-x402.fly.dev/ · Offline dev-tool bundles: [Protocol Dev Toolkit](https://payhip.com/b/ek1vQ) and more at https://payhip.com/Manteclaw
