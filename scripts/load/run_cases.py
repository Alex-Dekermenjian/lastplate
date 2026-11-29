"""LP-88: run the four load-test cases on the Docker Compose stack (docs/load-test.md).

Cases, with the same load each time: cache off/on x Marketplace 1/3
replicas behind NGINX (LP-86 cache, LP-87 scaling).

Steps:
1. Seed fictional data through each service's own manage.py shell:
   5 approved "LOADTEST ... (fictional)" restaurants with 4 offers each
   (large stock, pickup open now), and 20 fictional customers with one new
   random password. The password stays in this process: it goes to the
   containers on standard input and to Locust in its environment, and is
   never printed or written to disk.
2. For each case: recreate Marketplace with PUBLIC_CACHE_ENABLED on or off
   and 1 or 3 replicas, wait until NGINX answers from exactly that many,
   empty the cache, cancel LOADTEST orders left open, then run Locust
   headless against the website (http://127.0.0.1:8000) and keep its CSV.
3. At the end: Marketplace back to the cache on and 3 replicas, and the
   LOADTEST offers taken down, so they leave the public pages.

Locust runs on this computer (pip install -r scripts/load/requirements.txt):

    python scripts/load/run_cases.py --locust .venv-locust/Scripts/locust.exe --users 50 --duration 90s
"""

import argparse
import collections
import csv
import io
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
CASES = [
    ("cache-off-1-replica", False, 1),
    ("cache-off-3-replicas", False, 3),
    ("cache-on-1-replica", True, 1),
    ("cache-on-3-replicas", True, 3),
]
CUSTOMERS = 20
EMAIL_PATTERN = "loadtest-customer-{n}@example.test"

SEED_MARKETPLACE = """
from datetime import timedelta
from django.utils import timezone
from marketplace.models import Branch, Listing, Shop

now = timezone.now()
for number in range(1, 6):
    shop, _ = Shop.objects.get_or_create(
        operator_user_id=990000 + number,
        defaults={"name": f"LOADTEST Restaurant {number} (fictional)"})
    shop.name = f"LOADTEST Restaurant {number} (fictional)"
    shop.address = f"{number} Sample Street, Beirut (fictional)"
    shop.area = "Hamra"
    shop.public_contact = "+961 1 000 000"
    shop.approval_status = Shop.ApprovalStatus.APPROVED
    shop.suspended_at = None
    shop.save()
    branch = Branch.objects.filter(shop=shop, removed_at__isnull=True).first() or Branch.objects.create(
        shop=shop, name="Main", address=shop.address, area="Hamra")
    live = Listing.objects.filter(shop_id=shop.id, status=Listing.Status.PUBLISHED,
                                  pickup_end__gt=now + timedelta(hours=1))
    for offer in range(live.count(), 4):
        Listing.objects.create(
            shop_id=shop.id, branch=branch, title=f"LOADTEST Box {number}.{offer + 1} (fictional)",
            description="Fictional offer for the load test.", category="Bakery",
            original_price="10.00", discounted_price="4.00", total_quantity=100000,
            pickup_address=shop.address, pickup_start=now - timedelta(minutes=10),
            pickup_end=now + timedelta(hours=12), status=Listing.Status.PUBLISHED)
print(Listing.objects.filter(title__startswith="LOADTEST", status="PUBLISHED", pickup_end__gt=now).count())
"""

SEED_ACCOUNTS = """
import sys
from accounts.models import User

password = sys.stdin.readline().rstrip()
for number in range(1, %d + 1):
    email = "%s".format(n=number)
    user = User.objects.filter(email=email).first() or User.objects.create_user(
        email=email, display_name=f"Loadtest {number}", role=User.Role.CUSTOMER)
    user.set_password(password)
    user.must_change_password = False
    user.save()
print(User.objects.filter(email__startswith="loadtest-customer-").count())
""" % (CUSTOMERS, EMAIL_PATTERN)

CANCEL_LEFTOVERS = """
from reservations.cancellation import CancelRefused, cancel_by_customer
from reservations.models import Order
done = 0
for order in Order.objects.filter(status="CONFIRMED", customer_first_name="Loadtest"):
    try:
        cancel_by_customer(order.reservation_ref, order.customer_user_id)
        done += 1
    except CancelRefused:
        pass
print(done)
"""

TAKE_DOWN = """
from marketplace.models import Listing
done = 0
for listing in Listing.objects.filter(title__startswith="LOADTEST", status="PUBLISHED"):
    listing.status = Listing.Status.WITHDRAWN
    listing.save()
    done += 1
print(done)
"""


def compose(*args, stdin=None, env=None):
    result = subprocess.run(["docker", "compose", "--env-file", str(ROOT / "compose.env"), *args],
                            cwd=ROOT, input=stdin, capture_output=True, env=env)
    if result.returncode != 0:
        sys.exit(f"docker compose {' '.join(args[:2])} failed: {result.stderr.decode(errors='replace')[-800:]}")
    return result.stdout.decode().strip()


def shell(service, code, stdin=b""):
    return compose("exec", "-T", service, "python", "manage.py", "shell", "-v", "0", "-c", code, stdin=stdin)


def served_by(count=18):
    seen = collections.Counter()
    for _ in range(count):
        with urllib.request.urlopen("http://127.0.0.1:8002/api/listings", timeout=15) as response:
            seen[(response.headers.get("X-Served-By"), response.headers.get("X-Cache"))] += 1
    return seen


def set_marketplace(cache_on, replicas):
    env = {**os.environ, "PUBLIC_CACHE_ENABLED": "True" if cache_on else "False"}
    compose("up", "-d", "--wait", "--no-deps", "--force-recreate", "--scale", f"marketplace={replicas}",
            "marketplace", env=env)
    expected_cache = {"MISS", "HIT"} if cache_on else {"BYPASS"}
    for _ in range(60):
        time.sleep(2)
        try:
            seen = served_by()
        except OSError:
            continue
        backends = {backend for backend, _ in seen}
        caches = {cache for _, cache in seen}
        if len(backends) == replicas and caches <= expected_cache:
            return
    sys.exit(f"NGINX did not settle on {replicas} replica(s) with the cache {'on' if cache_on else 'off'}")


def run_locust(locust, case, users, spawn_rate, duration, password):
    prefix = RESULTS / case
    env = {**os.environ, "LOADTEST_PASSWORD": password, "LOADTEST_EMAIL_PATTERN": EMAIL_PATTERN}
    subprocess.run([locust, "-f", str(HERE / "locustfile.py"), "--headless", "--users", str(users),
                    "--spawn-rate", str(spawn_rate), "--run-time", duration, "--host", "http://127.0.0.1:8000",
                    "--csv", str(prefix), "--only-summary"], env=env, capture_output=True)
    stats = Path(f"{prefix}_stats.csv").read_text(encoding="utf-8")
    for suffix in ("_failures.csv", "_exceptions.csv", "_stats_history.csv"):
        Path(f"{prefix}{suffix}").unlink(missing_ok=True)
    return stats


def summary(stats_csv):
    rows = {row["Name"]: row for row in csv.DictReader(io.StringIO(stats_csv))}
    total = rows["Aggregated"]
    requests, failures = int(total["Request Count"]), int(total["Failure Count"])
    return {"requests": requests, "rps": float(total["Requests/s"]), "median": total["50%"],
            "p95": total["95%"], "failures": failures,
            "error_rate": 100.0 * failures / requests if requests else 0.0,
            "per_page": {name: {"median": row["50%"], "p95": row["95%"], "requests": row["Request Count"],
                                "failures": row["Failure Count"], "rps": row["Requests/s"]}
                         for name, row in rows.items() if name != "Aggregated"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--locust", default="locust", help="the locust program")
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--spawn-rate", type=int, default=10)
    parser.add_argument("--duration", default="90s")
    args = parser.parse_args()
    RESULTS.mkdir(exist_ok=True)

    print("live LOADTEST offers:", shell("marketplace", SEED_MARKETPLACE), flush=True)
    password = secrets.token_urlsafe(24)
    print("LOADTEST customers:", shell("accounts", SEED_ACCOUNTS, (password + "\n").encode()), flush=True)

    results = {}
    try:
        for case, cache_on, replicas in CASES:
            print(f"\n== {case}: cache {'on' if cache_on else 'off'}, Marketplace x{replicas}", flush=True)
            set_marketplace(cache_on, replicas)
            compose("exec", "-T", "redis", "redis-cli", "-n", "0", "FLUSHDB")
            print("   leftover LOADTEST orders cancelled:", shell("reservations", CANCEL_LEFTOVERS), flush=True)
            stats = run_locust(args.locust, case, args.users, args.spawn_rate, args.duration, password)
            results[case] = summary(stats)
            r = results[case]
            print(f"   {r['rps']:.1f} req/s, median {r['median']} ms, p95 {r['p95']} ms, "
                  f"errors {r['error_rate']:.2f}% ({r['failures']}/{r['requests']})", flush=True)
    finally:
        set_marketplace(True, 3)
        shell("reservations", CANCEL_LEFTOVERS)
        print("LOADTEST offers taken down:", shell("marketplace", TAKE_DOWN))

    print("\n| Case | Requests/s | Median (ms) | p95 (ms) | Error rate | Requests |")
    print("| --- | --- | --- | --- | --- | --- |")
    for case, r in results.items():
        print(f"| {case} | {r['rps']:.1f} | {r['median']} | {r['p95']} | {r['error_rate']:.2f}% "
              f"({r['failures']}) | {r['requests']} |")
    (RESULTS / "summary.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
