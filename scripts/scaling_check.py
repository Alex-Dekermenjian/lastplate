"""LP-87: check Marketplace scaling behind NGINX on the Docker Compose stack.

Start the stack with three Marketplace replicas first (docs/scaling.md):

    docker compose --env-file compose.env up -d --build --wait --scale marketplace=3
    .\\.venv\\Scripts\\python.exe scripts\\scaling_check.py

It checks, and prints PASS/FAIL for each:
1. three Marketplace containers are running and healthy;
2. NGINX (127.0.0.1:8002, the address the services use as marketplace-lb)
   spreads requests round-robin over all three (its X-Served-By header);
3. with one replica stopped, every request to NGINX and every page of the
   website still answers 200, while requests keep flowing;
4. the stopped replica starts again and NGINX sends it requests again.
It changes no data: it only reads public pages and stops/starts a container.
"""

import collections
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LB = "http://127.0.0.1:8002"
WEB = "http://127.0.0.1:8000"
failures = []


def check(ok, label, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        failures.append(label)
    return ok


def compose(*args):
    return subprocess.run(["docker", "compose", "--env-file", str(ROOT / "compose.env"), *args],
                          cwd=ROOT, capture_output=True, text=True)


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            response.read()
            return response.status, response.headers.get("X-Served-By", "")
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("X-Served-By", "")
    except (urllib.error.URLError, OSError):
        return None, ""


def replicas():
    out = compose("ps", "marketplace", "--format", "{{.Name}} {{.Health}}").stdout.split("\n")
    return [line.split() for line in out if line.strip()]


def spread(count=30):
    served = collections.Counter(get(f"{LB}/api/listings")[1] for _ in range(count))
    served.pop("", None)
    return served


def load_while(action, seconds=12):
    """Send requests to NGINX and the website from 4 threads while action() runs."""
    statuses = collections.Counter()
    lock = threading.Lock()
    stop = threading.Event()

    def worker(urls):
        while not stop.is_set():
            for url in urls:
                status = get(url)[0]
                with lock:
                    statuses[status] += 1

    groups = [(f"{LB}/api/listings",), (f"{WEB}/offers/",), (f"{LB}/api/listings", f"{WEB}/"), (f"{WEB}/offers/",)]
    threads = [threading.Thread(target=worker, args=(urls,), daemon=True) for urls in groups]
    for thread in threads:
        thread.start()
    action()
    time.sleep(seconds)
    stop.set()
    for thread in threads:
        thread.join(timeout=20)
    return statuses


def main():
    print("== Replicas")
    running = replicas()
    healthy = [parts[0] for parts in running if len(parts) > 1 and parts[1] == "healthy"]
    if not check(len(healthy) == 3, "three healthy Marketplace replicas", running):
        sys.exit("Start them with: docker compose --env-file compose.env up -d --wait --scale marketplace=3")

    print("== Round-robin")
    served = spread()
    check(len(served) == 3, "NGINX sent requests to all three replicas", dict(served))
    check(len(served) == 3 and max(served.values()) - min(served.values()) <= 2,
          f"evenly spread: {dict(served)}", dict(served))

    print("== One replica stopped")
    victim = sorted(healthy)[1]
    statuses = load_while(lambda: subprocess.run(["docker", "stop", "-t", "2", victim], capture_output=True))
    total = sum(statuses.values())
    check(total > 50 and set(statuses) == {200},
          f"all {total} requests answered 200 while {victim} was stopped", dict(statuses))
    served = spread()
    check(len(served) == 2, f"NGINX now uses the two remaining replicas: {dict(served)}", dict(served))
    status, _ = get(f"{WEB}/offers/")
    check(status == 200, "the food list still opens on the website", status)

    print("== Replica back")
    subprocess.run(["docker", "start", victim], capture_output=True)
    for _ in range(60):
        if len(spread(9)) == 3:
            break
        time.sleep(2)
    check(len(spread()) == 3, f"{victim} is back and receives requests again")

    print(f"\n{len(failures)} check(s) failed." if failures else "\nAll scaling checks passed.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
