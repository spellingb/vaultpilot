# VaultPilot

VaultPilot is an [MCP](https://modelcontextprotocol.io) server that lets an AI assistant
work with your Destiny 2 account through the official
[Bungie.net API](https://bungie-net.github.io/): it reads your characters, vault,
inventory, currencies, quests, weekly milestones and triumphs, and — only when you ask —
moves or equips items. It cannot delete, dismantle or spend anything.

It runs locally on your machine, over stdio, launched by your MCP client (Claude Code,
Claude Desktop, …). Your Bungie sign-in stays on your computer.

- [Setup](#setup) — about ten minutes, most of it on bungie.net
- [Tools](#tools)
- [Safety](#safety)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Live end-to-end tests](#live-end-to-end-tests)
- [What has and has not been verified](#what-has-and-has-not-been-verified)

## Setup

You need Python 3.11 or newer, a Bungie.net account that plays Destiny 2, and an MCP
client.

### 1. Install

```bash
git clone https://github.com/spellingb/vaultpilot.git
cd vaultpilot
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e .
```

### 2. Register a Bungie application

Bungie's API needs an application of your own (free, takes a minute). Go to
<https://www.bungie.net/en/Application>, choose **Create New App**, and fill in:

| Field | Value |
|-------|-------|
| Application Name | anything, e.g. `VaultPilot (personal)` |
| Application Status | Private |
| OAuth Client Type | **Confidential** |
| Redirect URL | `https://localhost:7777/callback` |
| Scope | tick **Read your Destiny 2 information (Vault, Inventory, and Vendors)…** and **Move or equip Destiny gear and other items** |
| Origin Header | leave empty |

(Leave the second scope unticked if you only want read access, and set
`VAULTPILOT_READ_ONLY=true` in step 3.)

After saving, the app page shows three values you need next: **API Key**,
**OAuth client_id** and **OAuth client_secret**.

### 3. Configure

```bash
cp .env.example .env
```

Edit `.env` and paste the three values:

```ini
BUNGIE_API_KEY=...
BUNGIE_CLIENT_ID=...        # a number
BUNGIE_CLIENT_SECRET=...
```

`.env` is gitignored. Keep the client secret private.

### 4. Sign in

```bash
vaultpilot-authorize
```

This opens Bungie's approval page in your browser. After you approve, Bungie sends the
browser to `https://localhost:7777/callback?code=…`. **That page will fail to load — this
is expected**; nothing needs to be listening there. Copy the whole address from the
browser's address bar and paste it into the terminal.

VaultPilot then stores your tokens in `~/.vaultpilot/tokens.json` (readable only by you),
confirms which Bungie account it reached, and downloads Destiny's item definitions (a few
seconds, once). The sign-in renews itself for as long as VaultPilot is used at least once
every 90 days.

### 5. Check

```bash
vaultpilot-doctor
```

The doctor walks the whole chain — configuration, reaching Bungie, definitions, sign-in,
your characters, your vault — and tells you exactly which step needs attention. It only
reads; it never changes your inventory. When everything passes it prints the command for
step 6 with the right path for your machine.

### 6. Connect your MCP client

Use the absolute path to the `vaultpilot` launcher inside the virtual environment
(`vaultpilot-doctor` prints it).

**Claude Code**

```bash
claude mcp add vaultpilot -- /absolute/path/to/vaultpilot/.venv/bin/vaultpilot
```

**Claude Desktop** — add to `claude_desktop_config.json`, then restart the app:

```json
{
  "mcpServers": {
    "vaultpilot": {
      "command": "/absolute/path/to/vaultpilot/.venv/bin/vaultpilot"
    }
  }
}
```

On Windows the launcher is `.venv\Scripts\vaultpilot.exe`.

Then ask your assistant something like *"What's in my vault?"*, *"Which weekly milestones
do I still have open?"* or *"Move my highest-power hand cannon to my Warlock."*

## Tools

Every tool returns `{ "data", "meta", "warnings" }`. List tools return a compact page by
default (`detail="summary"`, `limit` 25, at most 100) and a `cursor` for the next page;
`detail="full"` returns every field. A failed call has the same shape plus an `error`
with a `code`, `message` and usually a `hint` saying what to do.

| Tool | What it does |
|------|--------------|
| `get_account_summary` | Bungie name, platform, characters (id, class, power, playtime). Start here: other tools take its `character_id` values. |
| `get_vault` | Vault space used, counts by type and slot, and a page of items (filter by `item_type`, `tier`). |
| `get_character_inventory` | One character's equipped gear, carried items and Postmaster. |
| `search_items` | Find items across the vault and all characters by name/type, rarity, element, class, location or minimum power. |
| `get_currencies` | Glimmer, Bright Dust, …; `detail="full"` adds upgrade materials. |
| `get_quests` | Quests and bounties with progress; nearly finished and tracked ones first. |
| `get_weekly_priorities` | Weekly/daily milestones still open per character, with the reset time. |
| `get_triumphs` | Triumph score, seal/title progress, and the triumphs on the in-game Triumphs screen, closest to completion first (filter by `status`, `category`, `query`). |
| `recommendations_get` | Conservative, evidence-backed suggestions (power upgrades, open objectives, storage). Advisory only. |
| `transfer_item` | Move one item to the vault or to a character. **Changes your inventory.** |
| `equip_item` | Equip an item a character is carrying. **Changes your loadout.** |
| `auth_status`, `auth_start`, `auth_complete`, `auth_logout` | Check, begin, finish and clear the Bungie sign-in from inside the assistant. |
| `manifest_status_get`, `ping` | Definitions cache status; liveness check. |

## Safety

- **Nothing destructive exists.** The only write calls VaultPilot can make are Bungie's
  `TransferItem` and `EquipItem`. Both are reversible. There is no code path that
  dismantles, deletes, sells, infuses or locks anything.
- **Writes are explicit.** `transfer_item` and `equip_item` act on one exact
  `item_instance_id` and an explicit destination. They are planned against a fresh read
  of your inventory and refuse, before contacting Bungie, to move equipped or Postmaster
  items, equip a second exotic, or equip another class's armor. The response shows the
  before and after state (and what an equip replaced, so it can be undone).
- **Recommendations never act.** They carry evidence, a confidence and caveats, and use
  non-destructive language by design.
- **Read-only mode.** `VAULTPILOT_READ_ONLY=true` removes the two write tools entirely.
- **Secrets stay local.** Tokens are stored in a file only your user can read and are
  never written to logs or tool output. MCP clients that honour tool annotations will see
  the write tools marked as non-read-only and can ask before running them.

## Configuration

Settings come from environment variables or a `.env` file. The `.env` file is looked up
in this order: `$VAULTPILOT_ENV_FILE`, the current directory, the project folder (for the
`pip install -e .` setup above), then `~/.vaultpilot/.env` — so the server finds it no
matter which directory your MCP client starts it from.

| Variable | Default | Purpose |
|----------|---------|---------|
| `BUNGIE_API_KEY`, `BUNGIE_CLIENT_ID`, `BUNGIE_CLIENT_SECRET` | — | Your Bungie application's credentials (required). |
| `BUNGIE_REDIRECT_URI` | `https://localhost:7777/callback` | Must match the app's Redirect URL. |
| `BUNGIE_MEMBERSHIP_ID` | auto | Pick a specific Destiny account if your Bungie login has several without Cross Save. |
| `VAULTPILOT_READ_ONLY` | `false` | `true` removes `transfer_item` and `equip_item`. |
| `VAULTPILOT_MODE` | `live` | `mock` serves canned data with no network or credentials (demos, development). |
| `VAULTPILOT_HOME` | `~/.vaultpilot` | Where tokens and the definitions cache live. |
| `TOKEN_STORE_PATH`, `MANIFEST_CACHE_DIR` | `tokens.json`, `manifest` | Relative to `VAULTPILOT_HOME`, or absolute. |
| `MANIFEST_CHECK_INTERVAL_HOURS` | `6` | How often to ask Bungie whether definitions changed. |
| `VAULTPILOT_USER_AGENT` | `VaultPilot/<version>` | User-Agent sent to Bungie. |
| `LOG_LEVEL` | `INFO` | Logs go to stderr (your MCP client's server log). |

## Troubleshooting

Run `vaultpilot-doctor` first — it pinpoints most problems. Common ones:

| Symptom | Cause and fix |
|---------|---------------|
| Tools answer `not_configured` | The server did not find your credentials. Check the `.env` location (see [Configuration](#configuration)) or pass the variables in your MCP client's server config. |
| `auth_error`: not signed in / sign-in expired | Run `vaultpilot-authorize` again. |
| Sign-in fails with *Cannot parse client_id* | `BUNGIE_CLIENT_ID` must be the numeric **OAuth client_id**, not the API key. |
| Sign-in fails with *AuthorizationCodeInvalid* | The pasted address was already used or is more than a few minutes old. Start `vaultpilot-authorize` again. |
| Sign-in fails with *State mismatch* | The pasted address came from a different attempt. Use the address from the tab opened by the current run. |
| The approval page lands on "This site can't be reached" | Expected. Copy that page's address and paste it. |
| `OriginHeaderDoesNotMatchKey` | The app's **Origin Header** field is restricting requests. Clear it (or set it to `*`) on the app page and save. |
| *Bungie did not return the ProfileInventories (102) component* | The app lacks the read scope. Tick it on the app page, save, and run `vaultpilot-authorize` again. |
| `transfer_item` / `equip_item` fail with a scope error | Tick **Move or equip Destiny gear and other items** on the app page, save, re-authorize. |
| *Gear can only be changed from orbit…* | Destiny only allows equipping from orbit, a social space, or offline. |
| *Bungie.net's Destiny API is offline* | Scheduled maintenance; try later. |
| First call is slow or says definitions are downloading | First run only; retry in a few seconds. `manifest_status_get` shows progress. |

## Development

```bash
pip install -e ".[dev]"
pytest                 # offline: a fake Bungie serves real definitions + a synthetic profile
pytest e2e -rs         # live: the real Bungie API (see below)
ruff check .
VAULTPILOT_MODE=mock vaultpilot      # run the server on canned data, no credentials
```

Layout:

```
src/vaultpilot/
├── server.py            MCP server: tool schemas, result/error packaging
├── runtime.py           wiring (live or mock context)
├── config.py            settings + .env discovery
├── envelope.py          {data, meta, warnings} envelope, paging, error taxonomy
├── domain.py            compact models the tools return
├── shaping.py           raw Bungie JSON -> domain models (pure functions)
├── auth/                OAuth flow, token store, refresh
├── bungie/              API client, manifest cache, profile reads, item actions
├── services/            profile/auth/recommendation services (live + mock), move planning
├── tools/registry.py    tool logic, independent of MCP
├── authorize.py         `vaultpilot-authorize`
└── doctor.py            `vaultpilot-doctor`
```

See [PLAN.md](PLAN.md) for the design and its history.

## Live end-to-end tests

`pytest` on its own never touches the network. A second suite in `e2e/` runs the real
code against the real Bungie API:

```bash
pytest e2e -rs        # -rs lists what was skipped, and why
```

It uses the same settings as the server (`.env` or environment variables), and runs as
much as the credentials allow:

| You provide | What gets tested live |
|-------------|-----------------------|
| nothing | Definitions: download, cache, and the facts the code relies on (slot names, vault capacity, "every exotic carries the one-exotic label", …). |
| `BUNGIE_API_KEY` | + The key is accepted; this week's milestones resolve against the definitions; missing sign-in and unknown accounts are reported correctly. |
| + `VAULTPILOT_E2E_BUNGIE_NAME=Name#1234` | + That player's **public** profile through the real tools: account, characters, equipped gear, weekly milestones and triumphs. |
| + a sign-in (`vaultpilot-authorize`) | + Everything on your own account: vault, inventories, currencies, quests, recommendations, and `vaultpilot-doctor`. |
| + `VAULTPILOT_E2E_ALLOW_WRITES=1` | + One transfer round trip: a spare vault weapon to a character and straight back. |

An API key alone only reaches what a player has made public. Bungie requires the
sign-in for the vault, carried items, currencies, quests and any transfer, so those
tests are skipped — with the reason shown — until one is present. With only a key, the
suite also checks that such data is *reported as unavailable* rather than returned
empty.

Real accounts change, so the tests assert invariants ("every equipped item resolves to
a name", "used ≤ capacity", "at most one exotic weapon equipped") rather than exact
values. A run during Bungie maintenance is skipped, not failed.

### Running it automatically

`.github/workflows/live-e2e.yml` runs the suite every night, on demand (**Actions →
Live E2E → Run workflow**), and whenever the live tests themselves change. GitHub only
schedules workflows, and only offers the Run button, for workflow files on the default
branch — so the nightly run starts once this is merged to `master`. To give it
credentials, add repository secrets under **Settings → Secrets and variables →
Actions**:

- `BUNGIE_API_KEY` — your Bungie application's API key.
- `VAULTPILOT_E2E_BUNGIE_NAME` — optional; your Bungie Name, e.g. `Guardian#1234`.

Without the key the workflow still runs the definitions checks and skips the rest.
Because this repository's job logs are public, the Bungie Name is stored as a secret
(GitHub masks it) and the tests mask the account and character ids they look up.

The signed-in and write tests are meant for your own machine: Bungie issues a new
refresh token every time one is used, which does not fit a stored CI secret well. (If
you want them in CI anyway, the suite accepts `BUNGIE_CLIENT_ID`,
`BUNGIE_CLIENT_SECRET` and a `VAULTPILOT_E2E_REFRESH_TOKEN` to start from.)

## What has and has not been verified

- **Against the live Bungie API, with a real API key and a real public profile**
  (`pytest e2e`): the definitions pipeline; how Bungie reports errors (missing or bad
  key, missing sign-in, unknown and malformed account ids); player lookup and Cross Save
  handling; and, through the real tools and the MCP layer, the account summary, equipped
  gear, weekly milestones and triumphs. That first real run found and fixed several
  things a synthetic account could not: non-gear stats mistaken for power, the
  crafted/enhanced flag, raid progress by encounters, tiered triumphs, and triumphs
  scoped to the in-game Triumphs screen rather than every record Bungie keeps.
- **Against a fake Bungie in the test suite** (real definition data, a synthetic account
  built from real hashes and shaped like the real payloads): everything else — the OAuth
  exchange and refresh, vault/inventory/currency/quest reads, both write actions and
  their guardrails, and the MCP protocol layer including a real stdio subprocess.
- **Not yet exercised with a real sign-in:** the OAuth round trip, the private parts of
  a profile (vault, carried items, currencies, quests), and real transfers/equips. The
  [live suite](#live-end-to-end-tests) covers these as soon as you have signed in on
  your machine: `pytest e2e -rs`, plus `VAULTPILOT_E2E_ALLOW_WRITES=1` for one transfer
  there and back.
