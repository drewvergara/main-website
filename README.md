# drewvergara.com

Personal site of Drew Vergara. Plain static HTML, CSS and JavaScript with no
build step; the repo root is the web root of https://drewvergara.com.

## Layout

| Path | What it is |
| --- | --- |
| `index.html` | The site: one page, styles and scripts inline. |
| `images/tiles/` | The nine 4:5 tiles shown in the work row. |
| `images/` | Full-size project images the tiles were cropped from. |
| `favicon.svg`, `favicon.ico`, `apple-touch-icon.png` | The DV site icon: vector, classic (16/32/48px) and iOS home screen. |
| `_archive_index.html`, `css/`, `js/` | The previous version of the site, kept for reference. |
| `deploy.py`, `.deployignore` | FTP deploy script and its skip list. |
| `.github/workflows/deploy.yml` | Deploys on every push to `main`. |

## Working on it

Open `index.html` in a browser, or serve the folder:

```bash
python3 -m http.server 8000
```

## Going live

Pushing to `main` deploys to the live site within a minute or two. Use a
branch for anything not ready to publish. See [DEPLOY.md](DEPLOY.md) for the
one-time secret setup and for deploying by hand.
