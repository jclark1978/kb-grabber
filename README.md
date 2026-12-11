# kb-grabber

An AI-readable mirror of the [Fortinet Community Knowledge Base](https://community.fortinet.com/knowledge-base). There is one Markdown file per article, organized by product, and it updates every Monday.

## Layout

```
manifest.json                 # every KB category: name, listed vs mirrored count, index path
kb/<category>/index.json      # that category's articles: id, title, url, file, lastmod
kb/<category>/<id>-<slug>.md  # the article: YAML frontmatter + Markdown body
state.json                    # sync bookkeeping (url -> lastmod); not for agents
```

Example: `kb/fortinac-28/index.json` lists every FortiNAC article.

## How agents should use it

1. Read `manifest.json` to find the product category.
2. Read that category's `index.json` and pick articles by title.
3. Read only the `.md` files you need.

Each article's frontmatter has `title`, `product`, `url`, `published`, `lastmod` and `breadcrumbs`. If the article has screenshots, it also has `images`. Technical Tips keep their `## Description`, `## Scope` and `## Solution` sections.

## Running it

```bash
pip install -r requirements.txt
python kb_grabber.py --dry-run                 # see what would be fetched
python kb_grabber.py --category fortinac-28    # one product
python kb_grabber.py --max 2000                # capped run
python kb_grabber.py                           # full incremental sync
```

The grabber reads `sitemap-topics-*.xml` and refetches only the articles whose `lastmod` has changed. It sends 1 request per second by default (`--delay`). If it hits repeated 403s from CloudFront, it stops and saves its progress.

## Notes

- Source: the public pages on community.fortinet.com. Forum threads (`/support-forum-92`) and blogs are left out.
- Videos and screenshots are kept as links only.
- The first full pull is about 24,600 articles, which takes about 7 hours at 1 request per second. That's longer than one GitHub Actions job can run, so either run it locally or trigger the workflow a few times with `max=4000`.
