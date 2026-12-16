#!/usr/bin/env python3
"""Stage 1 for the JWST-VENUS publications autopilot (deterministic, no LLM).

Detects candidate VENUS papers via:
  1. ADS search (title:"VENUS", abs:"VENUS", full:"GO 6882"/"GO 12581")
  2. arXiv API search (ti:"VENUS", abs:"VENUS" + JWST/NIRCam/NIRSpec)
Drops entries already in pubs/pubs.json or state.json (`judged` / `deferred`),
and audits existing cards in pubs/pubs.json for missing figures or missing
custom blurbs in pubs/overrides.json.
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HOME = Path.home()
DEFAULT_REPO = HOME / "Documents/GitHub/JWST-VENUS.github.io"
DEFAULT_STATE = HOME / ".local/share/venus_pubs/state.json"
ADS_API = "https://api.adsabs.harvard.edu/v1"
ADS_BOOTSTRAP = "https://ui.adsabs.harvard.edu/v1/accounts/bootstrap"
UA = {"User-Agent": "JWST-VENUS-website-updater (jwst-venus.github.io)"}
ARXIV_NS = {"a": "http://www.w3.org/2005/Atom"}
LOOKBACK_DAYS = 45
DEFAULT_SINCE = "2025-07"


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] [sweep] {msg}", flush=True)


def write_json_atomic(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"last_run": None, "judged": {}, "pending": {}, "deferred": {}}


def take_lock(lock: Path) -> bool:
    if lock.exists():
        try:
            pid = int(lock.read_text().strip() or 0)
            os.kill(pid, 0)
            return False
        except (ValueError, ProcessLookupError):
            log(f"removing stale lock {lock}")
        except PermissionError:
            return False
    lock.write_text(str(os.getpid()))
    return True


def http_get(url: str, headers: dict | None = None, timeout: int = 60, retries: int = 4) -> bytes:
    hdrs = {**UA, **(headers or {})}
    for k in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and k < retries - 1:
                wait = 15 * (k + 1)
                log(f"  ! HTTP {e.code} for {url[:80]}; sleeping {wait}s")
                time.sleep(wait)
                continue
            raise
        except Exception as e:
            if k < retries - 1:
                wait = 10 * (k + 1)
                log(f"  ! {e} for {url[:80]}; sleeping {wait}s")
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"failed to fetch {url}")


def get_ads_token() -> str:
    tok = os.environ.get("ADS_API_TOKEN", "").strip()
    if tok:
        return tok
    return json.loads(http_get(ADS_BOOTSTRAP))["access_token"]


def arxiv_id_of(doc: dict) -> str | None:
    for ident in doc.get("identifier") or []:
        m = re.match(r"^arXiv:(\d{4}\.\d{4,5})$", str(ident))
        if m:
            return m.group(1)
    m = re.match(r"^arXiv:(\d{4}\.\d{4,5})$", str(doc.get("bibcode", "")))
    return m.group(1) if m else None


def canonical_key(doc: dict) -> str:
    return doc.get("arxiv") or arxiv_id_of(doc) or doc["bibcode"]


def search_ads(token: str, since_ym: str, until_ym: str, errors: list) -> dict[str, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    pub_range = f"pubdate:[{since_ym} TO {until_ym}] -doctype:proposal -doctype:abstract"
    queries = [
        ("ads_title", f'title:"VENUS" (JWST OR NIRCam OR NIRSpec OR lensing OR lensed) {pub_range}'),
        ("ads_abs", f'abs:"VENUS" (abs:JWST OR abs:NIRCam OR abs:NIRSpec OR abs:lensing OR abs:lensed) {pub_range}'),
        (
            "ads_prog",
            '(full:"GO 6882" OR full:"GO-6882" OR full:"PID 6882" OR full:"PID-6882" '
            'OR full:"program 6882" OR full:"programme 6882" OR full:"GO 12581" '
            f'OR full:"GO-12581" OR full:"PID 12581" OR full:"program 12581") {pub_range}',
        ),
    ]
    hits: dict[str, dict] = {}
    for name, qstr in queries:
        try:
            q = urllib.parse.urlencode({
                "q": qstr,
                "fl": "bibcode,title,author,date,pub,doctype,doi,identifier,abstract",
                "rows": 100,
                "sort": "date desc",
            })
            data = json.loads(http_get(f"{ADS_API}/search/query?{q}", headers=headers))
            docs = data.get("response", {}).get("docs", [])
            log(f"  {name}: {len(docs)} hits")
            for d in docs:
                aid = arxiv_id_of(d)
                key = aid or d["bibcode"]
                rec = hits.setdefault(key, {
                    "key": key,
                    "arxiv": aid,
                    "bibcode": d["bibcode"],
                    "title": " ".join(((d.get("title") or [""])[0]).split()),
                    "authors": d.get("author") or [],
                    "date": (d.get("date") or "")[:10],
                    "pub": d.get("pub"),
                    "doctype": d.get("doctype"),
                    "abstract": (d.get("abstract") or "")[:1000],
                    "routes": [],
                })
                if name not in rec["routes"]:
                    rec["routes"].append(name)
        except Exception as e:
            log(f"  ! {name} failed: {e}")
            errors.append({"stage": name, "error": str(e)[:300]})
        time.sleep(1)
    return hits


def search_arxiv(since_date: str, until_date: str, errors: list) -> dict[str, dict]:
    queries = [
        ("arxiv_title", 'ti:"VENUS" AND cat:astro-ph.*'),
        ("arxiv_abs", 'abs:"VENUS" AND (abs:"JWST" OR abs:"NIRCam" OR abs:"NIRSpec") AND cat:astro-ph.*'),
    ]
    hits: dict[str, dict] = {}
    for idx, (name, qstr) in enumerate(queries):
        if idx > 0:
            time.sleep(4)
        try:
            url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({
                "search_query": qstr,
                "start": 0,
                "max_results": 50,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            })
            xml_bytes = http_get(url)
            root = ET.fromstring(xml_bytes)
            entries = root.findall("a:entry", ARXIV_NS)
            kept = 0
            for en in entries:
                id_txt = (en.findtext("a:id", "", ARXIV_NS) or "").strip()
                m = re.search(r"(\d{4}\.\d{4,5})", id_txt)
                if not m:
                    continue
                aid = m.group(1)
                pub_date = (en.findtext("a:published", "", ARXIV_NS) or "")[:10]
                if pub_date and (pub_date < since_date or pub_date > until_date):
                    continue
                kept += 1
                title = " ".join((en.findtext("a:title", "", ARXIV_NS) or "").split())
                abstract = " ".join((en.findtext("a:summary", "", ARXIV_NS) or "").split())
                authors = [
                    " ".join((au.findtext("a:name", "", ARXIV_NS) or "").split())
                    for au in en.findall("a:author", ARXIV_NS)
                ]
                rec = hits.setdefault(aid, {
                    "key": aid,
                    "arxiv": aid,
                    "bibcode": f"arXiv:{aid}",
                    "title": title,
                    "authors": [a for a in authors if a],
                    "date": pub_date,
                    "pub": "arXiv e-prints",
                    "doctype": "eprint",
                    "abstract": abstract[:1000],
                    "routes": [],
                })
                if name not in rec["routes"]:
                    rec["routes"].append(name)
            log(f"  {name}: {len(entries)} entries, {kept} in window")
        except Exception as e:
            log(f"  ! {name} failed: {e}")
            errors.append({"stage": name, "error": str(e)[:300]})
    return hits


def audit_existing(repo: Path) -> list[dict]:
    pubs_path = repo / "pubs/pubs.json"
    ov_path = repo / "pubs/overrides.json"
    pubs = json.loads(pubs_path.read_text(encoding="utf-8")).get("publications", [])
    overrides = json.loads(ov_path.read_text(encoding="utf-8")) if ov_path.exists() else {}
    findings = []
    for p in pubs:
        if p.get("doctype") == "proposal":
            continue
        aid = p.get("arxiv")
        bib = p.get("bibcode")
        ov = overrides.get(bib) or (overrides.get(aid) if aid else None) or {}
        if ov.get("hide"):
            continue
        fig_exists = bool(p.get("figure")) or bool(ov.get("figure")) or (
            bool(aid) and (repo / "pubs/figures" / f"{aid}.jpg").is_file()
        )
        if not fig_exists:
            findings.append({
                "kind": "missing_figure",
                "key": aid or bib,
                "arxiv": aid,
                "bibcode": bib,
                "title": p.get("title", ""),
            })
        if not ov.get("blurb"):
            findings.append({
                "kind": "missing_blurb",
                "key": aid or bib,
                "arxiv": aid,
                "bibcode": bib,
                "title": p.get("title", ""),
            })
    return findings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="Override start month YYYY-MM (backfill)")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--repo", default=str(DEFAULT_REPO))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    state_path = Path(args.state).expanduser().resolve()
    out_dir = state_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = Path(args.repo).expanduser().resolve()

    lock = out_dir / "sweep.lock"
    if not take_lock(lock):
        log(f"another sweep holds {lock}; exiting")
        return 0

    try:
        state = load_state(state_path)
        today = dt.date.today()
        until_date = today.isoformat()
        until_ym = (today + dt.timedelta(days=32)).strftime("%Y-%m")

        if args.since:
            if not re.fullmatch(r"\d{4}-\d{2}", args.since):
                raise SystemExit(f"invalid --since format (expected YYYY-MM): {args.since}")
            since_ym = args.since
            since_date = f"{since_ym}-01"
        elif state.get("last_run"):
            base = dt.date.fromisoformat(state["last_run"]) - dt.timedelta(days=LOOKBACK_DAYS)
            since_ym = base.strftime("%Y-%m")
            since_date = base.isoformat()
        else:
            since_ym = DEFAULT_SINCE
            since_date = f"{since_ym}-01"

        log(f"window {since_date} .. {until_date} (ADS pubdate {since_ym} .. {until_ym})")

        pubs_data = json.loads((repo / "pubs/pubs.json").read_text(encoding="utf-8")).get("publications", [])
        extra_path = repo / "pubs/extra_papers.json"
        extra_ids = set(json.loads(extra_path.read_text(encoding="utf-8")).get("arxiv_ids") or []) if extra_path.exists() else set()
        listed_keys = set(extra_ids)
        for p in pubs_data:
            listed_keys.add(p["bibcode"])
            if p.get("arxiv"):
                listed_keys.add(p["arxiv"])

        judged = state.get("judged", {})
        deferred = state.get("deferred", {})
        pending = state.get("pending", {})

        errors: list[dict] = []
        ads_hits: dict[str, dict] = {}
        try:
            token = get_ads_token()
            ads_hits = search_ads(token, since_ym, until_ym, errors)
        except Exception as e:
            log(f"! ADS token/search error: {e}")
            errors.append({"stage": "ads_auth", "error": str(e)[:300]})

        arxiv_hits = search_arxiv(since_date, until_date, errors)

        merged_hits: dict[str, dict] = {}
        for src_hits in (ads_hits, arxiv_hits):
            for k, rec in src_hits.items():
                if k not in merged_hits:
                    merged_hits[k] = rec
                else:
                    ex = merged_hits[k]
                    for r in rec["routes"]:
                        if r not in ex["routes"]:
                            ex["routes"].append(r)
                    if ex.get("doctype") == "eprint" and rec.get("doctype") != "eprint":
                        rec["routes"] = ex["routes"]
                        merged_hits[k] = rec

        new_candidates = []
        deferred_existing = []
        for k, rec in sorted(merged_hits.items(), key=lambda kv: kv[1].get("date", ""), reverse=True):
            if k in listed_keys or rec.get("bibcode") in listed_keys:
                continue
            if k in judged or rec.get("bibcode") in judged:
                continue
            if k in deferred or rec.get("bibcode") in deferred:
                deferred_existing.append(rec)
                continue
            rec["first_seen"] = pending.get(k, {}).get("first_seen", until_date)
            new_candidates.append(rec)

        new_keys = {c["key"] for c in new_candidates}
        carried_over = [
            {"key": k, **v}
            for k, v in pending.items()
            if k not in new_keys and k not in listed_keys and k not in judged and k not in deferred
        ]

        findings = audit_existing(repo)

        out = {
            "generated": dt.datetime.now().isoformat(timespec="seconds"),
            "window": [since_date, until_date],
            "new_candidates": new_candidates,
            "carried_over": carried_over,
            "deferred_existing": deferred_existing,
            "audit": findings,
            "errors": errors,
        }
        write_json_atomic(out_dir / "candidates_latest.json", out)
        write_json_atomic(out_dir / f"candidates_{until_date}.json", out)
        log(
            f"done: new={len(new_candidates)} carried={len(carried_over)} "
            f"deferred={len(deferred_existing)} audit={len(findings)} errors={len(errors)}"
        )

        if not args.dry_run:
            disk = load_state(state_path)
            if not errors:
                disk["last_run"] = max(disk.get("last_run") or until_date, until_date)
            fresh_judged = disk.get("judged", {})
            fresh_deferred = disk.get("deferred", {})
            disk["pending"] = {
                c["key"]: {
                    "title": c["title"],
                    "first_seen": c["first_seen"],
                    "date": c.get("date", ""),
                    "arxiv": c.get("arxiv"),
                    "bibcode": c.get("bibcode"),
                }
                for c in new_candidates
                if c["key"] not in fresh_judged and c["key"] not in fresh_deferred
            }
            for c in carried_over:
                k = c["key"]
                if k not in fresh_judged and k not in fresh_deferred and k not in disk["pending"]:
                    disk["pending"][k] = {k2: v2 for k2, v2 in c.items() if k2 != "key"}
            disk["last_status"] = {
                "time": out["generated"],
                "window": out["window"],
                "new": len(new_candidates),
                "carried": len(carried_over),
                "deferred": len(deferred_existing),
                "audit": len(findings),
                "errors": len(errors),
            }
            write_json_atomic(state_path, disk)

        return 0
    finally:
        if lock.exists() and lock.read_text().strip() == str(os.getpid()):
            lock.unlink()


if __name__ == "__main__":
    sys.exit(main())
