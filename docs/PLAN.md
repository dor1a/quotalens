# Plan

Every milestone below is built, and 0.1.0 is the first release. Each item is marked as decided, proposed or open. Proposed items are what development started from and can still change.

## Why

A few Claude and Codex subscriptions are in use at once, each signed in on more than one machine. Each tool shows its own account's limits (the usage panel and `/usage` in Claude Code, `/status` in Codex), one account at a time and only where it runs. Nothing shows all accounts side by side, so finding which account still has room, and when a full one resets, means opening each tool in turn.

## What the tools offer

Read from the official documentation and, where noted, from the tools' sources and local files. The services can change any of this, so the watcher keeps what it reads in a general form (see P3).

| | Claude | Codex |
| -- | -- | -- |
| Official way to read the limits without a person | Send `/usage` as a prompt: the assistant message that carries the report also carries `usage_report`, documented in the TypeScript Agent SDK as `SDKUsageReport` (experimental, SDK 0.3.273 and later, a claude.ai login only). `rate_limits.limits[]` has `kind`, `group`, `percent`, `resets_at` (ISO 8601), `scope` (model and surface display names), `severity`, `is_active`. The Python SDK drops the field, so the watcher reads the CLI's own stream-json (measured with CLI 2.1.332, 2026-12-01) | `codex app-server` (JSON-RPC over stdio): `initialize`, `initialized`, then `account/rateLimits/read`. Each window has `usedPercent`, `windowDurationMins` and `resetsAt` (Unix seconds) |
| What does not work | A `claude setup-token` token: it can only make model requests, so no `usage_report` comes back | `codex exec --json`: its events carry token counts only |
| One account apart from another | `CLAUDE_CONFIG_DIR` per account (the documentation suggests it for running several accounts side by side). On Linux the login is kept in that directory | `CODEX_HOME` per account, with `cli_auth_credentials_store = "file"` so the login is `auth.json` in that directory |
| Signing in inside a container | `claude auth login`: copy the URL to a browser and paste the code back. No device code flow | `codex login --device-auth` (beta, turned on in the ChatGPT security settings first) |
| Sign-in lifetime | Ends on a set date; using Claude Code does not extend it. `claude auth status` shows when | Refreshed on its own. The refresh token changes each time, so one `auth.json` must not be used by two places at once |
| Limits on reading | The usage endpoint behind `/usage` is rate limited itself; Claude Code shows the last value it had when a read fails | Not documented |
| Windows | Five-hour, weekly, and weekly per model, each of which may be missing | Primary and secondary. Some plans have no five-hour window, and locally the secondary was always empty |
| Also seen locally, not documented | `~/.claude.json` keeps `cachedUsageUtilization` (with the same `limits[]`), written by Claude Code itself | Session logs carry `rate_limits` in `token_count` events |

## Requirements

### Decided

| ID | Requirement |
| -- | -- |
| R1 | A `watcher` reads, for each account, the share of each limit window used and when it resets |
| R2 | Each account has its own sign-in, kept apart from every other account and from the machines the account is also used on |
| R3 | A `server` stores the readings and serves a web page with all accounts |
| R4 | Development starts with Docker Compose on one machine. Running it elsewhere comes later |
| R5 | Python 3.14 for both the watcher and the server, in this one repository, one Dockerfile with a server target and a watcher target. The watcher runs the official CLIs (Claude Code, Codex) as they ship; no SDK package |
| R6 | The server keeps each account's latest reading in one JSON file, written to a temporary file and moved over the old one. No database |
| R7 | The page follows the system's light or dark setting, with a round toggle at the bottom right that remembers a choice in the browser. Grayscale but for the graph and the tags, summary tiles and one line per account, small status pills; a window at 90% or more has one beside its name, near limit, limit reached at 100% and over limit past it. One section per service. English by default, with a round language toggle above the light and dark one for Korean. Limit windows are named by their length, as Codex's `/status` does |
| R8 | People sign in to the page with OpenID Connect against one provider (Keycloak at work), handled in the server on the standard library: authorization code with PKCE, the ID token's RS256 signature checked against the provider's keys, access by group. Sessions live in memory for 12 hours. The health check, static files and the watcher's endpoint stay outside the sign-in |
| R9 | People in an admin group add accounts and sign them out on the page. The watcher asks the server for this work (P7), runs the official CLI's own login or logout without a terminal, and passes the link and Codex's one-time code to the page and Claude's pasted code back. A sign-in runs in a directory of its own and becomes the account only once it is done, named after its email |
| R10 | A graph under the tiles shows each account's weekly window over 24 hours, 7, 30 or 90 days, 7 at first, for all accounts, one service or the accounts clicked in the list. The list goes by service and name, or by usage. A name too long for the list is cut in the middle where that keeps what tells it from the names like it of its service (studi…ab02), and shows whole on hover. Claude's lines are dashed and Codex's solid. Each account keeps one of 48 colors, kept in the file of the latest readings: a new account takes the first color no other has, so new and signed-out accounts leave the others' as they are, and past 48 the lines are gray. Accounts from before the colors were kept get them by the time of their first reading, as they were drawn until then. The server makes the colors, each the furthest from those before it, lighter on dark. A button after the times, or the V key, puts the graph alone on the page, as wide as the page and as tall as the window; the button, V or Escape goes back. The choice is in the address, so the minute's reload keeps it, and the reload waits while values are shown under the pointer, until that has been still for 5 minutes. The server keeps every window of every good reading for a year, longer than the graph shows, so that reports can be made from it later, in a second file next to the readings, one JSON line each, only added to and written anew once a day. Signing an account out drops its history, and so does another email under the same name. The server draws the graph as SVG without a library. Under the pointer is every read, up to 1,500 of an account, a month at the default interval. In the values under the pointer, the account whose line passes within 12 pixels of it stands on a band, and so do accounts at the same percent. Above that the lowest and highest of about every 3 hours of 90 days are left |
| R11 | An account can have a tag, a line of up to 40 characters under its name that everyone sees, such as the team that uses it. People in an admin group set it on the page, for several accounts at once if they like. Each tag has a full color that comes from its text, the same on every account, and the colors of two tags differ until there are more than ten. The server keeps it in the file of the latest readings, and it goes with the account at sign-out |
| R12 | Alerts go to a Discord webhook and a Microsoft Teams webhook, each on when its address is set: a window at 90% and at 100%, its reset after that, a sign-in that ends within 3 days or has ended, an account whose reads fail twice in a row, and no readings coming in at all, with a word when the last two are over. Each is told once. The server looks every 5 minutes and sends what is new as one message. What a webhook was told is kept in a third file next to the readings and moves on only when the webhook took the message. News that no longer holds by the time a webhook answers again is not sent. An account signed out and in again within an hour goes on as it was told. Time the server's machine was asleep does not count as time without readings |
| R13 | The foot of the page counts down to the next read. When no account was read or tried for two intervals and 5 minutes, the page says so at the top instead |

### Proposed

| ID | Proposal | Why |
| -- | -- | -- |
| P1 | Read only through the official tools: `/usage` in the Claude Code CLI for Claude and `codex app-server` for Codex. Never take a token out of a tool or call the services' endpoints directly | Keeps to the ways the tools are meant to be used, and to the services' terms on credentials |
| P2 | Read each account every 30 minutes by default, a failed one again in the next round and no sooner, and show the last good reading with its time | Close to a person checking now and then. The Claude usage endpoint is rate limited |
| P3 | Store each reading as a list of windows (service, account, window name or kind, length when known, percent used, reset time, read at), not as fixed five-hour and weekly columns | The windows differ by plan and may be missing |
| P4 | The watcher signs each account in once in its own directory, all in one Docker volume, and never copies login files from another machine | Codex rotates its refresh token, so a shared `auth.json` breaks one side |
| P5 | Warn on the page some days before a Claude sign-in ends, from the `credential_expires_at` that each `/usage` run reports (`claude auth status` shows the same date) | The login does not renew with use |
| P6 | The server on the standard library (`http.server`), no web framework; HTMX when the page needs to update parts of itself | Few pages and few viewers. Nothing to keep up to date |
| P7 | The watcher pushes readings to the server over HTTP with a shared token | The server needs nothing open toward the watcher |
| P8 | The page names each account by its sign-in email up to the @, with the whole email on hover. The account's own name shows only until the account is signed in. Two accounts of one service with the same part before the @ show their whole emails. The watcher takes the email from `account/read` for Codex and `claude auth status` for Claude, and a reading without one keeps the email from the reading before. A failed Codex read still carries the email `account/read` gave; a Claude read during which the sign-in file changed carries none | The account's name is picked before the sign-in, so it cannot say which account was signed in |

### Not doing

| Item | Reason |
| -- | -- |
| Pooling accounts, choosing an account for a task, or switching accounts when one is full | quotalens shows the limits and does nothing with them |
| Sending prompts or using the accounts for anything but reading their limits | Out of scope, and it would spend the limits it watches |
| Sharing an account's sign-in with other people | Against the services' terms |

## Milestones

In the order they were built. A milestone with a "Done when" ended when that held.

### M0. Skeleton

- `src/quotalens/` with `reading.py` (the reading model, P3), `store.py` (the JSON file, R6), `server/` (the page, `/healthz`, `POST /api/readings` with the token) and `watcher/` (settings, the loop and the sending, no readers yet). One Dockerfile with a server target and a watcher target, `deploy/compose/compose.yaml`, `.env.example`.
- GitHub Actions: the unit tests and both image builds on every push. Images go to GHCR on tags only.

Done when: CI passes on `dev` and `docker compose up` starts both with an empty page.

### M1. Codex reading

- The watcher starts `codex app-server` with the account's `CODEX_HOME`, reads the limits and prints them. Sign-in by device code into the account's volume.

Done when: the windows printed match `/status` in Codex for the same account.

### M2. Claude reading

- The watcher sends `/usage` to the Claude Code CLI (print mode, stream-json both ways, no session file, no settings or MCP servers) with the account's `CLAUDE_CONFIG_DIR`, and reads `usage_report`. Sign-in by `claude auth login` into the account's volume.

Done when: the windows printed match the usage panel in Claude Code for the same account, and asking `/usage` is shown not to use the account's limits (open question 1).

### M3. Server and page

- Readings go to the server and the page shows every account with its windows, reset times, last reading and sign-in warnings.

### M4. Release candidate

- Release candidates in use with several accounts of each service, then a tagged release. The week planned for this was cut short: 0.1.0 follows nine candidates, the last of which ran overnight without a restart (2026-12-08).

## Open questions

| # | Question | Notes |
| -- | -- | -- |
| 1 | Does asking `/usage` count against the limits | Answered in M2 (2026-12-01): no. The run's result had no turns, no tokens, no cost and no API time. The watcher checks this on every read and stops reading an account whose read spent anything |
| 2 | What the watcher image needs for Claude | Answered in M2: the Claude Code CLI alone, its native Linux build checked against the release manifest. About 400 MB, like the Codex CLI |
| 3 | Fall back to `cachedUsageUtilization` in `~/.claude.json` | No extra reads, but the format is not documented and has internal field names |
| 4 | One watcher for all accounts or one per account | Decided: one for all, with a directory per account. One per account would keep the sign-ins further apart; one for all is simpler to run |
| 5 | How long readings are kept, and whether the page shows history | Decided: R10 |
| 6 | Notifications (a window nearly full, a reset, a sign-in about to end) | Decided: R12 |
| 7 | How a person signs in to the page | Decided: R8 |
| 8 | "Done when" for M3 and M4 | Never written. M3 ended with the page in use, M4 with 0.1.0 |
| 9 | How often the official clients read the limits on their own | The default interval (P2) should not be shorter. The cache in `~/.claude.json` did not change for 20 minutes while the usage panel was open, so the panel may read only when opened |
| 10 | Reset passes and usage credits | Codex's `account/rateLimits/read` has `rateLimitResetCredits`, so M1 can show them. Claude's reset passes are not in `usage_report`; its `extra_usage` (usage credits) is, and on the account read in M2 it was off. quotalens shows them and never uses them. The reading carries `reset_passes` and when the first runs out; M1 fills them from `rateLimitResetCredits` |
