# Architecture (brief)

GM-001 is a server-side monitor. Operators do not install a client or a browser plugin. The runtime is Python 3 and SQLite only; there are no third-party package dependencies.

## Pipeline

1. **Frozen question bank.** A versioned set of local-business questions is imported with a SHA-256 check. A changed file under the same version name is rejected. New wording goes in a new version; versions are never mixed in one total.
2. **Daily plan.** `config/daily-plan.json` lists enabled platforms, models, repeat counts, official list prices, and a per-platform daily spend cap. The scheduler expands “question × repeat × platform” into a task list for the calendar day (Asia/Shanghai).
3. **Collectors.** Each enabled official API is called with one key, read from the environment (never from the database or from logs). Request headers stay in memory and are not written to disk. Retry policy: at most two retries, after 30s and 120s, honouring `Retry-After` (capped at 300s). HTTP 400, 401, and 402 are not retried. Only the final record of a task is stored.
4. **Evidence.** The raw JSON response is written under `var/evidence/` (or `$GM001_HOME/evidence/`) as append-only, content-addressed files. A write is refused if the body contains a live secret value.
5. **Judging.** Mentions, citations, operator-name errors, and phone-number errors are decided from the client fact file and the stored response. Citation URLs are reduced to a registrable domain for statistics.
6. **Reports.** `daily` writes a same-day text report; `weekly` rolls up a calendar week. Rates follow `docs/METRICS.md`.

A later weekly manual App pass (a person asks the same questions in the consumer app, and the tool only records the result) is part of the design, for calibrating API results against the app. Browser automation of consumer apps is intentionally out of scope in this pilot.

## Platforms in the current daily plan

| Code in the plan | Product | Official API | Notes |
|---|---|---|---|
| `deepseek` | DeepSeek | `https://api.deepseek.com/chat/completions` | Web search on (`tools: deepseek_web_search`). Citations from `message.annotations`. |
| `kimi` | Kimi (Moonshot) | `https://api.moonshot.cn/v1/responses` | Web search on. Citations from `web_search_call.action.sources`. |
| `dashscope` | Qwen (Alibaba Model Studio) | `https://dashscope.aliyuncs.com/compatible-mode/v1/responses` | Model `qwen-plus`. Web search on. Citations from `web_search_call.action.sources`. |
| `hunyuan` | Tencent Hunyuan | `https://tokenhub.tencentmaas.com/v1/chat/completions` | Model `hy4-flash`. Web search is **off** in the current config, because that model is not listed in the vendor’s web-search support matrix. Records are stored with `web_on=off`. |

The codebase has platform codes and key names for other official APIs (for later use). They are not enabled in the daily plan published here, and this README does not treat them as integrated.

## Schedule and safety

The designed daily trigger is **18:30 Asia/Shanghai** (cron, not a long-running service). The process starts, runs the pending tasks that fit the cost cap, writes the report, and exits.

Keys are loaded only from environment variables (optionally via `scripts/gm001.sh` and `GM001_ENV_FILE`, which must be mode 0600). The loader does not `source` the file, does not print values, and ignores names outside a whitelist. Application logs run through a redacting filter.

This repository is a sanitized source snapshot for review. It is not a hosted product and does not expose a public dashboard.
