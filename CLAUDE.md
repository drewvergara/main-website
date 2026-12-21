# drewvergara.com

Static HTML/CSS/JS site, no build step. The repo root is the web root of
https://drewvergara.com. Editing a file and deploying it is the whole workflow.

## Deploying to the live site

Every push to `main` deploys: `.github/workflows/deploy.yml` runs
`deploy.py --yes` with FTP credentials from repository secrets. Work on a
branch for anything not ready to publish.

`./deploy.py` does the same sync by hand (incremental, hash-based; see
DEPLOY.md). Credentials live in the gitignored `.env.deploy`.

- `./deploy.py --status` shows what would change without touching anything.
- `./deploy.py --yes` deploys without prompts.
- `./deploy.py --yes --only <paths>` pushes a subset.

Always run `--status` first and show the user the plan before a real deploy.
Never commit `.env.deploy`.

Paths in `.deployignore` are left alone on the server (never uploaded, never
deleted). `share/` exists only on the host and must stay listed there.
