# tfc-state-export

Download Terraform state files from an HCP Terraform / Terraform Enterprise
organisation, straight from the API. Python 3.9+, standard library only.

## Install

```bash
git clone <this repo> && cd tfc-state-export
chmod +x tfc_state_export.py
```

## Authentication

Create an API token that can read state versions in the workspaces you need
(HCP Terraform: User Settings → Tokens for a user token, or Organisation
Settings → API Tokens → Team Tokens for a team token that inherits the team's
workspace permissions). Then either:

```bash
export TFE_TOKEN=...                      # or TF_TOKEN_app_terraform_io
./tfc_state_export.py --org my-org --latest 3
```

```bash
# token stored in a KEY=VALUE dotenv file
./tfc_state_export.py --org my-org --latest 3 --token-file ~/.config/secrets.env
```

## Usage

Two arguments are required: one or more organisation names (`--org`) and how
many of the latest state versions per workspace to fetch (`--latest`).

```bash
./tfc_state_export.py --org my-org --latest 3
./tfc_state_export.py --org my-org other-org --latest 5
./tfc_state_export.py --org my-org --latest 1 --workspace 'prod-*' --workspace 'shared-*'
./tfc_state_export.py --org my-org --latest 3 --output ./backups --dry-run
./tfc_state_export.py --org my-org --latest 3 --host https://tfe.example.com
```

| Flag | Meaning |
|---|---|
| `--org ORG [ORG ...]` | organisation name(s), required, one or more (also repeatable) |
| `--latest N` | number of most recent finalised state versions per workspace, required |
| `--workspace PATTERN` | workspace name or glob, repeatable (default `*`, all) |
| `--output DIR` | destination directory (default `./tfc-state-backups`) |
| `--host URL` | HCP Terraform or TFE host (default `https://app.terraform.io`, env `TFE_HOST`) |
| `--token` | API token (default: `TFE_TOKEN` / `TF_TOKEN_app_terraform_io`) |
| `--token-file PATH` | dotenv file to read the token from |
| `--token-var KEY` | variable name inside `--token-file` (default `TFE_TOKEN`) |
| `--page-size N` | API page size (default 100) |
| `--timeout SEC` | per-request timeout (default 60) |
| `--retries N` | retries on 429 / 5xx / connection errors (default 3) |
| `--overwrite` | re-download files that already exist |
| `--dry-run` | print what would be downloaded, write nothing |

## Output layout

```
<output>/<org>/<workspace>/<org>_<workspace>_serial-<serial>_<UTC timestamp>_<state-version-id>.tfstate
<output>/manifest.json
```

The file name carries its origin and version, e.g.
`my-org_web-prod_serial-12_20261216015840Z_sv-i7rL1fTmYkTJn2nd.tfstate`:
organisation, workspace, state serial, UTC creation time, state-version ID.

`manifest.json` lists every state version seen, its organisation, workspace,
state-version ID, serial, created-at, terraform version, local path and what
the run did (`downloaded`, `exists`, `failed`). Listing failures are recorded
too, as records without a `state_version_id` and with `action: "failed"` and an
`error` string.

## Progress output

The script works in two phases so large estates stay transparent:

```
phase 1/2: discovering state versions ...
discovered my-org: 42 workspace(s) (3.1s)
plan: 126 state version(s) found, 120 to download, 6 already present
output: ./tfc-state-backups
phase 2/2: downloading 120 file(s) ...
[  1/120   0.8%] ok my-org/web-prod serial 12 (4821 bytes) -> ./tfc-state-backups/...
...
elapsed: 93.4s (0.78s/file)
manifest: ./tfc-state-backups/manifest.json
state versions seen: 126, downloaded: 120, failed: 0, already present: 6, listing errors: 0
```

Phase 1 only lists state versions (fast, paginated) and reports the total; phase
2 downloads one file at a time with a `[done/total  pct%]` prefix, and the run
ends with elapsed time, per-file average, and a summary line.

Files are written atomically (`.part` then rename) and the script is
idempotent: an existing file is skipped unless `--overwrite` is given.

## API notes

- Workspace list: `GET /api/v2/organizations/:org/workspaces` (paginated).
- State-version history: `GET /api/v2/state-versions?filter[workspace][name]=..&filter[organization][name]=..`
  (paginated). The per-workspace `/workspaces/:id/state-versions` path returns
  404 on some hosts, so the org-scoped filter is used instead.
- Download: the state version's `hosted-state-download-url` points at the API
  host's `/api/state-versions/<sv-id>/hosted_state`, which redirects (302) to a
  signed object-storage URL (some responses give that object URL directly).
  The `Authorization: Bearer` header is only ever attached when the request URL
  host matches the API host, and it is stripped on cross-host redirects, so the
  API token is never sent to the object-storage host.
- State files can contain secrets. Treat the output directory as sensitive
  (it is gitignored here) and do not commit it.

## How this compares with the IBM Support how-to

IBM Support article `ibm17263856` ("Download terraform state file locally from
workspace using HCP Terraform API") documents the manual path: find the
`sv-...` state version id in the workspace UI, then

```bash
curl -L -o state.tfstate \
  --header "Authorization: Bearer $TOKEN" \
  --header "Content-Type: application/vnd.api+json" \
  https://app.terraform.io/api/state-versions/sv-xxxx/hosted_state
```

This script automates the same flow across every workspace and state version:
it uses the state version's `hosted-state-download-url` (falling back to the
same `/api/state-versions/<sv-id>/hosted_state` endpoint), sends the bearer
token to the API host only, follows the redirect to object storage without
replaying the token, and saves every version under the naming convention above.
It additionally lists the history via the API, filters to finalised versions,
supports `--latest N`, `--workspace` globs, multiple organisations, `--dry-run`,
atomic writes, retries, and a `manifest.json` index.

## Exit codes

`0` success, `1` some items failed, `2` usage error or no token.
