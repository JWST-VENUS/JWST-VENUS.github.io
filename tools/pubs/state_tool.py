#!/usr/bin/env python3
"""Record VENUS publication screening decisions in state.json.

Usage:
  python3 state_tool.py judge <arxiv_or_bibcode> include|exclude "<reason>"
  python3 state_tool.py defer <arxiv_or_bibcode> "<reason>"
  python3 state_tool.py show
Options:
  --state PATH  (default ~/.local/share/venus_pubs/state.json)
"""

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

DEFAULT = Path.home() / ".local/share/venus_pubs/state.json"


def norm_key(s: str) -> str:
    s = s.strip()
    m = re.match(r"^(?:arXiv:)?(\d{4}\.\d{4,5})$", s)
    return m.group(1) if m else s


def load(p: Path) -> dict:
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"last_run": None, "judged": {}, "pending": {}, "deferred": {}}


def save(p: Path, s: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(s, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def main() -> int:
    argv = sys.argv[1:]
    p = DEFAULT
    if "--state" in argv:
        i = argv.index("--state")
        p = Path(argv[i + 1]).expanduser().resolve()
        argv = argv[:i] + argv[i + 2:]

    cmd = argv[0] if argv else "show"
    s = load(p)
    today = dt.date.today().isoformat()

    if cmd == "judge":
        key, decision, reason = norm_key(argv[1]), argv[2], argv[3]
        if decision not in ("include", "exclude"):
            raise SystemExit("decision must be include or exclude")
        s.setdefault("judged", {})[key] = {"decision": decision, "reason": reason, "date": today}
        s.get("pending", {}).pop(key, None)
        s.get("deferred", {}).pop(key, None)
    elif cmd == "defer":
        key, reason = norm_key(argv[1]), argv[2]
        prev = s.get("pending", {}).get(key) or s.get("deferred", {}).get(key) or {}
        s.setdefault("deferred", {})[key] = {
            "title": prev.get("title", ""),
            "reason": reason,
            "first_seen": prev.get("first_seen", today),
            "last_notified": today,
        }
        s.get("pending", {}).pop(key, None)
    elif cmd == "show":
        print(f"last_run {s.get('last_run')}  last_status {s.get('last_status', {})}")
        print(
            f"judged {len(s.get('judged', {}))}  "
            f"pending {len(s.get('pending', {}))}  "
            f"deferred {len(s.get('deferred', {}))}"
        )
        for k, v in s.get("pending", {}).items():
            print("pending", k, v.get("first_seen"), v.get("title", "")[:80])
        for k, v in s.get("deferred", {}).items():
            print("deferred", k, v.get("first_seen"), v.get("reason", "")[:80])
        return 0
    else:
        raise SystemExit(__doc__)

    save(p, s)
    print("ok", cmd, argv[1:3])
    return 0


if __name__ == "__main__":
    sys.exit(main())
