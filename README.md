# tfc-state-export

Download Terraform state files from an HCP Terraform / Terraform Enterprise
organisation, straight from the API. Python 3.9+, standard library only.

## Install

```bash
git clone <this repo> && cd tfc-state-export
chmod +x tfc_state_export.py
```

## Authentication

Create an API token with read access to the organisation (HCP Terraform:
User Settings → Tokens → *Team* or *User* token, scope: *Read* on the org).
Then either:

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
| `--latest N` | number of most recent state versions per workspace, required |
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
`my-org_web-prod_serial-12_20261216T015840Z_sv-i7rL1fTmYkTJn2nd.tfstate`:
organisation, workspace, state serial, UTC creation time, state-version ID.

`manifest.json` lists every state version seen, its organisation, workspace,
state-version ID, serial, created-at, terraform version, size, local path and
what the run did (`downloaded`, `exists`, `would-download`, `no-hosted-state`,
`failed`).

Files are written atomically (`.part` then rename) and the script is
idempotent: an existing file is skipped unless `--overwrite` is given.

## API notes

- Workspace list: `GET /api/v2/organizations/:org/workspaces` (paginated).
- State-version history: `GET /api/v2/state-versions?filter[workspace][name]=..&filter[organization][name]=..`
  (paginated). The per-workspace `/workspaces/:id/state-versions` path returns
  404 on some hosts, so the org-scoped filter is used instead.
- Download: the state version's `hosted-state-download-url` redirects (302) to
  a signed object URL; the `Authorization: Bearer` header is required on the
  first request and is stripped automatically on the cross-host redirect so the
  API token is never sent to the object-storage host.
- State files can contain secrets. Treat the output directory as sensitive
  (it is gitignored here) and do not commit it.

## Exit codes

`0` success, `1` nothing matched or some items failed, `2` usage / auth / API error.
