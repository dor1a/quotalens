<div align="center">

# quotalens

**Shows how much of each Claude and Codex subscription's usage limits is left, and when each limit resets, for several accounts on one page**

</div>

> [!NOTE]
> Work in progress. The server, the page, its sign-in and the Codex reader are built; the Claude reader comes next. [The plan](docs/PLAN.md) has the design decisions so far and the open questions.

## What it will do

- Reads the usage limits of each signed-in account: the share of each window used (five-hour, weekly, per model) and when it resets.
- Keeps every account apart: one Claude Code configuration directory and one Codex home per account, each with its own sign-in.
- Shows all accounts on one web page, with the last time each was read and a warning before a sign-in expires.
- Shows how many limit reset passes an account has left, when the service reports them.
- Runs as a `watcher` that reads the accounts and a `server` that stores the readings and serves the page. Both start with Docker Compose on one machine first.

## How it reads the limits

quotalens asks the official tools the same question a person asks them, and reads the answer:

| | Asks | Through |
| -- | -- | -- |
| Claude | `/usage`, the same report the usage panel in Claude Code shows | The Claude Agent SDK, signed in with the account's own login |
| Codex | `account/rateLimits/read` | `codex app-server`, signed in with the account's own login |

It never copies a token out of a tool or calls the services' endpoints on its own, and it reads no more often than the plan's interval (30 minutes by default).

## Signing accounts in

List the accounts in `QUOTALENS_ACCOUNTS` (`codex:work,codex:home`), then sign each one in once. The watcher keeps every account's sign-in in its own directory under `/accounts` (the `accounts` volume) and never copies one from another machine.

```sh
docker compose -f deploy/compose/compose.yaml run --rm watcher login codex work
```

Codex prints a link and a one-time code. Open the link on any device, sign in to the account to watch and enter the code; the command finishes on its own. Until an account is signed in, the page shows it with the command to run. Claude accounts follow with the Claude reader.

## Signing in to the page

The page is open until `QUOTALENS_OIDC_ISSUER` is set. With it, the server signs people in with OpenID Connect (authorization code with PKCE) and checks the ID token's RS256 signature itself, so the provider can sit behind plain HTTP. `/healthz`, `/static/` and the watcher's `POST /api/readings` stay outside the sign-in.

| Variable | |
| -- | -- |
| `QUOTALENS_OIDC_ISSUER` | The issuer the tokens name, such as `https://keycloak.example/realms/main` |
| `QUOTALENS_OIDC_DISCOVERY_URL` | Where the server reads the provider's configuration, when it reaches the provider at another address. Defaults to the issuer's `/.well-known/openid-configuration` |
| `QUOTALENS_OIDC_CLIENT_ID`, `QUOTALENS_OIDC_CLIENT_SECRET` | The client. Leave the secret empty for a public client |
| `QUOTALENS_OIDC_GROUPS` | Comma-separated groups from the token's `groups` claim; a person in any one gets in. Empty lets in anyone the provider signs in |
| `QUOTALENS_PUBLIC_URL` | The page's address as browsers see it. The callback is `/oidc/callback` under it |
| `QUOTALENS_SESSION_HOURS` | How long a sign-in lasts, 12 by default. Sessions are kept in memory, so a restart signs everyone out |

`deploy/compose/compose.sso.yaml` runs the page against a local Keycloak with test users for trying this out.

## Use it with your own accounts

quotalens is for watching the limits of accounts you own and already use. It is not for pooling accounts, sharing sign-ins with other people, or moving work between accounts to get around a limit. Each service's terms apply as they are: [Anthropic](https://www.anthropic.com/legal/consumer-terms), [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance), [OpenAI](https://openai.com/policies/row-terms-of-use/).

## License

[MIT](LICENSE)
