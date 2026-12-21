# Deploying drewvergara.com

The live site is a plain static site served from the `/drewvergara.com`
folder of the web host's FTP account. `deploy.py` syncs this repo to that
folder over FTP, uploading only what changed. This repository is public, so
the host, user name and password live only in `.env.deploy` and in the
repository secrets, never in a committed file.

## Automatic deploy from GitHub

`.github/workflows/deploy.yml` runs `deploy.py --yes` on every push to
`main`, so a push from anywhere goes live within a minute or two. The Actions
tab also has a "Run workflow" button for a manual deploy with extra flags
such as `--no-delete` or `--full`.

Because `--yes` runs unattended, a file deleted on `main` is deleted from the
live site. Work on a branch for anything not ready to publish.

One-time setup: add the FTP values as repository secrets under
Settings > Secrets and variables > Actions. From a machine with the GitHub
CLI and a filled-in `.env.deploy`:

```bash
gh secret set -f .env.deploy
```

That reads every `KEY=value` line of the file and creates one secret per key
(`FTP_HOST`, `FTP_PORT`, `FTP_USER`, `FTP_PASS`, `FTP_REMOTE_DIR`).

## Deploying by hand

One-time setup per machine: copy `.env.deploy.example` to `.env.deploy` and
fill in `FTP_HOST`, `FTP_USER` and `FTP_PASS`. The file is gitignored; never commit it. The script only
needs the Python 3 that ships with macOS.

```bash
./deploy.py --status      # what would change? (safe, read-only)
./deploy.py               # upload changes; asks before deleting anything
./deploy.py --yes         # same, no prompts
./deploy.py --only index.html images/   # push just these paths
```

The script also reads `FTP_HOST`, `FTP_USER`, `FTP_PASS`, `FTP_REMOTE_DIR`
and optionally `FTP_PORT` from environment variables, which win over the
file. That is how the GitHub workflow passes them in.

## What it does

- Hashes every local file, minus `.deployignore` and built-in exclusions
  such as `.git`, `.github`, `.claude`, `.DS_Store`, `.env.deploy`,
  `deploy.py`, `DEPLOY.md` and `CLAUDE.md`.
- Reads the manifest of what was last deployed from the FTP home folder
  (`/.deploy-manifest-drewvergara.com.json`, outside the web root).
- Uploads new and changed files via a temp name and a rename, so visitors
  never see a half-written file. Creates folders as needed.
- Deletes remote files that no longer exist locally (asks first unless
  `--yes`; skip with `--no-delete`), then removes folders left empty.
- Writes the updated manifest back, keeps a copy in `.deploy/manifest.json`
  and appends a line to `.deploy/deploy.log` with the git revision deployed.

If the server has no manifest yet (first run), the script lists the remote
tree and treats any file with the same size as the local copy as already in
sync. `--full` forces a complete re-upload if you ever doubt the server
matches.

## Server-only files

Anything matching `.deployignore` is unmanaged: never uploaded, and never
deleted from the server. `share/` is listed there because it exists on the
host but not in this repo. Add any other folder you keep only on the server
before the next deploy, or the sync will remove it.

## Flags

| Flag | Meaning |
| --- | --- |
| `--status` | Show pending uploads/deletes and exit. Changes nothing. |
| `--dry-run` | Same as `--status`. |
| `--yes`, `-y` | No confirmation prompts. |
| `--only PATH ...` | Restrict the sync (uploads and deletes) to these files or folders. |
| `--no-delete` | Never delete anything on the server. |
| `--full` | Re-upload every file regardless of the manifest. |
| `-v` | Verbose. |

## Notes and caveats

- The script speaks plain FTP. If the host account is switched to SFTP, the
  script should be moved to SFTP with it.
- An interrupted deploy is safe to re-run: files already uploaded are live
  and the manifest is checkpointed every 25 files.
