#!/usr/bin/env python3
"""Download Terraform state files from an HCP Terraform / TFE organisation.

Pure standard library, no dependencies.

Examples:

    # latest 3 state versions of every workspace in one org
    TFE_TOKEN=... ./tfc_state_export.py --org my-org --latest 3

    # several orgs, only workspaces matching "prod-*"
    TFE_TOKEN=... ./tfc_state_export.py --org my-org other-org --latest 5 \
        --workspace 'prod-*'

    # token from a dotenv-style file, custom output dir, dry run
    ./tfc_state_export.py --org my-org --latest 3 --token-file ~/.config/secrets.env \
        --output ./backups --dry-run
"""

import argparse
import fnmatch
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_HOST = "https://app.terraform.io"
DEFAULT_PAGE_SIZE = 100
RETRY_STATUS = {429, 500, 502, 503, 504}
API_ERRORS = (urllib.error.HTTPError, urllib.error.URLError, http.client.HTTPException, OSError)


def die(msg, code=2):
    sys.stderr.write(f"error: {msg}\n")
    sys.exit(code)


class RedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never forward the API token to another host."""

    def __init__(self, api_netloc):
        self.api_netloc = api_netloc

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != self.api_netloc:
            new.remove_header("Authorization")
        return new


class Client:
    def __init__(self, host, token, page_size=DEFAULT_PAGE_SIZE, timeout=60, retries=3):
        if "://" not in host:
            host = "https://" + host
        self.host = host.rstrip("/")
        self.netloc = urllib.parse.urlparse(self.host).netloc
        self.token = token
        self.page_size = page_size
        self.timeout = timeout
        self.retries = retries
        self.opener = urllib.request.build_opener(RedirectHandler(self.netloc))

    def _delay(self, attempt, err=None):
        if err is not None and getattr(err, "headers", None) is not None:
            ra = err.headers.get("Retry-After")
            if ra and ra.strip().isdigit():
                return min(int(ra.strip()), 120)
        return 2 ** attempt

    def request(self, url, accept="application/json"):
        """GET a URL into bytes, retrying transient errors and short reads.

        The API token is only attached for our own API host; a presigned or
        redirected object-storage URL from another host needs no token.
        """
        headers = {"Accept": accept, "User-Agent": "tfc-state-export/1.0"}
        if urllib.parse.urlparse(url).netloc == self.netloc:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, headers=headers)
        for attempt in range(self.retries + 1):
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code in RETRY_STATUS and attempt < self.retries:
                    time.sleep(self._delay(attempt, e))
                    continue
                raise
            except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
                if attempt < self.retries:
                    time.sleep(self._delay(attempt))
                    continue
                raise

    def get_json(self, path, params=None):
        url = self.host + path
        if params:
            url += "?" + urllib.parse.urlencode(params, safe="[]")
        return json.loads(self.request(url))

    def paginate(self, path, params=None):
        params = dict(params or {})
        params.setdefault("page[size]", self.page_size)
        page = 1
        while True:
            params["page[number]"] = page
            body = self.get_json(path, params)
            for item in body.get("data", []):
                yield item
            pg = body.get("meta", {}).get("pagination", {})
            if not pg.get("next-page") or page >= int(pg.get("total-pages", page)):
                return
            page += 1

    def download(self, url, dest):
        data = self.request(url, accept="*/*")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


def load_token(args):
    if args.token:
        return args.token
    env = os.environ.get("TFE_TOKEN") or os.environ.get("TF_TOKEN_app_terraform_io")
    if env:
        return env
    if args.token_file:
        path = Path(os.path.expanduser(args.token_file))
        if not path.is_file():
            die(f"token file not found: {path}")
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            line = line.removeprefix("export ").strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == args.token_var:
                return v.strip().strip("\"'")
        die(f"{args.token_var} not found in {path}")
    die("no token: pass --token, set TFE_TOKEN, or use --token-file")


def list_workspaces(client, org, patterns):
    out = []
    for ws in client.paginate(f"/api/v2/organizations/{urllib.parse.quote(org)}/workspaces"):
        name = ws["attributes"]["name"]
        if any(fnmatch.fnmatch(name, p) for p in patterns):
            out.append((ws["id"], name))
    return out


def list_state_versions(client, org, ws_name):
    items = list(client.paginate("/api/v2/state-versions", {
        "filter[organization][name]": org,
        "filter[workspace][name]": ws_name,
        "filter[status]": "finalized",
    }))
    items.sort(key=lambda s: (int(s["attributes"].get("serial") or 0),
                              s["attributes"].get("created-at") or ""))
    return items


def write_manifest(path, manifest):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(manifest, indent=2) + "\n")
    tmp.replace(path)


def build_plan(client, args, patterns, manifest):
    """Discover every state version to fetch before downloading anything."""
    plan = []
    failures = 0
    matched = 0

    for org in args.org:
        started = time.monotonic()
        try:
            workspaces = list_workspaces(client, org, patterns)
        except (*API_ERRORS, ValueError) as e:
            failures += 1
            print(f"[fail] {org}: listing workspaces failed: {e}", file=sys.stderr)
            manifest["workspaces"].append({
                "organization": org, "action": "failed", "error": str(e),
            })
            continue
        if not workspaces:
            print(f"[warn] {org}: no workspaces matched {patterns}", file=sys.stderr)
            continue
        matched += len(workspaces)
        print(f"discovered {org}: {len(workspaces)} workspace(s) ({time.monotonic() - started:.1f}s)")

        for ws_id, ws_name in sorted(workspaces, key=lambda w: w[1]):
            try:
                versions = list_state_versions(client, org, ws_name)
            except (*API_ERRORS, ValueError) as e:
                failures += 1
                manifest["workspaces"].append({
                    "organization": org, "workspace": ws_name,
                    "workspace_id": ws_id, "action": "failed", "error": str(e),
                })
                print(f"[fail] {org}/{ws_name}: listing state versions failed: {e}",
                      file=sys.stderr)
                continue
            for sv in versions[-args.latest:]:
                a = sv["attributes"]
                serial = a.get("serial")
                serial = "unknown" if serial is None else serial
                created = a.get("created-at") or ""
                stamp = "".join(c for c in created[:19] if c.isdigit()) + "Z"
                dest = (args.output / org / ws_name
                        / f"{org}_{ws_name}_serial-{serial}_{stamp}_{sv['id']}.tfstate")
                # IBM Support ibm17263856 downloads state via the undocumented
                # /api/state-versions/<sv-id>/hosted_state; used only as a
                # fallback when the API omits hosted-state-download-url.
                url = (a.get("hosted-state-download-url")
                       or f"{client.host}/api/state-versions/{sv['id']}/hosted_state")
                plan.append({
                    "organization": org,
                    "workspace": ws_name,
                    "workspace_id": ws_id,
                    "state_version_id": sv["id"],
                    "serial": serial,
                    "created_at": created,
                    "terraform_version": a.get("terraform-version"),
                    "path": str(dest),
                    "_dest": dest,
                    "_url": url,
                    "action": None,
                })
    return plan, failures, matched


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(
        description="Download Terraform state files from HCP Terraform / TFE.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--org", required=True, nargs="+", action="extend", metavar="ORG",
                   help="organisation name, one or more (also repeatable)")
    p.add_argument("--latest", required=True, type=int, metavar="N",
                   help="number of most recent state versions per workspace")
    p.add_argument("--workspace", action="append", default=None, metavar="PATTERN",
                   help="workspace name or glob, repeatable (default: all)")
    p.add_argument("--output", default="./tfc-state-backups", metavar="DIR",
                   help="destination directory")
    p.add_argument("--host", default=os.environ.get("TFE_HOST", DEFAULT_HOST),
                   help="HCP Terraform / TFE host URL (also TFE_HOST)")
    p.add_argument("--token", default=None, help="API token (else TFE_TOKEN env or --token-file)")
    p.add_argument("--token-file", default=None, metavar="PATH",
                   help="read KEY=VALUE dotenv file for the token")
    p.add_argument("--token-var", default="TFE_TOKEN", metavar="KEY",
                   help="variable name to read from --token-file")
    p.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, metavar="N",
                   help="API page size")
    p.add_argument("--timeout", type=int, default=60, metavar="SEC",
                   help="per-request timeout")
    p.add_argument("--retries", type=int, default=3, metavar="N",
                   help="retries on 429/5xx/connection errors")
    p.add_argument("--overwrite", action="store_true",
                   help="re-download state files that already exist")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be downloaded, download nothing")
    args = p.parse_args()
    if args.latest < 1:
        die("--latest must be 1 or more")

    patterns = args.workspace or ["*"]
    args.output = Path(args.output).expanduser()
    client = Client(args.host, load_token(args), args.page_size, args.timeout, args.retries)

    manifest = {
        "host": client.host,
        "organizations": args.org,
        "latest": args.latest,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "workspaces": [],
    }

    print("phase 1/2: discovering state versions ...")
    plan, discovery_failures, matched = build_plan(client, args, patterns, manifest)
    failures = discovery_failures
    if not matched and not plan and not failures:
        die(f"no workspaces in {args.org} matched {patterns}", code=1)

    todo = []
    for entry in plan:
        if entry["_dest"].exists() and not args.overwrite:
            entry["action"] = "exists"
        else:
            todo.append(entry)

    print(f"plan: {len(plan)} state version(s) found, {len(todo)} to download, "
          f"{len(plan) - len(todo)} already present")
    print(f"output: {args.output}")
    if args.dry_run:
        for entry in plan:
            mark = "would-download" if entry in todo else "exists"
            print(f"[dry-run] ({mark}) {entry['organization']}/{entry['workspace']} "
                  f"serial {entry['serial']} -> {entry['path']}")
        print(f"\nstate versions seen: {len(plan)}, would download: {len(todo)}, "
              f"already present: {len(plan) - len(todo)}, "
              f"errors: {failures}, dry-run: True")
        if failures:
            sys.exit(1)
        return

    print(f"phase 2/2: downloading {len(todo)} file(s) ...")
    started = time.monotonic()
    downloaded = 0
    total = len(todo)
    for index, entry in enumerate(todo, 1):
        label = f"{entry['organization']}/{entry['workspace']} serial {entry['serial']}"
        pct = 100.0 * index / total if total else 100.0
        try:
            client.download(entry["_url"], entry["_dest"])
            entry["action"] = "downloaded"
            downloaded += 1
            print(f"[{index}/{total} {pct:5.1f}%] ok {label} "
                  f"({entry['_dest'].stat().st_size} bytes) -> {entry['path']}")
        except (*API_ERRORS, ValueError) as e:
            entry["action"] = "failed"
            entry["error"] = str(e)
            failures += 1
            print(f"[{index}/{total} {pct:5.1f}%] fail {label}: {e}", file=sys.stderr)

    for entry in plan:
        entry.pop("_dest", None)
        entry.pop("_url", None)
    manifest["workspaces"] = plan

    manifest_path = args.output / "manifest.json"
    write_manifest(manifest_path, manifest)
    if total:
        elapsed = time.monotonic() - started
        print(f"\nelapsed: {elapsed:.1f}s ({elapsed / total:.2f}s/file)")
    print(f"manifest: {manifest_path}")
    print(f"state versions seen: {len(plan)}, downloaded: {downloaded}, "
          f"failed: {failures - discovery_failures}, already present: {len(plan) - total}, "
          f"listing errors: {discovery_failures}")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
