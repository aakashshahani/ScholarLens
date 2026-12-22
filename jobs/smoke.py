"""Check a running deployment from the outside, the way a browser uses it.

    python -m jobs.smoke https://api.example.com --site https://app.example.com
    python -m jobs.smoke ... --account     # also sign up, use and delete a throwaway account

Without --account it only reads. With it, one account is created and then deleted. Nothing here
can cost money: no upload, scan, answer or search.
"""

import argparse
import secrets
import sys
import time

import requests

failures = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}{f'  ({detail})' if detail != '' else ''}")


def read_only(api: str, site: str, commit: str | None) -> None:
    for attempt in range(6):   # a sleeping free server takes about a minute to start
        try:
            r = requests.get(f"{api}/api/ready", timeout=30)
            break
        except requests.RequestException:
            if attempt == 5:
                raise
            time.sleep(10)
    body = r.json() if "json" in r.headers.get("content-type", "") else {}
    check("database answers", r.status_code == 200 and body.get("database") is True, r.status_code)
    if commit:
        check(f"runs commit {commit[:7]}", body.get("version") == commit[:7], body.get("version"))
    check("API docs are hidden", requests.get(f"{api}/api/docs", timeout=30).status_code == 404)
    check("private data needs a sign-in", requests.get(f"{api}/api/papers", timeout=30).status_code == 401)
    check("admin routes are locked", requests.get(f"{api}/api/admin/llm-usage", timeout=30).status_code == 403)
    check("a dead share link is a 404", requests.get(f"{api}/api/shared/none", timeout=30).status_code == 404)
    allowed = requests.get(f"{api}/api/health", headers={"Origin": site}, timeout=30).headers
    check("the site may call the API", allowed.get("access-control-allow-origin") == site)
    denied = requests.get(f"{api}/api/health", headers={"Origin": "https://other.example"}, timeout=30).headers
    check("other sites may not", "access-control-allow-origin" not in denied)
    page = requests.get(site, timeout=30)
    check("the site loads over HTTPS only", page.status_code == 200 and "strict-transport-security" in page.headers)


def with_account(api: str, site: str) -> None:
    s = requests.Session()
    s.headers["Origin"] = site
    email = f"smoke-{secrets.token_hex(6)}@example.com"
    password = secrets.token_urlsafe(24)
    r = s.post(f"{api}/api/auth/register", json={"email": email, "password": password}, timeout=30)
    check("sign up", r.status_code == 200, r.status_code)
    if r.status_code != 200:
        return
    if token := r.json().get("session_token"):
        s.headers["Authorization"] = f"Bearer {token}"
    try:
        check("signed in", s.get(f"{api}/api/auth/me", timeout=30).json().get("email") == email)
        check("empty library reads", s.get(f"{api}/api/papers", timeout=30).status_code == 200)
        r = s.put(f"{api}/api/settings", json={"library_name": "Smoke test"}, timeout=30)
        saved = s.get(f"{api}/api/settings", timeout=30).json().get("library_name")
        check("a setting is written and read back", r.status_code == 200 and saved == "Smoke test", saved)
        problem = s.get(f"{api}/api/monitor/email", timeout=30).json().get("problem")
        print(f"     digest email: {problem or 'can be sent'}")
        check("export your data", s.get(f"{api}/api/account/export", timeout=60).status_code == 200)
    finally:
        r = s.post(f"{api}/api/account/delete", json={"email": email, "password": password}, timeout=60)
        check("the account is deleted", r.status_code in (200, 204), r.status_code)
    r = requests.post(f"{api}/api/auth/login", json={"email": email, "password": password}, timeout=30)
    check("and can't sign in again", r.status_code == 401, r.status_code)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("api")
    parser.add_argument("--site", required=True)
    parser.add_argument("--commit", help="the commit that should be running")
    parser.add_argument("--account", action="store_true")
    args = parser.parse_args()
    api, site = args.api.rstrip("/"), args.site.rstrip("/")
    read_only(api, site, args.commit)
    if args.account:
        with_account(api, site)
    sys.exit(f"{failures} check(s) failed" if failures else 0)


if __name__ == "__main__":
    main()
