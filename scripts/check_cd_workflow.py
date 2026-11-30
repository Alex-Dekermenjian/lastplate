"""LP-92: check the delivery rules in .github/workflows/django.yml.

Runs in CI (smoke job) and locally; standard library only. It checks that:
1. pull requests and pushes to main both run the tests (the trigger);
2. the publish-images job runs only on a push to main and only after the
   test jobs (service) and the Compose smoke check (smoke) passed;
3. it builds and pushes the accounts, marketplace, reservations, web and
   (LP-94) delivery images to ghcr.io, tagged latest and the commit SHA;
4. it signs in with the built-in GITHUB_TOKEN and only this job may write
   packages (the workflow default stays read-only);
5. no other job pushes images.

    python scripts/check_cd_workflow.py
"""

import re
import sys
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "django.yml"
failures = []


def check(ok, label):
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


def jobs(text):
    """{job name: its text}, for the top-level jobs."""
    body = text.split("\njobs:\n", 1)[1]
    found = {}
    for part in re.split(r"\n(?=  [a-z][a-z0-9_-]*:\n)", "\n" + body):
        part = part.strip("\n")
        if part.startswith("  ") and not part.startswith("   "):
            found[part.split(":", 1)[0].strip()] = part
    return found


def main():
    text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
    head = text.split("\njobs:\n", 1)[0]
    check(re.search(r"pull_request:\s*\n\s*branches: \[main\]", head) is not None,
          "pull requests to main run the workflow")
    check(re.search(r"push:\s*\n\s*branches: \[main\]", head) is not None, "pushes to main run the workflow")
    check(re.search(r"^permissions:\s*\n\s*contents: read\s*$", head, re.M) is not None,
          "the workflow default permission stays read-only")

    found = jobs(text)
    check({"service", "smoke", "publish-images"} <= set(found), "jobs service, smoke and publish-images exist")
    publish = found.get("publish-images", "")
    check("needs: [service, smoke]" in publish, "publishing waits for every test job and the smoke check")
    check("if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in publish,
          "publishing runs only on a push to main (never for a pull request)")
    check("packages: write" in publish, "publish-images may write packages")
    check("password: ${{ secrets.GITHUB_TOKEN }}" in publish and "registry: ghcr.io" in publish,
          "it signs in to ghcr.io with the built-in GITHUB_TOKEN")
    for image, context in (("accounts", "services/accounts"), ("marketplace", "services/marketplace"),
                           ("reservations", "services/reservations"), ("web", "web"),
                           ("delivery", "services/delivery"),  # LP-94
                           ("payment", "services/payment")):  # LP-96
        check(f"image: {image}\n            context: {context}" in publish,
              f"it builds the {image} image from {context}")
    check("ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/lastplate-" in publish,
          "images go to ghcr.io/<owner>/lastplate-<service>")
    check(":latest" in publish and ":${{ github.sha }}" in publish, "tags are latest and the commit SHA")
    check("push: true" in publish, "the images are pushed")
    others = [name for name in found if name != "publish-images"]
    check(bool(others) and all("packages: write" not in found[name] and "push: true" not in found[name]
                               for name in others), "no other job can push images")

    print(f"\n{len(failures)} check(s) failed." if failures else "\nAll delivery workflow checks passed.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
