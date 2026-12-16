#!/usr/bin/env python3
"""Apply verified VENUS publication additions, overrides, and key figures (stage 2 helper).

Usage: python3 apply_venus_pubs.py proposed_updates.json [--repo PATH]

proposed_updates.json schema:
{
  "add_arxiv_ids": ["2612.02562", ...],
  "overrides": {
    "2612.02562": {"blurb": "..."}
  },
  "figures": {
    "2612.02562": "/abs/path/to/crop.jpg"
  }
}
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from PIL import Image

DEFAULT_REPO = Path.home() / "Documents/GitHub/JWST-VENUS.github.io"


def norm_arxiv(s: str) -> str:
    m = re.search(r"(\d{4}\.\d{4,5})", str(s).strip())
    if not m:
        raise SystemExit(f"invalid arXiv ID: {s!r}")
    return m.group(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proposal")
    ap.add_argument("--repo", default=str(DEFAULT_REPO))
    args = ap.parse_args()

    repo = Path(args.repo).expanduser().resolve()
    prop = json.loads(Path(args.proposal).read_text(encoding="utf-8"))

    add_ids = [norm_arxiv(x) for x in (prop.get("add_arxiv_ids") or [])]
    overrides_in = prop.get("overrides") or {}
    figures_in = prop.get("figures") or {}

    # Validate figures before modifying any repo files
    validated_figs: dict[str, Path] = {}
    for k, src_raw in figures_in.items():
        key = norm_arxiv(k) if re.search(r"\d{4}\.\d{4,5}", k) else k
        src = Path(src_raw).expanduser().resolve()
        if not src.is_file():
            raise SystemExit(f"figure file missing for {key}: {src}")
        with Image.open(src) as im:
            im.verify()
        validated_figs[key] = src

    # Update pubs/extra_papers.json
    extra_path = repo / "pubs/extra_papers.json"
    if extra_path.exists():
        extra = json.loads(extra_path.read_text(encoding="utf-8"))
    else:
        extra = {
            "_readme": "Verified VENUS collaboration papers added automatically (or manually) by arXiv ID, merged with the public ADS library by scripts/update_pubs.py. Deduplicated by arXiv ID and bibcode.",
            "arxiv_ids": [],
        }
    existing_ids = list(extra.get("arxiv_ids") or [])
    seen = set(existing_ids)
    added_count = 0
    for aid in add_ids:
        if aid not in seen:
            existing_ids.append(aid)
            seen.add(aid)
            added_count += 1
    extra["arxiv_ids"] = existing_ids
    extra_path.write_text(json.dumps(extra, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Save figures (convert/ensure RGB JPEG <= 1200px wide)
    fig_dir = repo / "pubs/figures"
    fig_dir.mkdir(parents=True, exist_ok=True)
    fig_count = 0
    for key, src in validated_figs.items():
        dst = fig_dir / f"{key}.jpg"
        with Image.open(src) as im:
            if im.mode in ("RGBA", "P", "LA"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = im.convert("RGB")
            if rgb.width > 1200:
                rgb = rgb.resize((1200, round(rgb.height * 1200 / rgb.width)), Image.LANCZOS)
            rgb.save(dst, "JPEG", quality=85)
        fig_count += 1

    # Merge overrides into pubs/overrides.json
    ov_path = repo / "pubs/overrides.json"
    ov = json.loads(ov_path.read_text(encoding="utf-8")) if ov_path.exists() else {}
    ov_count = 0
    for raw_k, patch in overrides_in.items():
        if not isinstance(patch, dict):
            raise SystemExit(f"override for {raw_k!r} must be an object")
        k = norm_arxiv(raw_k) if re.fullmatch(r"(?:arXiv:)?\d{4}\.\d{4,5}", raw_k.strip()) else raw_k.strip()
        cur = ov.get(k) if isinstance(ov.get(k), dict) else {}
        cur.update(patch)
        ov[k] = cur
        ov_count += 1
    ov_path.write_text(json.dumps(ov, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Regenerate pubs/pubs.json
    upd = repo / "scripts/update_pubs.py"
    subprocess.run([sys.executable, str(upd)], cwd=str(repo), check=True)
    print(f"applied: +{added_count} extra_ids, {ov_count} overrides, {fig_count} figures")
    return 0


if __name__ == "__main__":
    sys.exit(main())
