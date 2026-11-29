# Load test: cache and Marketplace replicas (LP-88)

All numbers below were measured on 29 November 2026 with
`scripts/load/run_cases.py`; nothing is estimated. The raw Locust results
are in `scripts/load/results/` (one `<case>_stats.csv` per case, and
`summary.json`).

## Setup

- **Stack:** Docker Compose on one laptop (Windows 11, Intel Core
  i7-13620H, 16 GB RAM; Docker Desktop 29.7.2 with 16 CPUs and 7.6 GB for
  containers). Marketplace behind NGINX as in `docs/scaling.md` (LP-87),
  Redis cache as in LP-86. Same database, same data and same code for every
  case; only two settings change.
- **Data:** 5 fictional approved restaurants with 4 offers each (large
  stock, pickup open), plus 20 fictional customer accounts, made by the
  script through each service's own code. Other data in the local database
  stayed as it was.
- **Load (identical in every case):** Locust 2.47.0 on the same laptop,
  against the website (`http://127.0.0.1:8000`), 50 users, 10 started per
  second, 90 seconds per case (`scripts/load/locustfile.py`):
  - 9 in 10 users browse without signing in: the food list (weight 3),
    restaurant pages (4) and offer pages (2), waiting 0.5–1.5 s between
    pages;
  - 1 in 10 users sign in once, then repeatedly open an offer, reserve one
    unit and cancel it, waiting 1–3 s.
- **Before each case:** Marketplace recreated with the case's settings, the
  script waited until NGINX answered from exactly that many replicas with
  the cache on or off as intended, the cache was emptied (every case starts
  cold), and test orders left open by the previous case were cancelled.

## Results

| Case | Cache | Marketplace replicas | Requests/s | Median (ms) | p95 (ms) | Error rate | Requests |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | off | 1 | 26.4 | 680 | 2500 | 0.00% (0) | 2295 |
| 2 | off | 3 | 35.1 | 280 | 1500 | 0.00% (0) | 3080 |
| 3 | on | 1 | 33.9 | 330 | 1700 | 0.00% (0) | 3014 |
| 4 | on | 3 | 38.2 | 230 | 1100 | 0.00% (0) | 3352 |

Medians and p95 are over every request of the case (all pages).

### By page (median / p95, ms)

| Page | 1: off, x1 | 2: off, x3 | 3: on, x1 | 4: on, x3 |
| --- | --- | --- | --- | --- |
| Food list `/offers/` | 880 / 3300 | 390 / 1600 | 480 / 2100 | 320 / 1600 |
| Restaurant page `/restaurants/[id]/` | 760 / 1600 | 230 / 1000 | 260 / 790 | 180 / 620 |
| Offer page `/offers/[id]/` | 400 / 910 | 200 / 1200 | 280 / 750 | 200 / 580 |
| Reserve `/offers/[id]/reserve/` | 1300 / 2200 | 620 / 2100 | 750 / 1700 | 580 / 1100 |
| Cancel `/orders/[ref]/cancel/` | 660 / 1600 | 600 / 2000 | 690 / 1400 | 540 / 1100 |

Reservations made and cancelled per case: 87, 93, 96 and 113, all
successful (0 failures).

## What it shows

- **Both measures help, and together they help most.** From case 1 to
  case 4, throughput rose from 26.4 to 38.2 requests/s (+45%), the median
  fell from 680 to 230 ms and p95 from 2500 to 1100 ms, with no errors in
  any case.
- **The cache alone** (case 1 → 3) raised throughput by 28% and cut the
  median by half. It helps the pages it caches most: restaurant pages went
  from 760 to 260 ms median.
- **Three replicas alone** (case 1 → 2) gave a similar gain (+33%): one
  Marketplace process was the bottleneck under this load.
- **With the cache on, replicas add less** (case 3 → 4, +13%), because
  cached pages hardly reach Marketplace's database any more.
- Reserving and cancelling are never cached (they change stock), but they
  still got faster because they compete with fewer slow browse requests.

## Limits of this test

- One run per case, in a fixed order, on a laptop that also ran the load
  generator. Expect some run-to-run variation.
- Locust waits between pages (a closed workload), so requests/s is what 50
  users produced, not the maximum the system can serve.
- Every page goes through the single web container (Django development
  server), which is the same in every case and limits all of them.
- Signing in is slow by design (password hashing) and happened 5 times per
  case; it is in the totals.

## Run it again

```powershell
docker compose --env-file compose.env up -d --build --wait --scale marketplace=3
py -m venv .venv-locust
.\.venv-locust\Scripts\python.exe -m pip install -r scripts\load\requirements.txt
.\.venv\Scripts\python.exe scripts\load\run_cases.py --locust .venv-locust\Scripts\locust.exe --users 50 --spawn-rate 10 --duration 90s
```

It takes about 10 minutes, prints the table above with the new numbers, and
leaves Marketplace with the cache on and 3 replicas. The fictional
restaurants stay in the local database; their offers are taken down at the
end, so they leave the public pages.
