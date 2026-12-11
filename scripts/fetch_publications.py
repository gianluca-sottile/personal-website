"""Refresh data/publications.json from OpenAlex (works linked to the ORCID iD).

If acquisition fails, keep the previous file untouched. Manual customizations
live in data/publications.overrides.yml. Optional environment variables:
OPENALEX_API_KEY (recommended) and OPENALEX_MAILTO.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
ORCID = "0000-0001-9347-7251"
OPENALEX_URL = "https://api.openalex.org/works"
UA = "personal-website publication refresher (+https://github.com/gianluca-sottile/personal-website)"

TYPE_MAP = {"article": "article", "review": "article", "letter": "article",
            "book-chapter": "chapter", "conference-paper": "proceedings",
            "proceedings-article": "proceedings", "book": "book"}
EXCLUDED_DOI_PREFIXES = ("10.6084/", "10.5281/", "10.32614/", "10.48550/", "10.1101/", "10.2139/", "10.5194/egusphere")
SHRINK_LIMIT = 0.8
TYPE_RANK = {"article": 0, "proceedings": 1, "chapter": 2, "book": 3}
PER_PAGE = 100


def norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


SUBSCRIPT = str.maketrans("0123456789", "\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089")


def clean_title(raw: str) -> str:
    text = re.sub(r"<[^>]+>", "", raw or "")
    text = re.sub(r"\$\$_\{?(\d+)\}?\$\$", lambda m: m.group(1).translate(SUBSCRIPT), text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _safe(url):
    return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None


def _doi(raw: str | None) -> str | None:
    if not raw:
        return None
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", raw).lower()


def _venue(loc: dict, source: dict) -> str:
    kind = source.get("type")
    if kind == "repository":
        return ""
    if kind == "ebook platform":
        return loc.get("raw_source_name") or ""
    return source.get("display_name") or loc.get("raw_source_name") or ""


def normalize(work: dict) -> dict | None:
    pub_type = TYPE_MAP.get(work.get("type") or "")
    doi = _doi(work.get("doi"))
    if pub_type is None or (doi and doi.startswith(EXCLUDED_DOI_PREFIXES)):
        return None
    title = clean_title(work.get("title") or "")
    if not title or title.lower().startswith("moesm"):
        return None
    loc = work.get("primary_location") or {}
    source = loc.get("source") or {}
    oa = work.get("open_access") or {}
    ident = doi or "oa-" + norm_title(title).replace(" ", "-")[:60]
    return {
        "id": ident,
        "doi": doi,
        "title": title,
        "authors": [a["author"].get("display_name") for a in work.get("authorships") or []
                    if a.get("author") and a["author"].get("display_name")],
        "venue": _venue(loc, source),
        "year": work.get("publication_year"),
        "type": pub_type,
        "url": f"https://doi.org/{doi}" if doi else (_safe(loc.get("landing_page_url")) or ""),
        "oa_url": _safe(oa.get("oa_url")),
        "citations": work.get("cited_by_count"),
        "topic": (work.get("primary_topic") or {}).get("display_name", ""),
        "themes": [],
        "selected": False,
        "links": [],
    }


def _better(a: dict, b: dict) -> dict:
    """Pick the record to keep among duplicates: DOI first, then type, then citations."""
    key = lambda p: (p["doi"] is None, TYPE_RANK.get(p["type"], 9), -(p["citations"] or 0))
    return a if key(a) <= key(b) else b


def dedupe(items: list[dict]) -> list[dict]:
    """Merge by DOI first; merge by title only when one record has no DOI."""
    by_doi: dict[str, dict] = {}
    no_doi: list[dict] = []
    for p in items:
        if p["doi"]:
            by_doi[p["doi"]] = _better(by_doi[p["doi"]], p) if p["doi"] in by_doi else p
        else:
            no_doi.append(p)
    titles = {norm_title(p["title"]) for p in by_doi.values()}
    kept: dict[str, dict] = {}
    for p in no_doi:
        k = norm_title(p["title"])
        if k in titles:
            continue
        kept[k] = _better(kept[k], p) if k in kept else p
    return list(by_doi.values()) + list(kept.values())


def suggest_themes(p: dict, themes_cfg: list[dict]) -> list[str]:
    hay = f"{p['title']} {p.get('topic', '')}".lower()
    return [t["id"] for t in themes_cfg if any(k.lower() in hay for k in t.get("openalex_keywords", []))]


def process(works: list[dict], overrides: dict, themes_cfg: list[dict]) -> list[dict]:
    excl = [re.compile(x, re.I) for x in overrides.get("exclude_titles") or []]
    items = dedupe([p for p in (normalize(w) for w in works) if p and not any(r.search(p["title"]) for r in excl)])
    hide = {str(x).lower() for x in overrides.get("hide") or []}
    selected = {str(x).lower() for x in overrides.get("selected") or []}
    themes = {str(k).lower(): v for k, v in (overrides.get("themes") or {}).items()}
    links = {str(k).lower(): v for k, v in (overrides.get("links") or {}).items()}
    out = []
    for p in items:
        if p["id"] in hide:
            continue
        p["themes"] = themes.get(p["id"], suggest_themes(p, themes_cfg))
        p["selected"] = p["id"] in selected
        p["links"] = links.get(p["id"], [])
        out.append(p)
    for extra in overrides.get("extra") or []:
        rec = {"doi": None, "authors": [], "venue": "", "url": "", "oa_url": None, "citations": None,
               "topic": "", "themes": [], "links": [], **extra}
        rec["selected"] = str(rec["id"]).lower() in selected
        out.append(rec)
    out.sort(key=lambda p: (-(p.get("year") or 0), p["title"].lower()))
    return out


def fetch_openalex(orcid: str, session: requests.Session, retries: int = 3) -> list[dict]:
    """Retrieve all matching works using ordinary page-based pagination."""
    if retries < 1:
        raise ValueError("retries must be at least 1")

    works: list[dict] = []
    seen: set[str] = set()
    page = 1
    total = None
    mailto = os.environ.get("OPENALEX_MAILTO", "").strip()
    api_key = os.environ.get("OPENALEX_API_KEY", "").strip()
    # Use the authorization header so the key is not included in URLs/logs.
    if api_key:
        session.headers["Authorization"] = f"Bearer {api_key}"

    while True:
        params = {
            "filter": f"authorships.author.orcid:{orcid}",
            "per_page": PER_PAGE,
            "page": page,
            "sort": "publication_date:desc",
        }
        if mailto:
            params["mailto"] = mailto

        for attempt in range(retries):
            try:
                r = session.get(OPENALEX_URL, params=params, timeout=20)
                r.raise_for_status()
                data = r.json()
                break
            except (requests.RequestException, ValueError) as exc:
                response = getattr(exc, "response", None)
                status = response.status_code if response is not None else None
                if status in (400, 401, 403, 404) or attempt == retries - 1:
                    raise
                delay = 2 ** attempt
                if response is not None:
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        delay = max(delay, min(int(retry_after), 60))
                time.sleep(delay)

        if not isinstance(data, dict):
            raise ValueError("Invalid OpenAlex response")
        meta = data.get("meta")
        results = data.get("results")
        if not isinstance(meta, dict) or not isinstance(results, list):
            raise ValueError("OpenAlex response lacks meta or results")
        count = meta.get("count")
        if type(count) is not int or count < 0:
            raise ValueError("Invalid OpenAlex result count")
        if total is None:
            total = count
            if total > 10000:
                raise ValueError("More than 10000 results: cursor pagination required")
        elif count != total:
            raise ValueError("OpenAlex result count changed during pagination")

        for work in results:
            if not isinstance(work, dict) or not isinstance(work.get("id"), str) or not work["id"]:
                raise ValueError("Invalid OpenAlex work record")
            if work["id"] in seen:
                raise ValueError("Duplicate OpenAlex work across results; incomplete pagination possible")
            seen.add(work["id"])
        works.extend(results)
        if len(works) > total:
            raise ValueError("OpenAlex returned more records than expected")
        if len(works) == total:
            return works
        if not results or len(results) != PER_PAGE:
            raise ValueError("Incomplete OpenAlex response")
        page += 1


def write_if_changed(path: Path, items: list[dict], *, strict: bool = False) -> bool:
    payload = {"updated": dt.date.today().isoformat(), "source": f"OpenAlex (ORCID {ORCID})", "items": items}
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("items") == items:
            return False
        if len(items) < SHRINK_LIMIT * len(old.get("items", [])):
            message = f"list would shrink from {len(old['items'])} to {len(items)} items; keeping the previous file"
            if strict:
                raise ValueError(message)
            print(f"WARNING: {message}", file=sys.stderr)
            return False

    # Write in the same directory, then replace atomically.
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        tmp_path.chmod(mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "data" / "publications.json"))
    ap.add_argument("--overrides", default=str(ROOT / "data" / "publications.overrides.yml"))
    ap.add_argument("--profile", default=str(ROOT / "data" / "profile.yml"))
    ap.add_argument("--from-file", help="use a saved OpenAlex response instead of the API")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--strict", action="store_true", help="return a nonzero exit code when refresh is blocked")
    args = ap.parse_args(argv)
    if args.retries < 1:
        ap.error("--retries must be at least 1")

    ov_path = Path(args.overrides)
    overrides = (yaml.safe_load(ov_path.read_text(encoding="utf-8")) or {}) if ov_path.exists() else {}
    profile = yaml.safe_load(Path(args.profile).read_text(encoding="utf-8")) or {}
    themes_cfg = profile.get("research_themes", [])

    if args.from_file:
        works = json.loads(Path(args.from_file).read_text(encoding="utf-8"))["results"]
    else:
        try:
            with requests.Session() as session:
                session.headers["User-Agent"] = UA
                works = fetch_openalex(ORCID, session, args.retries)
        except (requests.RequestException, ValueError) as exc:
            print(f"WARNING: OpenAlex refresh failed ({exc}); keeping previous publications.json", file=sys.stderr)
            return 1 if args.strict else 0
    if not works:
        print("WARNING: no works returned; keeping previous publications.json", file=sys.stderr)
        return 1 if args.strict else 0
    items = process(works, overrides, themes_cfg)
    if not items:
        print("WARNING: no publications after processing; keeping previous publications.json", file=sys.stderr)
        return 1 if args.strict else 0
    try:
        changed = write_if_changed(Path(args.out), items, strict=args.strict)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{len(items)} publications ({'updated' if changed else 'unchanged'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
