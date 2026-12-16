#!/usr/bin/env python3
"""
Update the VENUS publication list from the public ADS library + pubs/extra_papers.json.

- Fetches the JWST-VENUS public ADS library (no token required: falls back to
  the anonymous "bootstrap" token used by the ADS web UI; set ADS_API_TOKEN
  for a more robust authenticated path).
- Merges any extra arXiv IDs listed in pubs/extra_papers.json (fetching their
  ADS records first, falling back to the arXiv API if ADS has not indexed them yet).
- Deduplicates by arXiv ID / bibcode (preferring refereed entries over eprints,
  then ADS library entries) and sorts by date descending.
- Writes pubs/pubs.json (only when content changed, so the GitHub Action
  does not create empty commits).
- For every new paper with an arXiv id, tries to download the first figure
  of the arXiv HTML version into pubs/figures/<arxiv_id>.jpg as a default
  "key figure". Editors can replace any figure/blurb via pubs/overrides.json
  (files already present are never overwritten).

Run from the repository root:  python3 scripts/update_pubs.py
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

LIBRARY_ID = "81Jnu02bT_-A-8TngvUXPA"
API = "https://api.adsabs.harvard.edu/v1"
BOOTSTRAP_URL = "https://ui.adsabs.harvard.edu/v1/accounts/bootstrap"
FIELDS = ("bibcode,title,author,year,pub,volume,page,doi,identifier,"
          "abstract,date,doctype,citation_count")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBS_JSON = os.path.join(REPO_ROOT, "pubs", "pubs.json")
EXTRA_JSON = os.path.join(REPO_ROOT, "pubs", "extra_papers.json")
FIG_DIR = os.path.join(REPO_ROOT, "pubs", "figures")
UA = "JWST-VENUS-website-updater (jwst-venus.github.io)"
ARXIV_NS = {"a": "http://www.w3.org/2005/Atom"}


def http_get(url, headers=None, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.geturl()


def get_token():
    token = os.environ.get("ADS_API_TOKEN", "").strip()
    if token:
        return token
    body, _ = http_get(BOOTSTRAP_URL)
    return json.loads(body)["access_token"]


def fetch_library(token):
    headers = {"Authorization": f"Bearer {token}"}
    body, _ = http_get(f"{API}/biblib/libraries/{LIBRARY_ID}?rows=500", headers)
    lib = json.loads(body)
    bibcodes = lib["documents"]
    query = urllib.parse.urlencode({
        "q": f"docs(library/{LIBRARY_ID})",
        "fl": FIELDS,
        "rows": 500,
        "sort": "date desc",
    })
    body, _ = http_get(f"{API}/search/query?{query}", headers)
    docs = json.loads(body)["response"]["docs"]
    # keep only docs still in the library (search index can lag)
    docs = [d for d in docs if d["bibcode"] in set(bibcodes)]
    for d in docs:
        d["_source"] = "library"
    return lib["metadata"], docs


def load_extra_arxiv_ids():
    if not os.path.exists(EXTRA_JSON):
        return []
    with open(EXTRA_JSON, encoding="utf-8") as f:
        data = json.load(f)
    seen = set()
    out = []
    for raw in data.get("arxiv_ids") or []:
        m = re.search(r"(\d{4}\.\d{4,5})", str(raw))
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append(m.group(1))
    return out


def fetch_extra_from_ads(token, arxiv_ids):
    if not arxiv_ids:
        return []
    headers = {"Authorization": f"Bearer {token}"}
    out = []
    for i in range(0, len(arxiv_ids), 20):
        chunk = arxiv_ids[i:i + 20]
        q_expr = " OR ".join(f'identifier:"arXiv:{aid}"' for aid in chunk)
        query = urllib.parse.urlencode({
            "q": q_expr,
            "fl": FIELDS,
            "rows": 50,
            "sort": "date desc",
        })
        body, _ = http_get(f"{API}/search/query?{query}", headers)
        docs = json.loads(body)["response"]["docs"]
        for d in docs:
            d["_source"] = "extra_ads"
        out.extend(docs)
    return out


def _ads_author_name(name):
    parts = " ".join((name or "").split()).split()
    if len(parts) <= 1:
        return name or ""
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def fetch_extra_from_arxiv(arxiv_ids):
    if not arxiv_ids:
        return []
    out = []
    for i in range(0, len(arxiv_ids), 20):
        chunk = arxiv_ids[i:i + 20]
        url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({
            "id_list": ",".join(chunk),
            "max_results": len(chunk),
        })
        body, _ = http_get(url)
        root = ET.fromstring(body)
        for entry in root.findall("a:entry", ARXIV_NS):
            id_text = (entry.findtext("a:id", "", ARXIV_NS) or "").strip()
            m = re.search(r"(\d{4}\.\d{4,5})", id_text)
            if not m:
                continue
            aid = m.group(1)
            title = " ".join((entry.findtext("a:title", "", ARXIV_NS) or "").split())
            abstract = " ".join((entry.findtext("a:summary", "", ARXIV_NS) or "").split())
            published = (entry.findtext("a:published", "", ARXIV_NS) or "")[:10]
            authors = [
                _ads_author_name(au.findtext("a:name", "", ARXIV_NS))
                for au in entry.findall("a:author", ARXIV_NS)
            ]
            out.append({
                "bibcode": f"arXiv:{aid}",
                "title": [title],
                "author": [a for a in authors if a],
                "year": published[:4] if len(published) >= 4 else None,
                "date": published,
                "pub": "arXiv e-prints",
                "doctype": "eprint",
                "doi": [],
                "identifier": [f"arXiv:{aid}"],
                "citation_count": 0,
                "abstract": abstract,
                "_source": "extra_arxiv",
            })
        if i + 20 < len(arxiv_ids):
            time.sleep(4)
    return out


def arxiv_id_of(doc):
    for ident in doc.get("identifier", []):
        m = re.match(r"^arXiv:(\d{4}\.\d{4,5})$", ident)
        if m:
            return m.group(1)
    m = re.match(r"^arXiv:(\d{4}\.\d{4,5})$", doc.get("bibcode", ""))
    return m.group(1) if m else None


def merge_docs(lib_docs, extra_docs):
    def rank(doc):
        is_refereed = 1 if doc.get("doctype") != "eprint" else 0
        src = doc.get("_source", "")
        src_rank = 2 if src == "library" else (1 if src == "extra_ads" else 0)
        return (is_refereed, src_rank, doc.get("date", "")[:10], doc.get("bibcode", ""))

    by_key = {}
    for d in lib_docs + extra_docs:
        aid = arxiv_id_of(d)
        key = f"arxiv:{aid}" if aid else f"bib:{d['bibcode']}"
        prev = by_key.get(key)
        if prev is None or rank(d) > rank(prev):
            by_key[key] = d

    # Secondary dedup by bibcode in case one entry carried no arXiv identifier
    by_bib = {}
    for d in by_key.values():
        b = d["bibcode"]
        prev = by_bib.get(b)
        if prev is None or rank(d) > rank(prev):
            by_bib[b] = d

    docs = list(by_bib.values())
    docs.sort(key=lambda d: (d.get("date", "")[:10], d.get("bibcode", "")), reverse=True)
    return docs


def fetch_arxiv_first_figure(arxiv_id):
    """Return raw image bytes of the first figure in the arXiv HTML version."""
    html, final_url = http_get(f"https://arxiv.org/html/{arxiv_id}")
    html = html.decode("utf-8", "ignore")
    m = re.search(r"<figure[^>]*>.*?<img[^>]+src=\"([^\"]+)\"", html, re.S)
    if not m:
        m = re.search(r"<img[^>]+src=\"([^\"]+\.(?:png|jpe?g))\"", html)
    if not m:
        return None
    img_url = urllib.parse.urljoin(final_url + "/", m.group(1))
    body, _ = http_get(img_url)
    return body


def save_figure(raw, out_path):
    """Downscale to web size with Pillow when available; otherwise skip."""
    try:
        from io import BytesIO
        from PIL import Image
    except ImportError:
        print("  Pillow not available; skipping figure conversion", file=sys.stderr)
        return False
    img = Image.open(BytesIO(raw))
    if img.mode in ("RGBA", "P", "LA"):
        from PIL import Image as _I
        bg = _I.new("RGB", img.size, (255, 255, 255))
        bg.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    if img.width > 1200:
        img = img.resize((1200, round(img.height * 1200 / img.width)), Image.LANCZOS)
    img.save(out_path, "JPEG", quality=85)
    return True


def build_records(docs):
    records = []
    for d in docs:
        arxiv = arxiv_id_of(d)
        fig_rel = f"pubs/figures/{arxiv}.jpg" if arxiv else None
        records.append({
            "bibcode": d["bibcode"],
            "title": (d.get("title") or [""])[0],
            "authors": d.get("author") or [],
            "year": d.get("year"),
            "date": d.get("date", "")[:10],
            "pub": d.get("pub"),
            "doctype": d.get("doctype"),
            "doi": (d.get("doi") or [None])[0],
            "arxiv": arxiv,
            "citations": d.get("citation_count", 0),
            "abstract": d.get("abstract", ""),
            "figure": fig_rel if os.path.exists(os.path.join(REPO_ROOT, fig_rel or "")) else None,
        })
    return records


def main():
    token = get_token()
    meta, lib_docs = fetch_library(token)
    lib_arxiv = {arxiv_id_of(d) for d in lib_docs if arxiv_id_of(d)}
    extra_ids = [aid for aid in load_extra_arxiv_ids() if aid not in lib_arxiv]
    extra_ads = fetch_extra_from_ads(token, extra_ids)
    found_ads_arxiv = {arxiv_id_of(d) for d in extra_ads if arxiv_id_of(d)}
    missing_ids = [aid for aid in extra_ids if aid not in found_ads_arxiv]
    extra_arxiv = fetch_extra_from_arxiv(missing_ids)
    docs = merge_docs(lib_docs, extra_ads + extra_arxiv)
    print(f"Library '{meta['name']}': {len(lib_docs)} docs + {len(extra_ads)} extra(ADS) + {len(extra_arxiv)} extra(arXiv) -> {len(docs)} merged")

    # download default key figures for papers that do not have one yet
    os.makedirs(FIG_DIR, exist_ok=True)
    for d in docs:
        arxiv = arxiv_id_of(d)
        if not arxiv:
            continue
        out_path = os.path.join(FIG_DIR, f"{arxiv}.jpg")
        if os.path.exists(out_path):
            continue
        try:
            raw = fetch_arxiv_first_figure(arxiv)
            if raw and save_figure(raw, out_path):
                print(f"  figure saved: {out_path}")
            else:
                print(f"  no figure found for arXiv:{arxiv}")
        except Exception as exc:  # keep going: figures are best-effort
            print(f"  figure fetch failed for arXiv:{arxiv}: {exc}", file=sys.stderr)

    payload = {
        "library": {
            "id": LIBRARY_ID,
            "name": meta["name"],
            "url": f"https://ui.adsabs.harvard.edu/public-libraries/{LIBRARY_ID}",
            "date_last_modified": meta.get("date_last_modified"),
        },
        "publications": build_records(docs),
    }
    new_text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    old_text = None
    if os.path.exists(PUBS_JSON):
        with open(PUBS_JSON, encoding="utf-8") as f:
            old_text = f.read()
    if new_text == old_text:
        print("pubs.json unchanged")
        return
    os.makedirs(os.path.dirname(PUBS_JSON), exist_ok=True)
    with open(PUBS_JSON, "w", encoding="utf-8") as f:
        f.write(new_text)
    print(f"pubs.json updated ({len(docs)} publications)")


if __name__ == "__main__":
    main()
