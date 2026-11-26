<div align="center">

# quotalens

**Shows how much of each Claude and Codex subscription's usage limits is left, and when each limit resets, for several accounts on one page**

</div>

> [!NOTE]
> This is a draft. Nothing is built yet. [The plan](docs/PLAN.md) has the design decisions so far and the open questions.

## What it will do

- Reads the usage limits of each signed-in account: the share of each window used (five-hour, weekly, per model) and when it resets.
- Keeps every account apart: one Claude Code configuration directory and one Codex home per account, each with its own sign-in.
- Shows all accounts on one web page, with the last time each was read and a warning before a sign-in expires.
- Runs as a `watcher` that reads the accounts and a `server` that stores the readings and serves the page. Both start with Docker Compose on one machine first.

## How it reads the limits

quotalens asks the official tools the same question a person asks them, and reads the answer:

| | Asks | Through |
| -- | -- | -- |
| Claude | `/usage`, the same report the usage panel in Claude Code shows | The Claude Agent SDK, signed in with the account's own login |
| Codex | `account/rateLimits/read` | `codex app-server`, signed in with the account's own login |

It never copies a token out of a tool or calls the services' endpoints on its own, and it reads no more often than the plan's interval (30 minutes by default).

## Use it with your own accounts

quotalens is for watching the limits of accounts you own and already use. It is not for pooling accounts, sharing sign-ins with other people, or moving work between accounts to get around a limit. Each service's terms apply as they are: [Anthropic](https://www.anthropic.com/legal/consumer-terms), [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance), [OpenAI](https://openai.com/policies/row-terms-of-use/).

## License

[MIT](LICENSE)
