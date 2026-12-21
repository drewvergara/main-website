#!/usr/bin/env python3
"""
Deploy this site to the live server over FTP.

    ./deploy.py                 # sync everything that changed (asks before deleting)
    ./deploy.py --dry-run       # show what would happen, touch nothing
    ./deploy.py --yes           # no prompts (for scripts / Claude)
    ./deploy.py --only index.html images/   # push just these paths
    ./deploy.py --no-delete     # never remove remote files
    ./deploy.py --full          # re-upload every file regardless of change state
    ./deploy.py --status        # list pending changes and exit

How it decides what to upload
-----------------------------
A manifest listing the SHA-256 of every deployed file lives on the server in
the FTP home folder, one level above the web root (so it is never served to
visitors). Each run hashes the local files, diffs
them against the manifest, uploads only new/changed files, removes files that
no longer exist locally, then writes the updated manifest back.

On the very first run (no manifest on the server yet) the script walks the
remote tree and treats any file whose size matches the local copy as already
in sync, so it does not re-upload hundreds of megabytes that are already live.
Use --full once if you ever doubt the server matches the repo.

Uploads go to a temporary name and are renamed into place, so a visitor never
sees a half-written file. Credentials come from .env.deploy (gitignored).
Files to skip are listed in .deployignore; anything matching it is left alone
on the server too (never uploaded, never deleted).
"""

import argparse
import fnmatch
import ftplib
import hashlib
import io
import json
import os
import posixpath
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(ROOT, ".env.deploy")
IGNORE_FILE = os.path.join(ROOT, ".deployignore")
LOCAL_STATE_DIR = os.path.join(ROOT, ".deploy")
LOCAL_MANIFEST = os.path.join(LOCAL_STATE_DIR, "manifest.json")
LOCAL_LOG = os.path.join(LOCAL_STATE_DIR, "deploy.log")
TMP_SUFFIX = ".deploy-tmp"

# Always excluded, regardless of .deployignore.
BUILTIN_IGNORES = [
    ".git", ".git/**", ".gitignore", ".gitattributes",
    ".env.deploy", ".env.deploy*", ".deployignore",
    ".deploy", ".deploy/**", "deploy.py", "DEPLOY.md", "CLAUDE.md",
    ".claude", ".claude/**", ".github", ".github/**", ".DS_Store", "**/.DS_Store",
    "*" + TMP_SUFFIX, "**/*" + TMP_SUFFIX,
]


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def log(msg=""):
    print(msg, flush=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


ENV_KEYS = ("FTP_HOST", "FTP_USER", "FTP_PASS", "FTP_REMOTE_DIR")


def load_env():
    """Credentials from .env.deploy, or from the environment (CI, cloud sessions).

    Values set in the process environment win over the file, and the file is
    optional when every required key is present in the environment.
    """
    env = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                env[key.strip()] = value
    for key in ENV_KEYS + ("FTP_PORT",):
        if os.environ.get(key):
            env[key] = os.environ[key]
    missing = [k for k in ENV_KEYS if not env.get(k)]
    if missing:
        if not os.path.exists(ENV_FILE):
            sys.exit(
                f"Missing {ENV_FILE}\n"
                "Copy .env.deploy.example to .env.deploy and fill in the FTP credentials,\n"
                f"or set these environment variables: {', '.join(ENV_KEYS)}"
            )
        sys.exit(f"{ENV_FILE} (or the environment) is missing: {', '.join(missing)}")
    env.setdefault("FTP_PORT", "21")
    return env


def load_ignore_patterns():
    patterns = list(BUILTIN_IGNORES)
    if os.path.exists(IGNORE_FILE):
        with open(IGNORE_FILE, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if line and not line.startswith("#"):
                    patterns.append(line.rstrip("/"))
    return patterns


def is_ignored(rel_path, patterns):
    """rel_path uses forward slashes. A pattern matches the path itself or any parent dir."""
    parts = rel_path.split("/")
    candidates = {rel_path, parts[-1]}
    for i in range(1, len(parts)):
        candidates.add("/".join(parts[:i]))
    for pat in patterns:
        for cand in candidates:
            if fnmatch.fnmatchcase(cand, pat):
                return True
    return False


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_local(patterns):
    """Return {rel_path: {"size": int, "sha256": str}} for every deployable file."""
    files = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        rel_dir = os.path.relpath(dirpath, ROOT).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        # prune ignored directories so we never descend into .git etc.
        dirnames[:] = sorted(
            d for d in dirnames
            if not is_ignored(posixpath.join(rel_dir, d) if rel_dir else d, patterns)
        )
        for name in sorted(filenames):
            rel = posixpath.join(rel_dir, name) if rel_dir else name
            if is_ignored(rel, patterns):
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            files[rel] = {"size": os.path.getsize(full), "sha256": sha256_of(full)}
    return files


def git_summary():
    """Short description of the working tree for the deploy log. Never fatal."""
    try:
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                             capture_output=True, text=True, timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                               capture_output=True, text=True, timeout=5).stdout.strip()
        return rev or "no-git", bool(dirty)
    except Exception:
        return "no-git", False


# ----------------------------------------------------------------------------
# FTP client with reconnect
# ----------------------------------------------------------------------------

class Remote:
    def __init__(self, env, verbose=False):
        self.env = env
        self.verbose = verbose
        self.root = env["FTP_REMOTE_DIR"].rstrip("/") or "/"
        # Keep the manifest beside the site folder, outside the public web root.
        parent = posixpath.dirname(self.root) if self.root != "/" else "/"
        site_name = posixpath.basename(self.root) or "site"
        self.manifest_path = posixpath.join(parent, f".deploy-manifest-{site_name}.json")
        self.ftp = None
        self.known_dirs = set()
        self.connect()

    def connect(self):
        self.ftp = ftplib.FTP(timeout=60)
        self.ftp.encoding = "utf-8"
        self.ftp.connect(self.env["FTP_HOST"], int(self.env["FTP_PORT"]))
        self.ftp.login(self.env["FTP_USER"], self.env["FTP_PASS"])
        try:
            self.ftp.sendcmd("OPTS UTF8 ON")
        except ftplib.all_errors:
            pass
        self.ftp.set_pasv(True)
        self.ftp.cwd(self.root)
        self.known_dirs = {""}

    def close(self):
        try:
            self.ftp.quit()
        except ftplib.all_errors:
            try:
                self.ftp.close()
            except Exception:
                pass

    def _retry(self, label, fn, attempts=3):
        last = None
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except (ftplib.error_temp, EOFError, OSError, ftplib.error_proto) as exc:
                last = exc
                log(f"   ! {label}: {exc} (attempt {attempt}/{attempts}, reconnecting)")
                time.sleep(2 * attempt)
                try:
                    self.close()
                except Exception:
                    pass
                self.connect()
        raise RuntimeError(f"{label} failed after {attempts} attempts: {last}")

    def abs_path(self, rel):
        return posixpath.join(self.root, rel) if rel else self.root

    # -- directory handling --------------------------------------------------

    def ensure_dir(self, rel_dir):
        if rel_dir in self.known_dirs or not rel_dir:
            return
        parent = posixpath.dirname(rel_dir)
        if parent:
            self.ensure_dir(parent)
        try:
            self.ftp.mkd(self.abs_path(rel_dir))
        except ftplib.error_perm as exc:
            # 550 = already exists (or no permission; the upload will surface that)
            if not str(exc).startswith("550"):
                raise
        self.known_dirs.add(rel_dir)

    def walk(self):
        """Walk the remote tree with MLSD. Returns ({rel_file: size}, [rel_dirs])."""
        files, dirs = {}, []
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            self.known_dirs.add(rel_dir)
            entries = self._retry(f"list {rel_dir or '/'}",
                                  lambda: list(self.ftp.mlsd(self.abs_path(rel_dir), ["type", "size"])))
            for name, facts in entries:
                if name in (".", ".."):
                    continue
                rel = posixpath.join(rel_dir, name) if rel_dir else name
                if facts.get("type") == "dir":
                    dirs.append(rel)
                    stack.append(rel)
                elif facts.get("type") == "file":
                    try:
                        files[rel] = int(facts.get("size", -1))
                    except ValueError:
                        files[rel] = -1
        return files, dirs

    # -- transfer ------------------------------------------------------------

    def upload(self, rel, local_path):
        final = self.abs_path(rel)
        tmp = final + TMP_SUFFIX
        self.ensure_dir(posixpath.dirname(rel))

        def do():
            with open(local_path, "rb") as fh:
                self.ftp.storbinary(f"STOR {tmp}", fh, blocksize=256 * 1024)
            try:
                self.ftp.delete(final)
            except ftplib.error_perm:
                pass  # didn't exist
            self.ftp.rename(tmp, final)

        self._retry(f"upload {rel}", do)

    def write_manifest(self, data):
        final = self.manifest_path
        tmp = final + TMP_SUFFIX

        def do():
            self.ftp.storbinary(f"STOR {tmp}", io.BytesIO(data))
            try:
                self.ftp.delete(final)
            except ftplib.error_perm:
                pass
            self.ftp.rename(tmp, final)

        self._retry("write manifest", do)

    def read_manifest(self):
        buf = io.BytesIO()
        try:
            self.ftp.retrbinary(f"RETR {self.manifest_path}", buf.write)
        except ftplib.error_perm:
            return None
        return buf.getvalue()

    def delete_file(self, rel):
        def do():
            try:
                self.ftp.delete(self.abs_path(rel))
            except ftplib.error_perm as exc:
                if not str(exc).startswith("550"):
                    raise
        self._retry(f"delete {rel}", do)

    def remove_dir_if_empty(self, rel):
        try:
            self.ftp.rmd(self.abs_path(rel))
            return True
        except ftplib.error_perm:
            return False


# ----------------------------------------------------------------------------
# Planning
# ----------------------------------------------------------------------------

def read_remote_manifest(remote):
    raw = remote.read_manifest()
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        return data.get("files", {})
    except (ValueError, UnicodeDecodeError):
        log("   ! remote manifest is unreadable; treating this as a first run")
        return None


def bootstrap_manifest(remote, local):
    """First run: anything on the server with the same size as the local file is
    assumed in sync. Returns a manifest for those files plus the set of remote
    files that have no local counterpart."""
    log("No deploy manifest on the server yet; scanning the remote tree to bootstrap ...")
    remote_files, _ = remote.walk()
    manifest = {}
    for rel, info in local.items():
        if remote_files.get(rel) == info["size"]:
            manifest[rel] = {"size": info["size"], "sha256": info["sha256"]}
    extra = [r for r in remote_files if r not in local and not r.endswith(TMP_SUFFIX)]
    log(f"   {len(manifest)} of {len(local)} local files already match by size; "
        f"{len(extra)} remote files have no local copy")
    for rel in extra:
        manifest[rel] = {"size": remote_files[rel], "sha256": None}
    return manifest


def plan(local, manifest, only, full, allow_delete, patterns=()):
    def selected(rel):
        if not only:
            return True
        return any(rel == o or rel.startswith(o.rstrip("/") + "/") for o in only)

    uploads, deletes, unchanged = [], [], 0
    for rel, info in local.items():
        if not selected(rel):
            continue
        prev = manifest.get(rel)
        if full or prev is None or prev.get("sha256") != info["sha256"]:
            uploads.append(rel)
        else:
            unchanged += 1
    if allow_delete:
        for rel in manifest:
            # Ignored paths are unmanaged: never uploaded, and never deleted
            # from the server either (e.g. a server-only share/ folder).
            if rel not in local and selected(rel) and not is_ignored(rel, patterns):
                deletes.append(rel)
    return sorted(uploads), sorted(deletes), unchanged


def normalise_only(only):
    out = []
    for o in only or []:
        o = o.replace(os.sep, "/").strip("/")
        if o.startswith("./"):
            o = o[2:]
        if o:
            out.append(o)
    return out


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Deploy the site to the live server over FTP.")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    ap.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")
    ap.add_argument("--full", action="store_true", help="re-upload every file")
    ap.add_argument("--no-delete", action="store_true", help="never delete remote files")
    ap.add_argument("--only", nargs="+", metavar="PATH", help="restrict to these files/folders")
    ap.add_argument("--status", action="store_true", help="list pending changes and exit")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    env = load_env()
    patterns = load_ignore_patterns()
    only = normalise_only(args.only)

    for o in only:
        if not os.path.exists(os.path.join(ROOT, o)):
            sys.exit(f"--only path does not exist locally: {o}")

    log(f"Scanning local files ...")
    local = scan_local(patterns)
    total_bytes = sum(f["size"] for f in local.values())
    log(f"   {len(local)} files, {human(total_bytes)}")

    log(f"Connecting to {env['FTP_HOST']}:{env['FTP_PORT']} as {env['FTP_USER']} -> {env['FTP_REMOTE_DIR']}")
    remote = Remote(env, verbose=args.verbose)
    try:
        manifest = read_remote_manifest(remote)
        first_run = manifest is None
        if first_run:
            manifest = bootstrap_manifest(remote, local)

        allow_delete = not args.no_delete
        uploads, deletes, unchanged = plan(local, manifest, only, args.full, allow_delete, patterns)
        upload_bytes = sum(local[r]["size"] for r in uploads)

        log("")
        log(f"Plan: {len(uploads)} to upload ({human(upload_bytes)}), "
            f"{len(deletes)} to delete, {unchanged} unchanged")
        if uploads:
            log("  upload:")
            for r in uploads[:200]:
                log(f"    + {r}  ({human(local[r]['size'])})")
            if len(uploads) > 200:
                log(f"    ... and {len(uploads) - 200} more")
        if deletes:
            log("  delete from server:")
            for r in deletes:
                log(f"    - {r}")

        if not uploads and not deletes:
            log("\nNothing to do; the live site already matches.")
            if first_run and not args.dry_run and not args.status:
                remote.write_manifest(build_manifest_bytes(manifest))
                save_local_manifest(manifest)
                log("Wrote the initial deploy manifest to the server.")
            return 0

        if args.status or args.dry_run:
            log("\n(dry run; nothing changed)")
            return 0

        if deletes and not args.yes:
            answer = input(f"\nDelete {len(deletes)} file(s) from the live server? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                log("Skipping deletions this time (use --no-delete to silence this prompt).")
                deletes = []
        if not args.yes:
            answer = input("Proceed with deploy? [Y/n] ").strip().lower()
            if answer not in ("", "y", "yes"):
                log("Aborted.")
                return 1

        started = time.time()
        done_bytes = 0
        log("")
        for i, rel in enumerate(uploads, 1):
            size = local[rel]["size"]
            log(f"[{i}/{len(uploads)}] uploading {rel} ({human(size)})")
            remote.upload(rel, os.path.join(ROOT, rel))
            manifest[rel] = {"size": size, "sha256": local[rel]["sha256"]}
            done_bytes += size
            if i % 25 == 0:
                # checkpoint so an interrupted deploy does not re-upload everything
                remote.write_manifest(build_manifest_bytes(manifest))

        for rel in deletes:
            log(f"deleting {rel}")
            remote.delete_file(rel)
            manifest.pop(rel, None)

        # prune directories left empty by deletions (deepest first)
        if deletes:
            candidates = sorted({posixpath.dirname(r) for r in deletes if posixpath.dirname(r)},
                                key=lambda d: -d.count("/"))
            for d in candidates:
                while d:
                    if not remote.remove_dir_if_empty(d):
                        break
                    log(f"removed empty folder {d}/")
                    d = posixpath.dirname(d)

        remote.write_manifest(build_manifest_bytes(manifest))
        save_local_manifest(manifest)
        elapsed = time.time() - started
        log(f"\nDone: {len(uploads)} uploaded ({human(done_bytes)}), {len(deletes)} deleted "
            f"in {elapsed:.0f}s.")
        write_log(uploads, deletes, elapsed)
        return 0
    finally:
        remote.close()


def build_manifest_bytes(manifest):
    rev, dirty = git_summary()
    payload = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git": rev + ("+dirty" if dirty else ""),
        "files": manifest,
    }
    return json.dumps(payload, indent=1, sort_keys=True).encode("utf-8")


def save_local_manifest(manifest):
    os.makedirs(LOCAL_STATE_DIR, exist_ok=True)
    with open(LOCAL_MANIFEST, "wb") as fh:
        fh.write(build_manifest_bytes(manifest))


def write_log(uploads, deletes, elapsed):
    os.makedirs(LOCAL_STATE_DIR, exist_ok=True)
    rev, dirty = git_summary()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOCAL_LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp}  git {rev}{'+dirty' if dirty else ''}  "
                 f"+{len(uploads)} -{len(deletes)}  {elapsed:.0f}s\n")
        for r in uploads:
            fh.write(f"    + {r}\n")
        for r in deletes:
            fh.write(f"    - {r}\n")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\nInterrupted. Files already uploaded are live; re-run to continue.")
        sys.exit(130)
