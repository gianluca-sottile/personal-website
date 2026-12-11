"""Refresh CRAN and GitHub metadata without exposing GitHub credentials.

Failed lookups retain previous values. Use --strict to reject partial refreshes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
CRANDB = "https://crandb.r-pkg.org/{pkg}"
CRANLOGS = "https://cranlogs.r-pkg.org/downloads/total/last-month/{pkg}"
GITHUB = "https://api.github.com/repos/{repo}"
EMPTY = {"cran_version": None, "cran_published": None,
         "downloads_last_month": None, "gh_stars": None, "gh_url": None}


def session(github: bool = False) -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "personal-website software refresher"
    if github:
        s.headers["Accept"] = "application/vnd.github+json"
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            s.headers["Authorization"] = f"Bearer {token}"
    return s


def _get(s: requests.Session, url: str, retries: int = 3):
    for attempt in range(retries):
        try:
            r = s.get(url, timeout=20)
            r.raise_for_status()
            return r.json()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in (429, 500, 502, 503, 504):
                return None
            if status == 429:
                # Do not retry immediately when the service requests a cooldown.
                return None
        except (requests.RequestException, ValueError):
            pass
        if attempt + 1 < retries:
            time.sleep(2 ** attempt)
    return None


def _date(value):
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            pass
    return None


def _count(value):
    return type(value) is int and value >= 0


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def collect(packages: list[dict], old: dict, s: requests.Session,
            github_session: requests.Session | None = None,
            failures: list[str] | None = None) -> dict:
    # The CRAN session is deliberately unauthenticated. The optional GitHub
    # session is used only for the fixed GitHub API endpoint.
    gh_session = github_session if github_session is not None else s
    failures = failures if failures is not None else []
    meta = {}

    def warn(pkg, source):
        msg = f"{pkg}: {source} unavailable or invalid; keeping previous values"
        failures.append(msg)
        print(f"WARNING: {msg}", file=sys.stderr)

    for p in packages:
        ident = p["id"]
        cur = {**EMPTY, **old.get(ident, {})}
        if p.get("cran"):
            info = _get(s, CRANDB.format(pkg=p["cran"]))
            if isinstance(info, dict) and _text(info.get("Version")):
                cur["cran_version"] = info["Version"]
                published = _date(info.get("Date/Publication"))
                if published is not None:
                    cur["cran_published"] = published
                else:
                    warn(ident, "CRAN publication date")
            else:
                warn(ident, "CRANDB")

            logs = _get(s, CRANLOGS.format(pkg=p["cran"]))
            record = next((x for x in logs if isinstance(x, dict)
                           and x.get("package") == p["cran"]), None) if isinstance(logs, list) else None
            if record is not None and _count(record.get("downloads")):
                cur["downloads_last_month"] = record["downloads"]
            else:
                warn(ident, "CRAN Logs")
        else:
            # A package without a CRAN entry has no CRAN metadata.
            for key in ("cran_version", "cran_published", "downloads_last_month"):
                cur[key] = None

        gh = _get(gh_session, GITHUB.format(repo=p["repo"]))
        if isinstance(gh, dict):
            stars = gh.get("stargazers_count")
            url = gh.get("html_url")
            if _count(stars):
                cur["gh_stars"] = stars
            else:
                warn(ident, "GitHub stars")
            if _text(url) and url.startswith("https://github.com/"):
                cur["gh_url"] = url
            else:
                warn(ident, "GitHub URL")
        else:
            warn(ident, "GitHub API")
        meta[ident] = cur
    return meta


def write_atomic(path: Path, meta: dict) -> None:
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(meta, f, indent=1)
            f.write("\n")
        if path.exists():
            tmp.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--packages", default=str(ROOT / "data" / "software.yml"))
    ap.add_argument("--out", default=str(ROOT / "data" / "software.json"))
    ap.add_argument("--strict", action="store_true", help="keep previous file and fail on incomplete refresh")
    args = ap.parse_args(argv)
    packages = yaml.safe_load(Path(args.packages).read_text(encoding="utf-8"))
    if not isinstance(packages, list) or not packages:
        print("ERROR: empty or invalid software configuration; keeping previous file", file=sys.stderr)
        return 1
    ids = set()
    for p in packages:
        if (not isinstance(p, dict) or not _text(p.get("id"))
                or not _text(p.get("repo")) or p["id"] in ids):
            print("ERROR: invalid or duplicate software entry", file=sys.stderr)
            return 1
        ids.add(p["id"])
    out = Path(args.out)
    old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    failures = []
    with session() as public, session(github=True) as github:
        meta = collect(packages, old, public, github, failures)
    if failures and args.strict:
        print(f"ERROR: {len(failures)} lookup warnings; keeping previous software.json", file=sys.stderr)
        return 1
    changed = meta != old
    if changed:
        write_atomic(out, meta)
    print(f"{len(meta)} packages ({'updated' if changed else 'unchanged'})"
          + (f"; {len(failures)} lookup warnings" if failures else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
