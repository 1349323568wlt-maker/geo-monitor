# Metrics (as designed)

These definitions come from the project architecture. The code records raw answers and flags, then the daily and weekly reports aggregate them. This file does not present measured results for any live business.

## What is counted

Each stored answer has a status. Only **成功** (success) records enter the denominators for mention, citation, and error rates. Failures, incomplete records, parse failures, and items still awaiting human review are excluded from N. Failures are still counted and shown separately; they are never silently dropped, and a failed call is never written as “mentioned = 0”.

When an automatic check does not find an error, the error flag is stored as NULL, not as 0 (not finding an error is not the same as confirming the answer is fully correct). A human reviewer may later set the flag to 1 (yes) or 0 (no).

N is the number of successful records for a given platform × question (or question class) × source path (`api` / `web` / `app`) × the same condition fields, inside a reporting window. The default window is one calendar week, Monday 00:00 to Sunday 24:00, Asia/Shanghai. One “round” is one such week. When questions are rolled up by class, N is the sum of successful calls, not the number of questions.

Reports show “successes n / planned N” on the same row, so unsuccessful calls stay visible.

## Mention, citation, and error rates

Rates are reported as “k out of N successful repeats”, together with N and a Wilson 95% interval. They are not reported as a one-off rank.

- **Mention rate** = times the client was mentioned ÷ N (N = successful calls).
- **Citation is split into two rates, never merged into one “citation rate”:**
  - **Annotation citation rate**: successful calls that contain an `annotation` citation hitting the client (an owned domain, or a post listed in the client config).
  - **Search-source citation rate**: the same rule, but only for `search_source` citations.
- **Error (说错) rate** is reported as “how many times out of N”, after the rules above for NULL vs 0.

Citations are classified at the **registrable domain** (one level), not at the full URL. The full URL is kept in evidence; totals and source classes use the domain only.

## Wilson interval

With z = 1.96, p̂ = k/N:

- center c = (p̂ + z²/(2N)) / (1 + z²/N)
- half-width h = z · √( p̂(1−p̂)/N + z²/(4N²) ) / (1 + z²/N)
- interval [c−h, c+h], clipped to [0, 1]
- N = 0 is not scored

Internal values keep four decimal places; dashboards may show one decimal place as a percentage.

Worked examples (formula check only, not live results):

- N = 21: k = 0 → 0.0% [0.0%, 15.5%]; k = 7 → 33.3% [17.2%, 54.6%]; k = 21 → 100.0% [84.5%, 100.0%]
- N = 6: k = 1 → 16.7% [3.0%, 56.4%]; k = 3 → 50.0% [18.8%, 81.2%]; k = 6 → 100.0% [61.0%, 100.0%]

Cells with **N < 7** are marked “insufficient sample” and do not take part in a “changed” call. A change is defined only when the Wilson intervals of two adjacent weeks do not overlap; overlapping intervals mean no conclusion. Single-call ranks are never used as a conclusion; when ranks are shown, they are a distribution (median, best, worst, N) after first-occurrence domain deduplication.

## Consistency (weekly)

For platforms sampled more than once per question per day, question-day consistency is the share of the modal mention flag among successful mentions that day. A platform’s weekly consistency is the mean of its valid question-day rates (a cell needs at least two successful mentions). Overall weekly consistency is the mean of all participating platform × question × day cells. Volatility is 1 − consistency. A platform configured for a single daily sample (in the current plan, Kimi) is excluded from volatility and is not reported as 0.

## Cost cap (not a quality metric)

Each platform has a daily spend cap in `config/daily-plan.json`. Before every call, if “spend so far today + the next-call estimate” would exceed that cap, remaining tasks for that platform are not sent. They are recorded as failed with reason `daily_cap`, not as mention = 0. Other platforms continue.
