# VaultPilot — Implementation Plan

> An MCP server that lets AI assistants **analyze and manage** a player's Destiny 2
> inventory, vault, quests, currencies, triumphs, and weekly priorities using the
> official [Bungie.net API](https://bungie-net.github.io/) — reading private data
> *and* performing guarded item transfers/equips on the user's behalf.

**Status (v0.2.0):** Milestones M0–M7 are implemented. The server runs on the current
MCP SDK, reads live data through the Bungie API, and performs guarded transfers/equips.
See §8 for what each milestone delivered and §15 for what remains — chiefly a first run
against a real account, which needs the owner's Bungie application and sign-in. The
README is the user-facing setup guide; this document is the design and its history.

> **A note on the `feat/mock-foundation-phase1-2` branch.** That branch holds a
> well-built *TypeScript* mock-first foundation (10 tool contracts, tests, two strong
> design docs). We are **not building on it** — we stay on Python and the official MCP
> SDK — but we have
> **harvested its design**: the response envelope, the response-size policy, the
> mock-first phasing, the recommendation guardrails, and the OAuth scope correction
> below all come from it. The branch stays on the remote as a design reference.

- **Language / runtime:** Python (3.11+)
- **MCP framework:** [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
  2.x (`MCPServer`; it was called `FastMCP` in 1.x, which this plan originally targeted)
- **Transport:** local **stdio** (decided — see §7)
- **Auth:** Full Bungie OAuth2 (Authorization Code flow) so the server reads the
  signed-in user's *own* private inventory/vault **and** can move/equip their items.
- **Scope:** **Read + act.** VaultPilot reads *and* performs item transfers and
  equips. Write actions are guarded, reversible-by-nature, and never destructive
  (see §12). Bungie scopes required: `ReadDestinyInventoryAndVault` **and**
  `MoveEquipDestinyItems`.

---

## 1. Where this started

When this plan was written nothing existed in Python: the connector had to be built
from scratch, on a design harvested from the TS branch. The sections below are that
design; where the implementation deliberately departed from it, the text says so.

## 2. The three hard problems (where the time actually goes)

### 2.1 Bungie OAuth2 — not just an API key
Reading a player's private inventory/vault — and moving/equipping items — requires an
OAuth2 **access token**. An API key alone only unlocks public + manifest data. Key
facts (verified against current Bungie docs):

- **Authorize URL:** `https://www.bungie.net/en/OAuth/Authorize`
- **Token URL:** `https://www.bungie.net/Platform/App/OAuth/Token/`
- Every API request must also send the `X-API-Key` header.
- **Scopes are fixed by the Bungie app's checkboxes, NOT passed in the authorize
  URL.** Bungie does *not* accept a dynamic `scope` query parameter — the granted
  scope is whatever you ticked when registering the app. (So the `BUNGIE_OAUTH_SCOPE`
  value in `.env` is documentation only; it is never sent on the wire.)
- Scopes we need: **`ReadDestinyInventoryAndVault`** (covers `profileCurrencies`,
  `profileInventory`, `characterInventories`, vendor receipts, milestones,
  progression) **and `MoveEquipDestinyItems`** (transfer/equip/lock).
- **Access token lives ~1 hour**; refresh via the token endpoint.
- **Refresh token lives up to 90 days**, renewed for another 90 on each refresh, to a
  hard 1-year ceiling — after which the user must re-authorize.
- Apps can be **Confidential** (has a client secret → use HTTP Basic auth on the token
  endpoint) or **Public**. We register a **Confidential** app.

**Design implication:** we need durable, secure token storage with transparent
refresh-on-expiry. This is the single biggest piece of the project.

### 2.2 The Destiny Manifest
The API returns items as numeric `itemHash` values, not names. To say *"you have 3
Gjallarhorns in your vault"* we must join those hashes against the **Destiny
Manifest** — a large, versioned set of definition tables (item, stat, class,
record/triumph, milestone, bucket, etc.).

- Fetch via `GET /Destiny2/Manifest/`, which returns versioned paths to the JSON
  world-content and the mobile SQLite content.
- Large and changes on each game patch, so it must be **cached on disk and
  version-checked**, not downloaded per request. Cache metadata: `version`,
  `updatedAt`, `ttl`, optional checksum; serve stale-while-revalidate.
- We only need a subset of definition tables for the features in scope.

### 2.3 MCP tool-surface design
Raw Bungie `GetProfile` responses are deeply nested and enormous. The value VaultPilot
adds is **shaping** that data into compact, LLM-friendly tool outputs so an assistant
can reason without drowning in JSON. Outputs are manifest-resolved (names, not hashes),
summarized, and carry provenance (`sourceComponent`, `retrievedAt`).

---

## 3. Core data flow

```
AI assistant ──(MCP/stdio)──▶ VaultPilot server
                                  │
                                  ├─ ensure valid OAuth token (refresh if stale)
                                  ├─ resolve membershipType + destinyMembershipId
                                  │     via GetMembershipsForCurrentUser
                                  ├─ READ:  GET /Destiny2/{type}/Profile/{id}/?components=...
                                  ├─ ACT:   POST TransferItem / EquipItem  (guarded)
                                  ├─ join itemHashes ▶ cached Manifest definitions
                                  └─ shape ▶ compact JSON envelope ▶ back to assistant
```

Key Bungie endpoints:
- `GetMembershipsForCurrentUser` — find the player's platform + membership id.
- `Destiny2.GetProfile` with **components** (the read workhorse):
  - `100` Profiles, `200` Characters
  - `102` ProfileInventories (**the vault**)
  - `201` CharacterInventories, `205` CharacterEquipment
  - `103/105` Currencies / platform silver, `104` ProfileProgression
  - `202` CharacterProgressions (weekly milestones / "priorities")
  - `900` Records (**triumphs**), `1100` Metrics
- `Destiny2.GetDestinyManifest` — manifest version + paths.
- **Write endpoints** (require `MoveEquipDestinyItems`):
  - `Destiny2.TransferItem` — vault ⇄ character.
  - `Destiny2.EquipItem` / `Destiny2.EquipItems` — equip gear on a character.
  - `Destiny2.SetItemLockState` — lock/unlock (later).

> Note: component numbers and manifest shapes shift over time — confirm against the
> live [API spec](https://bungie-net.github.io/) at implementation time.

---

## 4. Proposed MCP tools

Every tool returns a consistent **envelope** (harvested from the TS branch):

```
{ "data": <payload>, "meta": { "requestId", "detail", ... }, "warnings": [ ... ] }
```

**Response-size policy (mandatory for list-heavy tools):** default
`detail="summary"`, optional `detail="full"`; `limit`/`cursor` pagination; hard cap
`limit <= 100` with truncation noted in `meta`.

### Auth & system
| Tool | Purpose |
|------|---------|
| `auth_start` | Return Bungie authorize URL + state nonce, with next steps. |
| `auth_complete` | Finish sign-in from the address Bungie redirected the browser to (no local listener needed — see §8, M2). |
| `auth_status` | Current auth state (authenticated / expired / missing / not configured), verified with Bungie, with masked account info. |
| `auth_logout` | Clear local token state. |
| `manifest_status_get` | Manifest cache version, age, staleness. |

### Read (require `ReadDestinyInventoryAndVault`)
| Tool | Purpose |
|------|---------|
| `get_account_summary` | Characters, light/power, playtime, platform — orientation. |
| `get_vault` | Account vault contents (component 102), grouped by item type. |
| `get_character_inventory` | Inventory + equipped gear for a character (201/205). |
| `get_currencies` | Glimmer, Legendary Shards, Bright Dust, etc. (103/105). |
| `get_quests` | Active quests / pursuits with step + objective progress. |
| `get_weekly_priorities` | Pinnacle/powerful milestones still available this week (202). |
| `get_triumphs` | Triumph/record progress; filter by completed/incomplete or search. |
| `search_items` | Find items across vault + characters by name/type/tier. |
| `recommendations_get` | Conservative, confidence-gated, advisory suggestions (see §12). |

### Act (require `MoveEquipDestinyItems`) — guarded, see §12
| Tool | Purpose |
|------|---------|
| `transfer_item` | Move an item vault ⇄ character (and between characters via vault). |
| `equip_item` | Equip an item already on a character. |

Read tools return a compact dict (names, counts, progress %), never raw Bungie JSON.
Write tools echo back the resolved item name + before/after location so the assistant
can confirm what changed.

## 5. Project layout

As built:

```
vaultpilot/
├── README.md                    ← setup guide
├── PLAN.md                      ← this file
├── pyproject.toml               ← deps: mcp (2.x), httpx, pydantic, pydantic-settings
├── .env.example                 ← credentials template (.env itself is gitignored)
├── src/vaultpilot/
│   ├── server.py                ← MCPServer instance, tool schemas, result/error packaging
│   ├── runtime.py               ← wiring: live or mock ToolContext
│   ├── config.py                ← settings + cwd-independent .env discovery
│   ├── envelope.py              ← {data, meta, warnings} helper, paging, error taxonomy
│   ├── domain.py                ← compact models the tools return
│   ├── shaping.py               ← raw Bungie JSON → domain models (pure)
│   ├── auth/
│   │   ├── oauth.py             ← authorize URL, code→token, refresh
│   │   ├── callback.py          ← redirect parsing (+ optional https loopback)
│   │   ├── manager.py           ← fresh-token guarantee, serialized refresh
│   │   └── token_store.py       ← owner-only token file, atomic writes
│   ├── bungie/
│   │   ├── client.py            ← httpx client; X-API-Key; envelope decoding; retry rules
│   │   ├── profile.py           ← membership choice + cached GetProfile
│   │   ├── actions.py           ← TransferItem / EquipItem (the only writes)
│   │   └── manifest.py          ← download/cache/version-check + hash lookups
│   ├── services/                ← swappable interfaces, live + mock
│   │   ├── auth_service.py
│   │   ├── profile_service.py   ← protocol + mock
│   │   ├── live_profile.py      ← Bungie-backed implementation
│   │   ├── item_moves.py        ← write planning / guardrails (pure)
│   │   └── recommendation_engine.py
│   ├── tools/registry.py        ← tool logic (thin: validate → call → shape)
│   ├── authorize.py             ← `vaultpilot-authorize` CLI
│   └── doctor.py                ← `vaultpilot-doctor` CLI
└── tests/                       ← offline; a fake Bungie serves fixtures/
    └── fixtures/                ← real manifest subset + synthetic profile
```

## 6. Error taxonomy

Normalize Bungie failures into internal categories (harvested from TS branch) so tools
fail predictably: `AuthError`, `RateLimitError`, `UpstreamError`, `NotFoundError`.
Surface them in the envelope's `warnings`/error channel; never leak raw tokens.

## 7. Key risks & decisions to lock early

1. **Token storage location & encryption** — local file (dev) vs OS keyring vs
   encrypted-at-rest. *Decided for v1:* a plain JSON file under `~/.vaultpilot`, readable
   only by its owner (`0600`, written atomically). Encrypting it with a key stored next
   to it would add nothing; an OS-keyring store is the meaningful upgrade (see §15).
2. **Manifest footprint** — full SQLite manifest is large; prefer fetching only the
   needed JSON component tables to keep the install light.
3. **Single-user vs multi-user** — plan assumes one signed-in user. Multi-account
   support would change the token store and tool signatures; defer unless needed.
4. **Transport** — **Decided: local stdio.** Targets local desktop MCP clients and
   makes OAuth simple via a loopback redirect. Code stays transport-agnostic so
   HTTP/SSE can be added later if a hosted deployment is ever needed.
5. **Write-action safety** — now that we move/equip, a wrong call mutates the user's
   game state. Mitigations in §12 are mandatory, not optional.

## 8. Milestones

All done. What each delivered, and where it departed from the original plan:

### M0 — Project scaffold ✅
`pyproject.toml`, package skeleton, MCP server over stdio, `ping`.

### M1 — Mock-first tool surface ✅
Every §4 tool against mocked services, with the envelope, response-size policy and
recommendation guardrails, plus contract tests. Mock data is now opt-in
(`VAULTPILOT_MODE=mock`): an unconfigured server answers with setup instructions rather
than plausible-looking fake inventory.

### M2 — Bungie OAuth2 ✅
Authorization-code flow, token store with transparent refresh, the
`vaultpilot-authorize` CLI. *Departure:* the primary path is "paste the redirected
address" rather than a local callback listener. Bungie requires an **https** redirect, so
a listener needs a TLS certificate and a browser warning to click through; pasting needs
neither and works everywhere. The same flow is available in-chat via
`auth_start` → `auth_complete`. (`--serve` remains for those who have a certificate.)

### M3 — Manifest pipeline ✅
`GetDestinyManifest` → the twelve needed tables, stream-parsed and cut down to the fields
in use → one SQLite file keyed by `(table, hash)`, with version checks and
stale-while-revalidate. Measured against the live manifest: ~5 MB downloaded, ~3 s to
build, ~50 MB peak memory, 33 MB on disk.

### M4 / M5 — Live read tools ✅
Membership resolution (Cross Save aware), cached `GetProfile` by component set, and
shaping into compact models. All read tools from §4 are live: account, vault, character
inventory, search, currencies, quests, weekly priorities, triumphs, recommendations.

### M6 — Write actions ✅
`transfer_item` / `equip_item` behind the §12 guards: planned on a fresh snapshot,
validated before anything is sent, and never replayed after a transport error.

### M7 — Hardening ✅
Bungie error/throttle mapping, token-expiry edges, profile caching, `vaultpilot-doctor`,
setup docs, CI (lint + tests). Also the port to MCP SDK 2.x: the SDK renamed `FastMCP`
and the 1.x-era server no longer started on a fresh install.

## 9. Manifest caching

`ManifestCache` with versioned metadata + component access. Local file cache with
index (`version`, `updatedAt`, `ttl`, checksum). Fetch-on-miss + stale-while-revalidate;
explicit refresh path. Integrity check before serving; safe fallback (limited output +
warning) when the manifest is unavailable.

## 10. Data normalization

Stable domain models separate raw Bungie shapes from tool outputs. Resolve hashes via
the manifest layer; keep provenance (`sourceComponent`, `retrievedAt`); mark
unknown/missing fields explicitly rather than silently dropping; produce compact
`summary` views first, enrich on `detail="full"`.

## 11. Recommendation engine

Conservative, deterministic rules (advisory only). Categories: `vault_hygiene`,
`power_progression`, `objective_priorities`. Each recommendation carries `why`,
`evidence`, `confidence`, `safetyNotes`, `category`; emitted only above a confidence
threshold with required evidence, else `"insufficient_data"`.

## 12. Safety & write-action guardrails

We now perform writes, so safety is first-class:

- **Least-privilege scope:** request only `ReadDestinyInventoryAndVault` +
  `MoveEquipDestinyItems`. No clan/admin scopes.
- **No destructive operations, ever:** VaultPilot will **not** dismantle, delete,
  shard, or discard items — only transfer/equip/lock, all reversible. No
  `SetItemLockState` to delete; no vendor-sell.
- **Non-destructive language** in all recommendation/text output: avoid
  `dismantle`/`delete`/`trash`/`junk`/`scrap`/`purge`; prefer "consider reviewing",
  "candidate for evaluation". (Harvested guardrail from the TS branch.)
- **Write tools never auto-fire:** `transfer_item`/`equip_item` act only on explicit,
  fully-specified instructions (item instance id + destination), and the response
  echoes the before/after state for confirmation. Recommendations are advisory and
  never execute actions themselves.
- **Secrets:** env vars only; token values redacted in logs; token file locked to
  owner read/write where the OS supports it.
- **Read-only enforcement** still applies to every read tool by construction.

## 13. Test plan

- **Unit:** schema validation, normalization mappers, recommendation rules, cache
  policy, response-size policy (`summary` vs `full`, limit bounds, cursor metadata).
- **Integration:** tool handlers against mocked token store / manifest / Bungie API;
  OAuth localhost callback flow; error propagation (rate limit, expired token,
  malformed payload). Write tools tested against a throwaway character.
- **Quality gates:** typecheck/lint/test in CI; critical modules ≥ 80% coverage.

## 14. Mock-first build philosophy

Mirroring the TS branch: build the entire MCP surface against mocked services first
(M0–M1), then swap in real Bungie integration table by table (M2–M6). This lets us
nail the tool contracts and assistant-facing shapes before fighting live-API
variability.

## 15. What remains

1. **First run with a real sign-in.** The live suite in `e2e/` (`pytest e2e -rs`, also
   run nightly by `live-e2e.yml`) has run with a real API key against a real public
   profile: account, equipped gear, milestones, triumphs and Bungie's error behaviour
   are verified, and that run reshaped several rules (power only from Attack/Defense,
   the crafted-or-enhanced flag, raid progress by encounters, tiered triumphs, triumphs
   scoped to the in-game tree). Still unexercised with real credentials: the OAuth
   round trip, the private components (vault, carried items, currencies, quests) and
   real transfers/equips. The same suite covers them once a sign-in exists; fix anything
   a real payload shakes out in `shaping.py` and mirror it in the fixtures.
2. **Possible next features**, none required for the above:
   - Item detail (perks, stats) via `GetItem` — list tools deliberately stay light.
   - `SetItemLockState`, `PullFromPostmaster`, loadouts.
   - An OS-keyring token store.
   - Seasonal challenges and vendor data in the weekly view.

---

### Sources
- [Bungie.net API portal](https://bungie-net.github.io/)
- [Bungie OAuth Documentation (wiki)](https://github.com/Bungie-net/api/wiki/OAuth-Documentation)
- [Bungie API Scopes (wiki)](https://github.com/Bungie-net/api/wiki/Scopes)
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [Build an MCP server (docs)](https://modelcontextprotocol.io/docs/develop/build-server)
- Design reference: `feat/mock-foundation-phase1-2` branch (TypeScript mock-first foundation)
