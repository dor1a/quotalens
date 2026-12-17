<div align="center">

<img src="docs/logo.svg" alt="" width="128">

# quotalens

**Shows how much of each Claude and Codex subscription's usage limits is left, and when each limit resets, for several accounts on one page**

[![build](https://github.com/dor1a/quotalens/actions/workflows/build.yml/badge.svg)](https://github.com/dor1a/quotalens/actions/workflows/build.yml)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)](Dockerfile)
[![image](https://img.shields.io/badge/image-ghcr.io%2Fdor1a%2Fquotalens-2496ED?logo=docker&logoColor=white)](https://github.com/dor1a/quotalens/pkgs/container/quotalens)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

</div>

> [!NOTE]
> The current release is 0.1.4. [The plan](docs/PLAN.md) has the requirements, the design decisions behind them and the questions still open.

## What it does

- Reads the usage limits of each signed-in account: the share of each window used (five-hour, weekly, per model) and when it resets.
- Keeps every account apart: one Claude Code configuration directory and one Codex home per account, each with its own sign-in.
- Shows all accounts on one web page, each named by the email it is signed in with, with the last time each was read and a warning before a sign-in expires. A window at 90% or more is marked near limit, at 100% limit reached, and past that over limit.
- Draws each account's weekly use over the last 24 hours, 7, 30 or 90 days, for all accounts, one service or the accounts you click in the list, which goes by name or by usage. Claude lines are dashed and Codex lines solid, and each account keeps its color when others are added or signed out. Pointing at the graph lists every account's use at that time, with the account whose line is under the pointer on a band. The button on the graph, or the V key, shows the graph alone across the page. The history starts with the first reading and is kept for a year.
- Shows how many limit reset passes an account has left, when the service reports them.
- Sends [alerts](#alerts) to Discord and Microsoft Teams when a window is nearly full, full or reset, a sign-in is about to end or an account cannot be read.
- Adds accounts, tags them and signs them out from the page, for people in an admin group.
- Runs as a `watcher` that reads the accounts and a `server` that stores the readings and serves the page, each in its own container.

## Run

```sh
git clone https://github.com/dor1a/quotalens.git
cd quotalens/deploy/compose
cp .env.example .env
```

In `.env`, set `QUOTALENS_TAG` to `0.1.4` and `QUOTALENS_TOKEN` to a long random string, such as the output of `openssl rand -hex 32`. The watcher sends its readings with that token and does not start without it. Then:

```sh
docker compose pull
docker compose up -d
```

The page is on `http://127.0.0.1:9990`, for this machine only, and stays empty until an account is [signed in](#signing-accounts-in). Set up [sign-in to the page](#signing-in-to-the-page) before opening it to others. To build the images from the checkout instead, leave `QUOTALENS_TAG` at `dev` and run `docker compose up -d --build`.

## How it reads the limits

quotalens asks the official tools the same question a person asks them, and reads the answer:

| | Asks | Through |
| -- | -- | -- |
| Claude | `/usage`, the same report the usage panel in Claude Code shows | The Claude Code CLI in print mode, signed in with the account's own login. `/usage` is a local command: it makes no model request, and the watcher checks that on every read |
| Codex | `account/rateLimits/read` | `codex app-server`, signed in with the account's own login |

It never copies a token out of a tool or calls the services' endpoints on its own, and it reads no more often than the plan's interval (30 minutes by default).

## Signing accounts in

Sign each account in once. The watcher keeps every account's sign-in in its own directory under `/accounts` (the `accounts` volume) and never copies one from another machine. With `QUOTALENS_ACCOUNTS` empty, it reads every account signed in there and looks again on each round, so a new sign-in shows on the next read. To read only some of them, list those instead (`claude:work,codex:home`).

### From the page

People in a group of `QUOTALENS_OIDC_ADMIN_GROUPS` see **Add account** at the top of the page, and **Add tag** and **Sign out account** on each line. This needs sign-in to the page. Adding and signing out also need an empty `QUOTALENS_ACCOUNTS`.

| | What happens |
| -- | -- |
| Add a Codex account | The window shows a link and a one-time code. Open the link, sign in to the account to watch and enter the code. Device code sign-in has to be turned on first in the ChatGPT security settings |
| Add a Claude account | The window shows a link. Open it, sign in to the account to watch, and paste the code the browser shows back into the window |
| Tag accounts | A few words in a color of their own under the name, such as the team that uses the account, for everyone who sees the page. The window lists all accounts, so one tag can go to several at once. Click a tag to change it, and save it empty to take it off |
| Sign an account out | The watcher runs the tool's own logout and deletes the account's directory, and the line, its tag and its history leave the page |

The account is named after its email up to the @ (`my_work@…` is `my-work`), and signing the same email in again replaces its earlier sign-in. The watcher runs the official CLI for all of this and asks the server for work every 2 seconds, so the server never connects to the watcher. The server keeps a pasted Claude code in memory until the watcher has it, 30 seconds at most, and does not log it.

### From a terminal

```sh
docker compose -f deploy/compose/compose.yaml run --rm watcher login codex home
docker compose -f deploy/compose/compose.yaml run --rm watcher login claude work
```

Codex prints a link and a one-time code. Open the link on any device, sign in to the account to watch and enter the code; the command finishes on its own. For Codex, device code sign-in has to be turned on first in the ChatGPT security settings.

Claude prints a link. Open it on any device and sign in to the account to watch; the browser then shows a code, which you paste back at the `Paste code here if prompted` prompt. A Claude sign-in ends on a set date and using it does not extend it; the page warns a few days before. An account listed in `QUOTALENS_ACCOUNTS` but not signed in yet shows on the page with the command to run.

## Signing in to the page

The page is open until `QUOTALENS_OIDC_ISSUER` is set. With it, the server signs people in with OpenID Connect (authorization code with PKCE) and checks the ID token's RS256 signature itself. That check does not make plain HTTP safe, since the server reads the provider's keys and trades the code and the client secret over the same connections. Reach the provider over HTTPS, or over plain HTTP only on a network you trust, as the sign-in test below does on its compose network. `/healthz`, `/static/` and the watcher's `POST /api/readings` and `POST /api/jobs` stay outside the sign-in.

| Variable | |
| -- | -- |
| `QUOTALENS_OIDC_ISSUER` | The issuer the tokens name, such as `https://keycloak.example/realms/main` |
| `QUOTALENS_OIDC_DISCOVERY_URL` | Where the server reads the provider's configuration, when it reaches the provider at another address. Defaults to the issuer's `/.well-known/openid-configuration` |
| `QUOTALENS_OIDC_CLIENT_ID`, `QUOTALENS_OIDC_CLIENT_SECRET` | The client. Leave the secret empty for a public client |
| `QUOTALENS_OIDC_GROUPS` | Comma-separated groups from the token's `groups` claim; a person in any one gets in. Empty lets in anyone the provider signs in |
| `QUOTALENS_OIDC_ADMIN_GROUPS` | Groups whose people can also add accounts and sign them out; they see the page too. Empty lets nobody |
| `QUOTALENS_PUBLIC_URL` | The page's address as browsers see it. The callback is `/oidc/callback` under it. Signing out goes back to `/` under it, so the client has to allow that address after logout too (Keycloak: Valid post logout redirect URIs) |
| `QUOTALENS_SESSION_HOURS` | How long a sign-in lasts, 12 by default. Sessions are kept in memory, so a restart signs everyone out |

`deploy/compose/compose.sso.yaml` runs the page against a local Keycloak with test users for trying this out: `alice` is an admin, `carol` can only look and `bob` is refused. Each one's password is the name.

## Alerts

Off until a webhook is set. The server looks every 5 minutes, puts all that is new in one message and sends it to each webhook. In a message each account gets its name with the service and tag on one line, then a line for each part of what happened, such as `Weekly 100% used` and `Dec 09 00:00 (resets in 7h 51m)`; an account with two windows in the same alert is named once.

| Variable | |
| -- | -- |
| `QUOTALENS_DISCORD_WEBHOOK_URL` | A Discord webhook, from the channel's settings under Integrations |
| `QUOTALENS_TEAMS_WEBHOOK_URL` | A Microsoft Teams webhook, from a flow in the Workflows app that posts to a channel when a webhook request comes in |
| `QUOTALENS_ALERT_LANG` | `en` (default) or `ko` |
| `QUOTALENS_PUBLIC_URL` | The page's address. Messages link to it when it is set |

| Alert | When |
| -- | -- |
| Near a limit, Limit reached | A window gets to 90%, and to 100%. Once each until it resets, and only the second when it goes straight there |
| Limit reset | A window that was told about has room again |
| Sign-in ending, Sign-in ended | 3 days before a Claude sign-in ends, and when it has |
| Cannot be read, Read again | The second try in a row has failed, and the first that works after that |
| No readings coming in, Readings coming in again | No account was read or tried for two intervals and 5 minutes. The page says so too |

The first message also has what was already so when the webhook was set. What each webhook was told is kept next to the readings, so a restart repeats nothing, and neither does an account that is signed out and in again within an hour. When a message does not go through, the next one has whatever of it still holds. A message that gets too long lists as many accounts as fit and says how many more there are. A webhook's address is enough to post to it, so treat it like a password; the server does not log it.

To send a test message, in `deploy/compose`:

```sh
docker compose run --rm server test-alerts
```

## The foot of the page

`QUOTALENS_POWERED_BY=false` hides the name, the version and the source link there. The time zone stays. On by default.

## Use it with your own accounts

quotalens is for watching the limits of accounts you own and already use. It is not for pooling accounts, sharing sign-ins with other people, or moving work between accounts to get around a limit. Each service's terms apply as they are: [Anthropic](https://www.anthropic.com/legal/consumer-terms), [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance), [OpenAI](https://openai.com/policies/row-terms-of-use/).

## License

[MIT](LICENSE)
