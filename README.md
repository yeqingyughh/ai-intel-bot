# AI Intel Bot

A zero-dependency Python bot that collects **AI news, trending GitHub
projects, and free-tier / free-credit offers** once a day, deduplicates them
with SQLite, and pushes a digest to Telegram.

每天定时收集 **AI 新闻 / GitHub 热门项目 / 限免与免费 API 福利**，SQLite 去重后
通过 Telegram 推送。仅用 Python 3.11+ 标准库，**无 pip 依赖、数据源全部免费免 key**。

It has been running in production on a free-tier cloud host since
December 2026, sending a daily 09:00 (Asia/Shanghai) digest.

## Features

- **Three categories**: AI news (RSS), trending GitHub AI projects
  (unauthenticated GitHub Search API), and free-credit / free-tier offers
  (Hacker News Algolia search, RSS keyword matches, and commit monitoring of
  community-maintained free-quota lists).
- **Deduplication**: normalized URL + title hashes in `data/intel.db`, so the
  same item is never pushed twice.
- **Built-in scheduler**: daily run at a configurable time/timezone, no
  external cron needed.
- **Health endpoint**: `GET /health` returns JSON status (last run, next run,
  per-source stats); `GET /` serves a small status page. Handy for free-tier
  hosts that probe a port.
- **Resilient**: per-source timeouts and retry backoff; one failing source is
  logged and skipped. A `run.sh` watchdog restarts the process with
  exponential backoff. If Telegram is not configured, digests are written to
  `data/outbox_*.txt` instead of crashing.
- **Zero dependencies**: Python 3.11+ standard library only.

## Quick start

```bash
git clone https://github.com/yeqingyughh/ai-intel-bot.git
cd ai-intel-bot

python3 main.py --once --dry-run   # collect once, print + save to data/outbox_*.txt
python3 main.py --once             # collect once and push to Telegram
python3 main.py --test-telegram    # send a Telegram test message
python3 main.py                    # long-running: scheduler + HTTP server
bash run.sh                        # long-running with watchdog restart
curl http://127.0.0.1:8080/health  # health check
```

Note: `--dry-run` also records items in the dedupe database; delete
`data/intel.db` to preview the same batch again.

## Configuration

All configuration is via environment variables (see `.env.example`):

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | (empty) | Bot token from @BotFather; set it only in your host's env settings |
| `TELEGRAM_CHAT_ID` | (empty) | Chat that receives the digest |
| `PORT` | `8080` | HTTP listen port |
| `DAILY_TIME` | `09:00` | Daily collection time, `HH:MM` |
| `TZ_NAME` | `Asia/Shanghai` | Scheduler timezone (zoneinfo name) |
| `NEWS_LIMIT` | `8` | Max news items per day |
| `GITHUB_LIMIT` | `8` | Max GitHub items per day |
| `WELFARE_LIMIT` | `8` | Max free-offer items per day |
| `WELFARE_DAYS` | `30` | Look-back window for offer search |
| `HTTP_TIMEOUT` | `15` | Per-request timeout, seconds |

### Telegram setup

1. Message **@BotFather** on Telegram, send `/newbot`, and copy the bot token.
2. Send your new bot any message (e.g. `/start`) so it can message you back.
3. Open `https://api.telegram.org/bot<your-token>/getUpdates` and find
   `"chat":{"id": ...}` — that number is your `TELEGRAM_CHAT_ID`.
4. Put both values **only** in your host's environment-variable settings.
   Never commit the token to git or paste it into chats; if it leaks, rotate
   it with `/revoke` in BotFather.

## Deploying

Any host that can run a long-lived Python process works (a small VPS, a
free-tier container platform, a home server). Upload the files, set the
environment variables above, expose `$PORT`, and start with `bash run.sh`
(or `python3 main.py` if the platform only takes a start file).

## Data sources (all free, no API key)

- **AI news RSS**: OpenAI, Google AI, Hugging Face, TechCrunch AI,
  MIT Technology Review AI, The Verge AI, Ars Technica AI.
- **GitHub trending**: unauthenticated Search API for
  `topic:llm / ai-agent / artificial-intelligence`, pushed in the last
  7 days, `stars:>50`, merged and deduplicated.
- **Free offers**: Hacker News Algolia keyword search (free credits, free
  tier, no credit card, …), RSS items matching offer keywords, and new
  commits in community free-quota lists
  (`awesome-free-ai`, `awesome-free-llm-apis`, `awesome-free-ai-tokens`),
  with chore/CI/sponsor noise filtered out.

## Limitations

- Free endpoints are rate-limited (unauthenticated GitHub Search is about
  10 requests/minute; this bot makes 3 search calls a day). A source that
  returns 429 is skipped for that day.
- Offer items are aggregated from public search: **always verify amounts,
  deadlines, and card requirements on the official page** before claiming.
- GitHub trending is sorted by total stars, so head projects are pushed
  first and later tiers follow as dedupe advances. Switch the query in
  `main.py` to `created:>` if you prefer brand-new projects.
- The dedupe database lives on the app filesystem; if the host wipes it,
  recent items may be pushed once more.
- Scheduling relies on the process staying up; if the host sleeps through
  the daily time, that day is skipped (check `next_run` on `/health`).

## License

MIT — see [LICENSE](LICENSE).
