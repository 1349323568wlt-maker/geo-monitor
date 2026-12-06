# GM-001 GEO Monitor

A **pilot** Generative Engine Optimization (GEO) monitor: it asks a **frozen** bank of local-business questions to several official Chinese AI APIs, stores each answer in a reproducible way, and reports mention, citation, and error rates under a daily spend cap.

This repository is a sanitized source snapshot of the core collectors, metric aggregation, and scheduler. It is **not** a public SaaS, has **no** hosted dashboard, and publishes **no** live client data or measured results.

## What it does

1. Imports a versioned question bank and refuses a silent edit (SHA-256 must match the frozen file).
2. Expands a daily plan into tasks: question × repeat × platform, in the Asia/Shanghai calendar day.
3. Calls the official APIs that are actually integrated in the current plan (see below), with keys read only from the environment.
4. Writes the raw JSON response as append-only evidence, then judges mentions, citations, and factual errors from a client fact file.
5. Rolls up daily and weekly reports: rates are “k out of N successful repeats”, with N and a Wilson 95% interval — never a one-off rank.

Design details are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/METRICS.md](docs/METRICS.md).

## Platforms in the current daily plan

Only the platforms that are wired into the daily plan and collectors are listed here.

| Platform | API | Collection notes |
|---|---|---|
| [DeepSeek](https://api-docs.deepseek.com/) | Chat Completions | Web search on. Citations taken from message annotations. |
| [Kimi](https://platform.kimi.com/) (Moonshot) | Responses API | Web search on. Citations taken from web-search sources. |
| [Qwen](https://help.aliyun.com/zh/model-studio/) (DashScope) | Responses API, `qwen-plus` | Web search on. Citations taken from web-search sources. |
| [Tencent Hunyuan](https://cloud.tencent.com/document/product/1823/130055) | TokenHub Chat Completions, `hy4-flash` | API integrated. **Web search is off** for this model in the current config (it is not in the vendor’s web-search support matrix). Records are stored with `web_on=off`. |

A later weekly manual pass in the consumer apps is part of the design, so API totals can be calibrated against the app. Automating those apps with a browser is out of scope for this pilot.

## Architecture in brief

The runtime is **Python 3 and SQLite only** — no third-party packages. A scheduler (`python3 -m gm001 daily`) is meant to be triggered at **18:30 Asia/Shanghai**, run to completion, and exit. There is no always-on web service in this snapshot.

```
frozen question bank + client fact file + daily-plan.json
        │
        ▼
   expand tasks  ──►  collectors (one official API each)
        │                    │
        │                    ▼
        │            evidence JSON (append-only)
        │                    │
        ▼                    ▼
   daily spend cap      judge mentions / citations / errors
        │
        ▼
   daily report and weekly roll-up (Wilson intervals)
```

Retries are capped (two retries, 30s then 120s, honouring `Retry-After`). HTTP 400 / 401 / 402 are not retried. Request headers never go to disk or to logs. If the next call would exceed a platform’s daily cap, remaining tasks for that platform are marked failed with reason `daily_cap` — they are not hidden, and they are not written as “mention = 0”.

## How rates are defined (sample)

From the architecture (full rules: [docs/METRICS.md](docs/METRICS.md)):

- **N** is the number of *successful* records in the cell (platform × question or class × source path × week). Failures and items awaiting review do not enter N.
- **Mention rate** = successful answers that mention the client ÷ N.
- **Citation rates are two columns**, never merged: annotation citations vs search-source citations, each hitting the client’s owned domain or a listed post.
- **Error rate** (“说错”) is “how many times out of N”. An automatic check that finds nothing stores NULL, not 0.
- Intervals are Wilson 95% (z = 1.96). Example for N = 21: k = 7 → 33.3% [17.2%, 54.6%]. Cells with N < 7 are marked insufficient sample.
- Citations are counted at the registrable domain, not the raw URL.

These figures are a formula check, not results from a production run.

## Status

This is a **private pilot** under active independent review. It is not offered as a public product, and this repo does not include a public URL, a real client’s fact file, or a real question bank. The `examples/` files are fictional format samples only.

The system is designed, implemented, and reviewed by a **multi-bot team of Grok Bot agents** in three roles — architect, engineer, and tester — with the tester’s review kept independent of the engineer’s commit.

## Running a local copy

```bash
# 1. Create a mode-0600 env file that contains only the variable names you need
#    (see .env.example). Point GM001_ENV_FILE at it.
chmod 600 /path/to/your.env
export GM001_ENV_FILE=/path/to/your.env

# 2. Create the SQLite schema
scripts/gm001.sh migrate

# 3. Import the fictional demo bank and client (or your own frozen files)
scripts/gm001.sh import-geo-prompts \
  --path examples/prompts-demo.md \
  --version demo-v1 \
  --expect-sha256 b53490b83f1071b58192efcae6748c0b02ab736901a109fb0c7b5bb3095ad067
scripts/gm001.sh import-geo-client --path examples/geo-client.example.json

# 4. Inspect the plan without calling any API
scripts/gm001.sh daily --dry-run

# 5. When keys are set, a real run is:
# scripts/gm001.sh daily
```

`scripts/gm001.sh check-env` prints each key *name* and whether it is set; it never prints values.

## Repository layout

| Path | Role |
|---|---|
| `gm001/` | Core package: config, SQLite schema, collectors, judging, daily/weekly scheduler |
| `gm001/collectors/` | DeepSeek, Hunyuan (Chat Completions), Kimi and Qwen (Responses API) |
| `config/daily-plan.json` | Enabled platforms, repeats, list prices, daily caps |
| `config/platform-params.json` | Model and request parameters |
| `config/clients.example.json` | Fictional client for the simple importer |
| `examples/` | Fictional question bank and geo-client fact file |
| `scripts/gm001.sh` | Env loader (whitelist, mode 0600) + CLI wrapper |
| `docs/` | Architecture and metric definitions |

## Safety

- Do not commit `.env`, real keys, real client files, or `var/`.
- The public snapshot has no API keys, no tokens, no server addresses, and no production client identifiers.
- `scan-secrets` can be used locally against a directory after keys are loaded; it reports file names only.

## License

MIT © 2026 tang wanlin. See [LICENSE](LICENSE).

---

## 中文摘要

GM-001 是一套试点中的 GEO（生成式引擎优化）监测程序，不是面向公众的 SaaS，也没有公开访问地址。它用已冻结的本地生活类题库，按日计划向当前已接入的官方 API 提问：DeepSeek、Kimi、千问（阿里云百炼 DashScope，qwen-plus），以及腾讯混元（hy4-flash；按厂商联网支持矩阵，这一模型在当前配置里关闭联网搜索，记录为未联网）。每次回答连同原始 JSON 一并落盘，再按客户事实文件判定是否提到、是否引用、是否说错，并在每日花费上限内出日报和周报。指标只报「成功重复 N 次里出现的比例」，带 N 和 Wilson 95% 区间，引用按域名一级统计，角标引用和搜索来源分列，不合成一个引用率；失败不记成「未提到」。设计、实现和独立复核由 Grok Bot 多智能体团队完成（架构、工程、测试三个角色，测试复核独立于提交）。本仓库只放去标识后的核心代码与虚构样例，不含密钥、真实客户资料或实测结果。
