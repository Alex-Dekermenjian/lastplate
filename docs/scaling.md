# Scaling Marketplace behind NGINX (LP-87)

Marketplace serves the busiest pages (the food list and restaurant pages),
so it is the service we run as several copies. Docker Compose starts three
Marketplace containers, and an NGINX container in front of them shares the
work out. Nothing changes for users: the website, its pages and its URLs
are the same.

```
browser ─► web :8000 ─┐
                      ├─► marketplace-lb (NGINX, :8002 on this computer)
reservations, timers ─┘        │ round-robin, skips a replica that is down
                               ├─► marketplace-1 ─┐
                               ├─► marketplace-2 ─┼─► PostgreSQL (lastplate_marketplace), Redis
                               └─► marketplace-3 ─┘
```

- **NGINX** (`marketplace-lb`, config in `docker/nginx/marketplace.conf`)
  sends each request to the next replica in turn (round-robin). It asks
  Docker's DNS every 5 seconds which replicas exist, so replicas added or
  stopped are picked up without restarting it.
- **Health.** A replica that refuses a connection, times out or answers
  502/503/504 is skipped for 10 seconds and the request goes to the next
  replica. A request a replica already received is retried elsewhere only if
  it is safe to repeat (GET); a POST is never sent twice. Docker checks
  every replica on `/health/ready/` and checks NGINX on `/health/ready/`
  through to a replica.
- **The other services call Marketplace through NGINX:** web, Reservations
  and the timers use `MARKETPLACE_SERVICE_URL=http://marketplace-lb:8000`.
- **Same address as before.** NGINX has the old `127.0.0.1:8002`, so the
  Marketplace Django admin (staff backup) and every script keep working.
  The replicas themselves have no port on this computer.
- **Shared state stays shared.** All replicas use the same database, the
  same Redis cache (LP-86) and the same photo volume, so any replica can
  answer any request.

## Demo commands (PowerShell, from the repository folder)

### 1. Start everything with three Marketplace replicas

```powershell
docker compose --env-file compose.env up -d --build --wait --scale marketplace=3
docker compose --env-file compose.env ps
```

You should see `marketplace-1`, `marketplace-2`, `marketplace-3` (healthy,
no host port) and `marketplace-lb-1` on `127.0.0.1:8002`. Open the site at
http://127.0.0.1:8000/ as usual.

On a brand-new database, start with one replica first so only one runs the
migrations, then scale (step 3).

### 2. See the round-robin

Each answer from NGINX says which replica served it (`X-Served-By`):

```powershell
1..6 | ForEach-Object { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8002/api/listings).Headers["X-Served-By"] }
```

Six requests, three different addresses, in turn.

### 3. Scale up or down

```powershell
docker compose --env-file compose.env up -d --wait --scale marketplace=1
docker compose --env-file compose.env up -d --wait --scale marketplace=3
```

### 4. Stop one replica: the app keeps working

```powershell
docker stop lastplate-dev-marketplace-2
# the site still works: open http://127.0.0.1:8000/offers/ and a restaurant page
1..6 | ForEach-Object { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8002/api/listings).StatusCode }
docker start lastplate-dev-marketplace-2      # it joins again within a few seconds
```

### 5. The automatic check

```powershell
.\.venv\Scripts\python.exe scripts\scaling_check.py
```

It checks three healthy replicas, an even round-robin, that all requests to
NGINX and the website answer 200 while one replica is stopped, and that the
replica receives requests again after it starts. Result on 29 Nov 2026:

```
PASS three healthy Marketplace replicas
PASS NGINX sent requests to all three replicas
PASS evenly spread: 10 / 10 / 10
PASS all 894 requests answered 200 while lastplate-dev-marketplace-2 was stopped
PASS NGINX now uses the two remaining replicas: 15 / 15
PASS the food list still opens on the website
PASS lastplate-dev-marketplace-2 is back and receives requests again
All scaling checks passed.
```

The whole order flow (`scripts\order flow check.py`) also passed with three
replicas behind NGINX.

## If reserving fails with "Something went wrong"

Reservations needs `RESERVATIONS_TO_MARKETPLACE_KEY` in `compose.env`
(added by LP-20). If your `compose.env` is older, run
`.\.venv\Scripts\python.exe scripts\init_dev_env.py` once; it only adds the
missing key and never prints or changes existing values. Then
`docker compose --env-file compose.env up -d --wait --scale marketplace=3`.

## Limits

- One computer: all replicas share its CPU, so three replicas help most when
  requests wait on the database or on other services, not on CPU (see the
  LP-88 load test, `docs/load-test.md`).
- Open-source NGINX checks health passively (it notices a failed request
  and skips that replica). Active probing of every replica is done by Docker
  (`/health/ready/`). Kubernetes would add both, plus restarts and rolling
  updates, and is the next step for production (`docs/architecture.md`).
