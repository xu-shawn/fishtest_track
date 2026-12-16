# How the status report is built

[`deploy/update.sh`](../deploy/update.sh) runs on a small VPS every 30 minutes, at :15 and :45 UTC (see [The VPS](#the-vps)):

1. `python -m monitor collect` reads fishtest's JSON API: `/api/active_runs` for the running tests, and `/api/finished_runs` for tests finished since the last run. On the first run it backfills 35 days of finished tests. It also lists every worker with the user who runs it, which the API does not say. With a fishtest API token in `FISHTEST_API_TOKEN` (a read token from fishtest's `/user` page is enough), it gets them from fishtest's MCP endpoint (the `list_active_workers` tool), and every API request carries the token, which lets `/api/finished_runs` go past its first page. Without a token, or when the endpoint fails, it reads `/tests/machines` instead. That page sits behind fishtest's proof-of-work check, which [`machines.py`](machines.py) solves the way a browser would: it finds a nonce whose SHA-256 has the requested number of leading zero bits (22 at present, about 4 million hashes on average). [`pow.c`](pow.c) does the hashing, built with the system C compiler the first time it is needed: about 35 million hashes a second on one core with the SHA extensions, against 1 million for hashlib, which takes over when there is no compiler. If the workers cannot be read, the rest of the snapshot is still saved. All requests are gzip-compressed and identify themselves with a user agent that links to this repository.
2. `python -m monitor charts` draws the SVG charts, in light and dark versions, using only the Python standard library.
3. The charts are pushed to the `charts` branch as a single commit that replaces the previous one, so images never pile up in the history.
4. `python -m monitor readme` rewrites the top-level README, linking to the charts at that exact commit so GitHub's image cache never shows stale charts.
5. `data/` and `README.md` are committed to `main` as `fishtest_track bot`, whose address (`@fishtest-track.invalid`) no GitHub account can claim, so the commits stay out of anyone's contribution graph.

The GitHub Actions workflows in [`.github/workflows`](../.github/workflows) (the old hourly report and the tests) are disabled.

## Data

| File | Contents |
|:--|:--|
| [`data/checks.csv`](../data/checks.csv) | One row per run: tests running and waiting (paused tests, priority -1 or lower, do not count as waiting), authors, workers, cores (total and by test type), nodes per second, games per minute, pending hours. If the API could not be reached, that row has only the time and the reason. |
| [`data/active_runs.csv`](../data/active_runs.csv) | Every unfinished test at the latest run, with its cores, workers, games, Elo and LLR. Its git history is a record of each test every 30 minutes. |
| [`data/finished_runs.csv`](../data/finished_runs.csv) | One row per finished test: outcome, bounds, games, Elo and estimated core-hours. |
| [`data/workers.csv`](../data/workers.csv) | Every active worker at the latest run: the user who runs it, its cores, architecture, compiler, speed in MNps (its cores times the machines page's MNps per core), and the test it is playing. |
| [`data/llr_distribution.csv`](../data/llr_distribution.csv) | One row per run: how many SPRT tests were running, their median LLR, and how many fall in each of 16 equal LLR bins from the rejection bound to the acceptance bound (each test scaled by its own bounds onto the standard ±2.94). The chart shows the latest run of each hour and smooths each bin over 5 hours. |
| [`data/hourly_breakdown.jsonl`](../data/hourly_breakdown.jsonl) | One JSON line per run with cores per running test, cores and running tests per author, and cores, workers and MNps per contributor, architecture and compiler (older rows have no MNps). Only the last 15 days are kept; it feeds the 14-day band charts. |
| [`data/daily_breakdown.csv`](../data/daily_breakdown.csv) | Per day and per author, contributor, worker architecture or compiler: core-hours, plus test-hours (authors) or worker-hours (the rest), and MNps-hours for everything read from the machines page. Summed from the snapshots, each counting for the time since the previous one, at most an hour; rows of kind `hours` record how long each kind was observed that day, which the daily and weekly averages divide by (the one named `mnps` covers the MNps-hours, which started later). Kept for good; it feeds the long-range charts and the contributors table. |

Test types are checked in this order:

| Type | Rule | Typical TC |
|:--|:--|:--|
| Nodestime | either engine sets the `nodestime` option to a non-zero value (those tests count nodes rather than time) | 100+1 nodestime=60 |
| SPSA | parameter tuning run | 60+0.6 |
| Progtest | progression test: `master` against the last release, at least 60,000 fixed games (no SPRT or SPSA) at an LTC base time, described as a progression test | 60+0.6, 1 or 8 threads |
| VVLTC | more than one thread, base time of 40 s or more | 60+0.6, 8 threads |
| SMP | more than one thread, shorter base time | 5+0.05 or 20+0.2, 8 threads |
| VLTC | one thread, base time of 180 s or more | 180+1.8 |
| LTC | one thread, base time of 40 s or more (fishtest's own boundary) | 60+0.6 |
| STC | everything else | 10+0.1 |

Pending hours, Elo and the game-length estimate behind core-hours are ports of fishtest's code and match the numbers on its website.

fishtest divides the queued work by the cores connected at that moment, so pending hours shoot up while workers reconnect after an outage. The chart's axis ignores checks taken with fewer than half the usual cores (higher values run along the top, labelled with their peak), and daily averages weight each check by its cores.

Tests are also split into net tests, whose new side plays with different NNUE networks than the base (`new_nets` differs from `base_nets`), and search tests: every other test, i.e. code changes.

Finished tests are also split by their SPRT bounds: gainer bounds have a lower bound of 0 or more (such as [0, 2] and [0.5, 2.5]); simplification bounds have a negative lower bound (such as [-1.75, 0.25]).

The weekly charts cover a year of finished tests. Each run only fetches newly finished tests, so that year was loaded once with `python -m monitor backfill --days 365`, which pages through `/api/finished_runs` one page per second. Adding `--refresh` downloads the whole window again, which is how a new column (such as `net`) gets filled in for older tests.

## The VPS

`update.sh` works in a shallow clone of `main` (only the latest commit), so the clone stays a few megabytes however long the history grows, and ends each run with `git gc`. A run that starts while the previous one is still going is skipped, and if `main` moves during a run, the snapshot is taken again on top of it, up to three times. New code reaches the VPS with the next run, since each run starts from the latest `main`; only a change to `update.sh` itself needs copying again.

Setting it up, as the user that runs it:

```sh
mkdir -p ~/fishtest_track ~/.config/fishtest_track
curl -fsSL https://raw.githubusercontent.com/xu-shawn/fishtest_track/main/deploy/update.sh -o ~/fishtest_track/update.sh
chmod +x ~/fishtest_track/update.sh
install -m 600 /dev/null ~/.config/fishtest_track/env
# then put two lines in ~/.config/fishtest_track/env:
#   FISHTEST_API_TOKEN=fst_...          a fishtest API token, read scope
#   GITHUB_ACCESS_TOKEN=github_pat_...  a GitHub token that can push to this repository
crontab -e   # add: MAILTO=""  and  15,45 * * * * $HOME/fishtest_track/update.sh
```

It needs Python 3.11 or newer, git, `flock` and, for the proof-of-work fallback, a C compiler. Each run logs to `~/fishtest_track/update.log`.

## Running locally

Requires Python 3.11 or newer and nothing else (a C compiler makes the proof-of-work fallback fast).

```sh
python -m monitor collect                      # take one snapshot and update data/
python -m monitor charts --out build/charts    # draw the SVGs
python -m monitor readme --charts-url build/charts
python -m unittest                             # run the tests
```

`collect` reads `FISHTEST_API_TOKEN` from the environment; without it, it reads the machines page.
