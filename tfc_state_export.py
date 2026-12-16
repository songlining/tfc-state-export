#!/usr/bin/env python3
"""Download Terraform state files from an HCP Terraform / TFE organisation.

Pure standard library, no dependencies.

Examples:

    # all state versions, all workspaces
    TFE_TOKEN=... ./tfc_state_export.py --org my-org

    # only the latest 3 versions for workspaces matching "prod-*"
    TFE_TOKEN=... ./tfc_state_export.py --org my-org --workspace 'prod-*' --latest 3

    # token from a dotenv-style file, custom output dir, dry run
    ./tfc_state_export.py --org my-org --token-file ~/.config/secrets.env \
        --output ./backups --dry-run
"""

import argparse
import fnmatch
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


def die(msg, code=2):
    sys.stderr.write(f"error: {msg}\n")
    sys.exit(code)


class Client:
    def __init__(self, host, token, page_size=DEFAULT_PAGE_SIZE, timeout=60, retries=3):
        self.host = host.rstrip("/")
        self.token = token
        self.page_size = page_size
        self.timeout = timeout
        self.retries = retries

    def _open(self, url, accept="application/json"):
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": accept,
            "User-Agent": "tfc-state-export/1.0",
        })
        for attempt in range(self.retries + 1):
            try:
                return urllib.request.urlopen(req, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                if e.code in RETRY_STATUS and attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise
            except urllib.error.URLError:
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise

    def get_json(self, path, params=None):
        url = self.host + path
        if params:
            url += "?" + urllib.parse.urlencode(params, safe="[]")
        with self._open(url) as r:
            return json.load(r)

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
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with self._open(url, accept="*/*") as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        tmp.replace(dest)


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
    }))
    items.sort(key=lambda s: (int(s["attributes"].get("serial", 0)),
                              s["attributes"].get("created-at", "")))
    return items


def main():
    p = argparse.ArgumentParser(
        description="Download Terraform state files from HCP Terraform / TFE.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--org", required=True, help="organisation name")
    p.add_argument("--workspace", action="append", default=None, metavar="PATTERN",
                   help="workspace name or glob, repeatable (default: all)")
    p.add_argument("--latest", type=int, default=None, metavar="N",
                   help="only the N most recent state versions per workspace (default: all)")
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

    patterns = args.workspace or ["*"]
    client = Client(args.host, load_token(args), args.page_size, args.timeout, args.retries)

    try:
        workspaces = list_workspaces(client, args.org, patterns)
    except urllib.error.HTTPError as e:
        die(f"listing workspaces failed: HTTP {e.code} {e.reason}")

    if not workspaces:
        die(f"no workspaces in {args.org} matched {patterns}", code=1)

    out_root = Path(args.output).expanduser()
    manifest = {
        "host": client.host,
        "organization": args.org,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "workspaces": [],
    }
    total = downloaded = skipped = 0

    for ws_id, ws_name in sorted(workspaces, key=lambda w: w[1]):
        versions = list_state_versions(client, args.org, ws_name)
        total += len(versions)
        if args.latest is not None:
            versions = versions[-args.latest:] if args.latest > 0 else []
        for sv in versions:
            a = sv["attributes"]
            serial = a.get("serial", "unknown")
            created = a.get("created-at", "")
            dest = out_root / args.org / ws_name / f"{ws_name}-s{serial}-{created[:10] or 'unknown'}.tfstate"
            entry = {
                "workspace": ws_name,
                "workspace_id": ws_id,
                "state_version_id": sv["id"],
                "serial": serial,
                "created_at": created,
                "terraform_version": a.get("terraform-version"),
                "size": a.get("size"),
                "path": str(dest),
                "action": None,
            }
            url = a.get("hosted-state-download-url")
            if not url:
                sv_full = client.get_json(f"/api/v2/state-versions/{sv['id']}")["data"]["attributes"]
                url = sv_full.get("hosted-state-download-url")
            if args.dry_run:
                entry["action"] = "would-download"
                print(f"[dry-run] {ws_name} serial {serial} -> {dest}")
            elif not url:
                entry["action"] = "no-hosted-state"
                print(f"[skip] {ws_name} serial {serial}: no hosted state download URL")
            elif dest.exists() and not args.overwrite:
                entry["action"] = "exists"
                skipped += 1
                print(f"[skip] {ws_name} serial {serial}: {dest} already exists")
            else:
                client.download(url, dest)
                entry["action"] = "downloaded"
                downloaded += 1
                print(f"[ok] {ws_name} serial {serial} -> {dest} ({dest.stat().st_size} bytes)")
            manifest["workspaces"].append(entry)

    manifest_path = out_root / args.org / "manifest.json"
    if not args.dry_run:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
        print(f"\nmanifest: {manifest_path}")
    print(f"state versions seen: {total}, downloaded: {downloaded}, "
          f"skipped: {skipped}, dry-run: {args.dry_run}")


if __name__ == "__main__":
    main()
