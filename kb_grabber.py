#!/usr/bin/env python3
"""kb-grabber: mirror the Fortinet Community Knowledge Base as AI-readable Markdown.

How it works
  1. Read /knowledge-base to learn which categories are KB product categories.
  2. Read the topic sitemaps (sitemap-topics-N.xml) for every article URL + lastmod.
  3. Keep only URLs in KB categories. Skip ones whose lastmod matches state.json.
  4. Fetch each article, pull metadata from JSON-LD and the body from the post
     content, convert to Markdown, write kb/<category>/<id>-<slug>.md.
  5. Rebuild per-category index.json files and a top-level manifest.json.

Polite by default: 1 request/second, backoff on 429/5xx, stops on repeated 403s
(CloudFront WAF) so a blocked run doesn't hammer the site.

Usage
  python kb_grabber.py                      # incremental sync, all KB categories
  python kb_grabber.py --max 2000           # cap articles fetched this run (backfill in chunks)
  python kb_grabber.py --category fortinac-28 --category fortigate-3
  python kb_grabber.py --dry-run            # show what would be fetched
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as to_md

BASE = "https://community.fortinet.com"
KB_INDEX = f"{BASE}/knowledge-base"
SITEMAP_INDEX = f"{BASE}/sitemap.xml"
USER_AGENT = "kb-grabber/1.0 (+https://github.com/jclark1978/kb-grabber)"

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "kb"
STATE_FILE = ROOT / "state.json"
MANIFEST_FILE = ROOT / "manifest.json"

CATEGORY_RE = re.compile(r"^/([a-z0-9-]+-\d+)/?$")
ARTICLE_RE = re.compile(r"^/([a-z0-9-]+-\d+)/([a-z0-9-]+)-(\d+)/?$")
COUNT_RE = re.compile(r"^(.*?)([\d,]+)\s+Articles?$")


class Blocked(Exception):
    """Raised when the WAF keeps returning 403."""


class Fetcher:
    def __init__(self, delay: float, max_403: int = 5):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        self.delay = delay
        self.max_403 = max_403
        self.consecutive_403 = 0
        self._last = 0.0

    def get(self, url: str, tries: int = 4) -> str | None:
        for attempt in range(tries):
            wait = self.delay - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.s.get(url, timeout=30)
            except requests.RequestException as e:
                print(f"  ! network error {e}; retrying", file=sys.stderr)
                time.sleep(2 ** attempt * 5)
                continue
            if r.status_code == 200:
                self.consecutive_403 = 0
                return r.text
            if r.status_code == 404:
                return None
            if r.status_code == 403:
                self.consecutive_403 += 1
                if self.consecutive_403 >= self.max_403:
                    raise Blocked(f"{self.consecutive_403} consecutive 403s; last {url}")
                print(f"  ! 403 on {url}; waiting {60 * (attempt + 1)}s", file=sys.stderr, flush=True)
                time.sleep(60 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                print(f"  ! HTTP {r.status_code} on {url}; backing off", file=sys.stderr, flush=True)
                ra = r.headers.get("Retry-After")
                time.sleep(int(ra) if ra and ra.isdigit() else 2 ** attempt * 10)
                continue
            print(f"  ! HTTP {r.status_code} for {url}", file=sys.stderr)
            return None
        return None


# ---------- discovery ----------

def kb_categories(f: Fetcher) -> dict[str, dict]:
    """Return {slug: {name, listed_count}} for every category on /knowledge-base."""
    html = f.get(KB_INDEX)
    if not html:
        raise SystemExit("Could not load /knowledge-base")
    soup = BeautifulSoup(html, "html.parser")
    cats: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        text = " ".join(a.get_text(" ").split())
        m = COUNT_RE.match(text)
        if not m:
            continue
        path = urlparse(a["href"]).path
        cm = CATEGORY_RE.match(path)
        if not cm:
            continue
        cats[cm.group(1)] = {
            "name": m.group(1).strip(),
            "listed_count": int(m.group(2).replace(",", "")),
        }
    if not cats:
        raise SystemExit("Found no KB categories; page layout may have changed")
    return cats


def sitemap_topics(f: Fetcher) -> list[tuple[str, str]]:
    """Return [(url, lastmod)] from every sitemap-topics-N.xml."""
    idx = f.get(SITEMAP_INDEX) or ""
    maps = [u for u in re.findall(r"<loc>([^<]+)</loc>", idx) if "sitemap-topics" in u]
    out: list[tuple[str, str]] = []
    for sm in maps:
        xml = f.get(sm) or ""
        for block in re.findall(r"<url>(.*?)</url>", xml, re.S):
            loc = re.search(r"<loc>([^<]+)</loc>", block)
            lm = re.search(r"<lastmod>([^<]+)</lastmod>", block)
            if loc:
                out.append((loc.group(1).strip(), lm.group(1).strip() if lm else ""))
    return out


# ---------- parsing ----------

def _jsonld(soup: BeautifulSoup) -> tuple[dict, list[str]]:
    article, crumbs = {}, []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for d in data if isinstance(data, list) else [data]:
            t = d.get("@type")
            if t == "BreadcrumbList":
                items = sorted(d.get("itemListElement", []), key=lambda i: i.get("position", 0))
                crumbs = [i.get("name", "") for i in items]
            elif t in ("NewsArticle", "Article", "TechArticle", "DiscussionForumPosting"):
                article = d
    return article, crumbs


def _body(soup: BeautifulSoup):
    """Find the first post's content container."""
    for sel in (".qa-topic-post-content", ".post__content", "[class*='post__content']"):
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            return el
    # Fallback: smallest block holding both 'Description' and 'Solution'.
    cands = [
        e for e in soup.find_all(["div", "article", "section"])
        if "Description" in e.get_text() and "Solution" in e.get_text()
    ]
    return min(cands, key=lambda e: len(e.get_text())) if cands else None


def _clean_md(md: str) -> str:
    md = re.sub(r"\n{3,}", "\n\n", md)
    md = re.sub(r"[ \t]+\n", "\n", md)
    return md.strip() + "\n"


def parse_article(html: str, url: str) -> dict | None:
    soup = BeautifulSoup(html, "html.parser")
    meta, crumbs = _jsonld(soup)
    body = _body(soup)
    if body is None:
        return None
    for junk in body.select("script, style, button, .translate, [class*='translate']"):
        junk.decompose()
    h1 = soup.find("h1")
    title = meta.get("headline") or (h1.get_text(strip=True) if h1 else "")
    md = to_md(str(body), heading_style="ATX", bullets="-", strip=["span"])
    # Promote the standard KB section labels to headings.
    md = re.sub(r"^\**(Description|Scope|Solution|Related documents?|Related articles?)\**:?\s*$",
                r"## \1", md, flags=re.M | re.I)
    images = [img.get("src") for img in body.find_all("img") if img.get("src")]
    author = meta.get("author") or {}
    return {
        "title": title,
        "url": url,
        "published": meta.get("datePublished", ""),
        "modified": meta.get("dateModified", ""),
        "author": author.get("name", "") if isinstance(author, dict) else "",
        "breadcrumbs": crumbs,
        "images": images,
        "markdown": _clean_md(md),
    }


# ---------- output ----------

def _yaml_str(v: str) -> str:
    return json.dumps(v, ensure_ascii=False)  # JSON strings are valid YAML


def write_article(cat: str, cat_name: str, art_id: str, slug: str, a: dict, lastmod: str) -> Path:
    d = OUT_DIR / cat
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{art_id}-{slug}.md"
    fm = [
        "---",
        f"title: {_yaml_str(a['title'])}",
        f"id: {art_id}",
        f"product: {_yaml_str(cat_name)}",
        f"category: {cat}",
        f"url: {a['url']}",
        f"published: {_yaml_str(a['published'])}",
        f"lastmod: {_yaml_str(lastmod or a['modified'])}",
        f"author: {_yaml_str(a['author'])}",
        f"breadcrumbs: {json.dumps(a['breadcrumbs'], ensure_ascii=False)}",
    ]
    if a["images"]:
        fm.append(f"images: {json.dumps(a['images'])}")
    fm.append("---")
    p.write_text("\n".join(fm) + f"\n\n# {a['title']}\n\n" + a["markdown"], encoding="utf-8")
    return p


def rebuild_indexes(cats: dict[str, dict], state: dict) -> None:
    by_cat: dict[str, list] = {}
    for url, rec in state["articles"].items():
        by_cat.setdefault(rec["category"], []).append(
            {"id": rec["id"], "title": rec["title"], "url": url,
             "file": rec["file"], "lastmod": rec["lastmod"]})
    manifest = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": KB_INDEX, "categories": []}
    for slug, info in sorted(cats.items(), key=lambda kv: kv[1]["name"].lower()):
        items = sorted(by_cat.get(slug, []), key=lambda i: int(i["id"]), reverse=True)
        if items:
            (OUT_DIR / slug).mkdir(parents=True, exist_ok=True)
            (OUT_DIR / slug / "index.json").write_text(
                json.dumps({"category": slug, "name": info["name"], "articles": items},
                           indent=1, ensure_ascii=False), encoding="utf-8")
        manifest["categories"].append({
            "slug": slug, "name": info["name"], "listed_count": info["listed_count"],
            "mirrored_count": len(items), "index": f"kb/{slug}/index.json"})
    MANIFEST_FILE.write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"articles": {}, "failed": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=0, sort_keys=True, ensure_ascii=False),
                          encoding="utf-8")


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--category", action="append", help="limit to category slug(s), e.g. fortinac-28")
    ap.add_argument("--max", type=int, default=0, help="max articles to fetch this run (0 = no cap)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests (default 1.0)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    f = Fetcher(delay=args.delay)
    state = load_state()
    print("Loading KB category list...", flush=True)
    cats = kb_categories(f)
    wanted = set(args.category or cats)
    unknown = wanted - set(cats)
    if unknown:
        print(f"Unknown category: {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    print(f"{len(cats)} KB categories, {sum(c['listed_count'] for c in cats.values())} articles listed")

    print("Reading topic sitemaps (~68k URLs)...", flush=True)
    todo = []
    seen = set()
    for url, lastmod in sitemap_topics(f):
        m = ARTICLE_RE.match(urlparse(url).path)
        if not m or m.group(1) not in wanted:
            continue
        seen.add(url)
        prev = state["articles"].get(url)
        if prev and prev.get("lastmod") == lastmod and (ROOT / prev["file"]).exists():
            continue
        todo.append((url, lastmod, m.group(1), m.group(2), m.group(3)))

    # Newest articles first so a capped run picks up fresh content.
    todo.sort(key=lambda t: int(t[4]), reverse=True)
    if args.max:
        todo = todo[: args.max]
    print(f"{len(seen)} KB articles in sitemaps, {len(todo)} to fetch this run")
    if args.dry_run:
        for t in todo[:50]:
            print("  ", t[0])
        return 0

    done = 0
    try:
        for i, (url, lastmod, cat, slug, art_id) in enumerate(todo, 1):
            html = f.get(url)
            a = parse_article(html, url) if html else None
            if not a:
                state["failed"][url] = lastmod
                print(f"[{i}/{len(todo)}] FAIL {url}")
                continue
            p = write_article(cat, cats[cat]["name"], art_id, slug, a, lastmod)
            state["articles"][url] = {"id": art_id, "category": cat, "title": a["title"],
                                      "lastmod": lastmod, "file": str(p.relative_to(ROOT))}
            state["failed"].pop(url, None)
            done += 1
            if i % 50 == 0:
                print(f"[{i}/{len(todo)}] {cat} {a['title'][:60]}")
                save_state(state)
    except Blocked as e:
        print(f"STOPPED: {e}. Progress saved; rerun later or raise --delay.", file=sys.stderr)
    finally:
        save_state(state)
        rebuild_indexes(cats, state)

    print(f"Fetched {done}; mirrored total {len(state['articles'])}; failed {len(state['failed'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
