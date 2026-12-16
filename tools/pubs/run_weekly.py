#!/usr/bin/env python3
"""Weekly autopilot for the JWST-VENUS Publications page (stage 1 + stage 2 + push).

Runs from launchd every Monday 08:00 Toronto time:
  1. Ensure local clone is clean and fast-forward pull origin/main.
  2. Run stage 1 (`sweep_venus.py`) to detect candidate VENUS papers and existing card gaps.
  3. If there are new/carried candidates or audit gaps (missing_figure / missing_blurb),
     invoke headless Antigravity CLI (`agy`, default `gemini-4-neon-high`) to verify primary
     sources, run adversarial verification, crop figures, write 1-2 sentence blurbs,
     apply updates via `apply_venus_pubs.py`, and record exclusions/deferrals.
  4. Mechanically validate `git status` and JSON/figure integrity, commit on `main`,
     `git push origin main`, poll GitHub Pages deploy status, record `judge ... include`,
     and send a post-action report e-mail to Seiji.

Rollback:
  Set `VENUS_PUBS_LLM_BACKEND=claude` to use `claude --print` instead of `agy`.
"""

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sweep_venus as sw  # noqa: E402

HOME = Path.home()
DEFAULT_REPO = HOME / "Documents/GitHub/JWST-VENUS.github.io"
DEFAULT_STATE = HOME / ".local/share/venus_pubs/state.json"
MAIL_CONFIG = HOME / ".local/share/aurora_news/config.json"
SKILL_PATH = HOME / ".agents/skills/venus-pubs/SKILL.md"
GH_REPO = "JWST-VENUS/JWST-VENUS.github.io"
EXPECTED_BRANCH = "main"
ALLOWED_EXACT = {"pubs/pubs.json", "pubs/extra_papers.json", "pubs/overrides.json"}
ALLOWED_PREFIX = "pubs/figures/"


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] [autopilot] {msg}", flush=True)


def _backend() -> str:
    b = os.environ.get("VENUS_PUBS_LLM_BACKEND", "agy").strip().lower()
    return b if b in ("agy", "claude") else "agy"


def _locate_bin(name: str, extra: list[str]) -> str:
    for p in extra:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f"{name} binary not found")


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    env.setdefault("TZ", "America/Toronto")
    extra_bins = [
        str(HOME / ".local/bin"),
        str(HOME / ".nvm/versions/node/v24.14.1/bin"),
        "/opt/miniconda3/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    cur = [p for p in (env.get("PATH") or "").split(":") if p]
    merged: list[str] = []
    for p in extra_bins + cur:
        if p and p not in merged:
            merged.append(p)
    env["PATH"] = ":".join(merged)
    return env


def _graph_token(cfg: dict) -> str:
    import msal
    cache_path = Path(cfg["graph_cache"])
    cache = msal.SerializableTokenCache()
    cache.deserialize(cache_path.read_text())
    app = msal.PublicClientApplication(cfg["graph_client_id"], authority=cfg["graph_authority"], token_cache=cache)
    accounts = app.get_accounts()
    acct = next((a for a in accounts if cfg["self_email"].lower() in a.get("username", "").lower()), accounts[0] if accounts else None)
    res = app.acquire_token_silent(cfg["graph_scopes"], account=acct) if acct else None
    if not res or "access_token" not in res:
        raise RuntimeError("silent Graph token failed; refresh it interactively (email_drafter/graph_auth.py)")
    if cache.has_state_changed:
        try:
            tmp = cache_path.with_name(cache_path.name + ".venus_pubs.tmp")
            tmp.write_text(cache.serialize())
            os.replace(tmp, cache_path)
        except Exception as e:
            log(f"  ! could not save refreshed Graph token cache: {e}")
    return res["access_token"]


def send_self_email(subject: str, body: str, out_dir: Path) -> bool:
    try:
        cfg = json.loads(MAIL_CONFIG.read_text())
        tok = _graph_token(cfg)
        payload = json.dumps({
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": cfg["self_email"]}}],
            },
            "saveToSentItems": "false",
        }).encode()
        req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me/sendMail",
            data=payload,
            method="POST",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status != 202:
                raise RuntimeError(f"Graph sendMail HTTP {r.status}")
        log(f"emailed: {subject}")
        (out_dir / "NOTIFY_FAILED").unlink(missing_ok=True)
        return True
    except Exception as e:
        log(f"! email failed: {e}")
        (out_dir / "NOTIFY_FAILED").write_text(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{subject}\t{e}\n")
        (out_dir / "pending_email.txt").write_text(subject + "\n\n" + body)
        return False


def _clean_agy_conversation(agy_bin: str, conv_id: str | None, cwd: Path, env: dict[str, str]) -> None:
    if not conv_id:
        return
    try:
        subprocess.run(
            [agy_bin, "conversations", "clean", "--yes", str(conv_id)],
            capture_output=True,
            text=True,
            timeout=20,
            cwd=str(cwd),
            env=env,
        )
    except Exception:
        pass


def build_prompt(
    *,
    repo: Path,
    state_path: Path,
    cand_path: Path,
    work_dir: Path,
    result_path: Path,
    today_str: str,
) -> str:
    apply_script = HERE / "apply_venus_pubs.py"
    state_tool = HERE / "state_tool.py"
    return f"""You are running the scheduled JWST-VENUS Publications update for {today_str}.

Read and follow the skill instructions at:
  {SKILL_PATH}

Key paths for this run:
- Repository root: {repo} (current branch MUST remain `{EXPECTED_BRANCH}`)
- Team member list: {repo}/team.html
- Current publications: {repo}/pubs/pubs.json
- Current overrides: {repo}/pubs/overrides.json
- Candidates JSON: {cand_path}
- State JSON: {state_path}
- Work directory for PDFs, crops, and proposed_updates.json: {work_dir}
- Required output summary JSON (MUST write at the end): {result_path}
- Helpers:
  - `/opt/miniconda3/bin/python3 {apply_script} <proposed_updates.json> --repo {repo}`
  - `/opt/miniconda3/bin/python3 {state_tool} --state {state_path} ...`

CRITICAL EXECUTION RULES FOR THIS AUTOPILOT RUN:
1. Verify EVERY candidate in `new_candidates` and `carried_over` from primary sources (arXiv abs page, arXiv PDF page 1 + observations/data section; wait 4-5 seconds between arXiv requests; download PDFs into per-paper subdirectories `{work_dir}/<key>/`).
   - Also check `team.html` in `{repo}` for the official VENUS team membership list (PIs Seiji Fujimoto & Dan Coe, Key Architects, SWG Leaders, Advisory Committee, All Team Members).
2. Apply the STRICT inclusion policy:
   - **INCLUDE (`add_arxiv_ids`)**:
     (a) Title starts with `VENUS:` (or clearly represents a core VENUS survey paper), OR
     (b) VENUS JWST data (GO 6882 or Cycle 5 GO 12581) is the primary / main dataset of the paper AND at least one VENUS team member from `team.html` is a coauthor.
   - **DEFER (`state_tool.py --state {state_path} defer <key> "<reason>"`)**:
     External-team papers that use public VENUS data (GO 6882 / 12581) as a main dataset without any VENUS team coauthor, or borderline papers where VENUS is only one of several datasets alongside other surveys and primacy is unclear. Do NOT add these to `extra_papers.json` and do NOT permanently exclude them.
   - **EXCLUDE (`state_tool.py --state {state_path} judge <key> exclude "<reason>"`)**:
     Papers that only cite/mention VENUS, papers primarily from another survey (e.g. GLIMPSE-D, NEXUS, UNCOVER) that only briefly compare to or mention VENUS, AAS meeting abstracts, observing proposals, or unrelated topics.
3. For every candidate you decide to INCLUDE, perform an independent adversarial double-check of title, author list, VENUS dataset primacy, and VENUS member coauthorship before applying.
4. Handle `audit` items in `{cand_path}` (`missing_figure` and `missing_blurb` on existing publications):
   - For each `missing_blurb`: read the arXiv abstract (and PDF intro/conclusions if helpful) and write a crisp, factual 1-2 sentence plain-text summary (25-55 words, strictly grounded in abstract facts/numbers, keep hedges, NO em-dash `—`, avoid AI-tell words, do NOT start with `"This paper"` or `"We"`). Key it by arXiv ID in `"overrides"` (or bibcode if no arXiv ID).
   - For each `missing_figure` AND every newly included paper: check if `{repo}/pubs/figures/<arxiv>.jpg` already exists; if NOT, download the PDF with `curl -sL`, extract a clean representative figure (typically Fig 1, or another from Figs 1-4 if Fig 1 is a table/flowchart) at 200 dpi via PyMuPDF (`fitz`), crop tightly WITHOUT caption/body text/headers while keeping axes/colorbars, save as RGB JPEG (width <= 1200 px, quality 85) inside `{work_dir}/<key>/crop.jpg`, and **ALWAYS inspect the saved JPEG with `read_file`** to verify there is no caption bleed or cut-off label. Map `<arxiv_id>: "<abs_path>"` in `"figures"`.
   - Also write 1-2 sentence custom blurbs in `"overrides"` for every newly included paper!
5. Apply changes:
   - Write `{work_dir}/proposed_updates.json` and run `/opt/miniconda3/bin/python3 {apply_script} {work_dir}/proposed_updates.json --repo {repo}` (if `add_arxiv_ids`, `overrides`, or `figures` is non-empty).
   - Run `state_tool.py --state {state_path} judge <key> exclude "<reason>"` for excluded candidates, and `state_tool.py --state {state_path} defer <key> "<reason>"` for deferred candidates.
   - Do NOT run `judge <key> include` yourself — the parent script records `include` only after `git push` succeeds.
6. STRICT PROHIBITIONS:
   - Do NOT run `git add`, `git commit`, or `git push`.
   - Do NOT send any e-mail.
   - Do NOT touch files outside `pubs/pubs.json`, `pubs/extra_papers.json`, `pubs/overrides.json`, `pubs/figures/`, `{work_dir}`, and `{state_path}`.
7. Finally, write `{result_path}` as valid JSON with this exact schema:
{{
  "added": [
    {{
      "arxiv": "2612.02562",
      "title": "...",
      "authors": "First Author et al.",
      "date": "2026-12-01",
      "figure": "pubs/figures/2612.02562.jpg",
      "blurb": "...",
      "reason": "verification summary (title/data/coauthors)"
    }}
  ],
  "enriched": [
    {{
      "key": "2609.28474",
      "title": "...",
      "added_figure": true,
      "added_blurb": true,
      "reason": "..."
    }}
  ],
  "excluded": [
    {{
      "key": "2612.13863",
      "title": "...",
      "reason": "GLIMPSE-D survey paper; only cites/compares with VENUS"
    }}
  ],
  "deferred": [
    {{
      "key": "...",
      "title": "...",
      "reason": "external team using public VENUS data without VENUS coauthors"
    }}
  ],
  "notes": ["any observations or edge cases"]
}}
"""


def run_agent(prompt: str, *, repo: Path, model: str, timeout: int, log_path: Path) -> str:
    env = _child_env()
    backend = _backend()
    if backend == "claude":
        claude_bin = _locate_bin(
            "claude",
            [str(HOME / ".local/bin/claude"), "/usr/local/bin/claude", "/opt/homebrew/bin/claude"],
        )
        cmd = [
            claude_bin,
            "--print",
            "--dangerously-skip-permissions",
            "--permission-mode", "bypassPermissions",
            "--model", os.environ.get("VENUS_PUBS_CLAUDE_MODEL", "opus"),
            "-p", prompt,
        ]
        log(f"invoking claude fallback (timeout={timeout}s)")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30, cwd=str(repo), env=env)
        log_path.write_text((proc.stdout or "") + "\n--- STDERR ---\n" + (proc.stderr or ""))
        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout or '')[-400:]}")
        return proc.stdout or ""

    agy_bin = _locate_bin(
        "agy",
        [os.environ.get("VENUS_PUBS_AGY_BIN", ""), str(HOME / ".local/bin/agy"), "/usr/local/bin/agy", "/opt/homebrew/bin/agy"],
    )
    settings = json.dumps({"useG1Credits": False, "allowNonWorkspaceAccess": True}, separators=(",", ":"))
    cmd = [
        agy_bin,
        "--model", model,
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--output-format", "stream-json",
        "--print-timeout", f"{max(60, int(timeout))}s",
        "--settings", settings,
        "-p", prompt,
    ]
    log(f"invoking agy model={model} timeout={timeout}s cwd={repo}")
    conv_id: str | None = None
    chunks: list[str] = []
    status = ""
    res_err = ""
    res_text = ""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 60, cwd=str(repo), env=env)
        log_path.write_text((proc.stdout or "") + "\n--- STDERR ---\n" + (proc.stderr or ""))
        for ln in (proc.stdout or "").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not conv_id:
                conv_id = (
                    ev.get("conversation_id")
                    or (ev.get("step_update") or {}).get("conversation_id")
                    or (ev.get("result") or {}).get("conversation_id")
                )
            if ev.get("event") == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "agent_response" and su.get("text_delta"):
                    chunks.append(su["text_delta"])
            elif ev.get("event") == "result":
                r = ev.get("result") or {}
                status = str(r.get("status") or "")
                res_err = str(r.get("error") or "")
                res_text = str(r.get("response") or "")
        out = (res_text or "".join(chunks)).strip()
        if proc.returncode != 0 or status != "SUCCESS":
            err = res_err or (proc.stderr or "").strip()[-400:] or (proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"agy failed (rc={proc.returncode}, status={status or '?'}): {err}")
        log(f"agy finished successfully (conv={conv_id or '-'})")
        return out
    finally:
        _clean_agy_conversation(agy_bin, conv_id, repo, env)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env=_child_env(),
    )


def _parse_porcelain_paths(status_out: str) -> list[str]:
    paths: list[str] = []
    for raw in status_out.splitlines():
        if not raw.strip():
            continue
        p = raw[3:].strip()
        if " -> " in p:
            p = p.split(" -> ", 1)[1].strip()
        if p.startswith('"') and p.endswith('"'):
            p = p[1:-1]
        paths.append(p)
    return paths


def validate_repo_changes(repo: Path, result: dict) -> list[str]:
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != EXPECTED_BRANCH:
        raise RuntimeError(f"unexpected branch {branch!r} (expected {EXPECTED_BRANCH!r})")

    changed = _parse_porcelain_paths(_git(repo, "status", "--porcelain").stdout)
    disallowed = [p for p in changed if p not in ALLOWED_EXACT and not p.startswith(ALLOWED_PREFIX)]
    if disallowed:
        raise RuntimeError(f"disallowed modified paths: {disallowed}")

    pubs_data = json.loads((repo / "pubs/pubs.json").read_text(encoding="utf-8"))
    if (repo / "pubs/extra_papers.json").exists():
        json.loads((repo / "pubs/extra_papers.json").read_text(encoding="utf-8"))
    overrides = json.loads((repo / "pubs/overrides.json").read_text(encoding="utf-8"))

    pubs = pubs_data.get("publications") or []
    listed_arxiv = {p.get("arxiv") for p in pubs if p.get("arxiv")}
    missing_figs = []
    for p in pubs:
        ov = overrides.get(p["bibcode"]) or (overrides.get(p["arxiv"]) if p.get("arxiv") else None) or {}
        fig = ov.get("figure") or p.get("figure")
        if fig and not (repo / fig.lstrip("/")).is_file():
            missing_figs.append(str(fig))
    if missing_figs:
        raise RuntimeError(f"missing figure files referenced in pubs.json/overrides.json: {missing_figs[:10]}")

    added_ids = [str(a.get("arxiv", "")).strip() for a in (result.get("added") or [])]
    missing_in_pubs = [aid for aid in added_ids if aid and aid not in listed_arxiv]
    if missing_in_pubs:
        raise RuntimeError(f"added papers missing from pubs.json: {missing_in_pubs}")

    return changed


def commit_and_push(repo: Path, changed: list[str], result: dict, today_str: str) -> tuple[str, str]:
    targets = [p for p in ("pubs/pubs.json", "pubs/extra_papers.json", "pubs/overrides.json", "pubs/figures") if any(c == p or c.startswith(p + "/") for c in changed)]
    if not targets:
        return "", "no_changes"
    _git(repo, "add", "--", *targets)
    n_add = len(result.get("added") or [])
    n_enr = len(result.get("enriched") or [])
    msg = f"Auto-update VENUS publications ({today_str}): +{n_add} added, {n_enr} enriched"
    _git(repo, "commit", "-m", msg)
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    log(f"committed {sha[:7]}: {msg}")
    _git(repo, "push", "origin", "main")
    log("pushed origin main")

    deploy_note = "push 済み（GitHub Pages ビルド進行中）"
    env = _child_env()
    deadline = time.time() + 180
    time.sleep(5)
    while time.time() < deadline:
        r = subprocess.run(
            ["gh", "run", "list", "--repo", GH_REPO, "-L", "5", "--json", "databaseId,headSha,status,conclusion,url,workflowName"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if r.returncode == 0:
            try:
                runs = json.loads(r.stdout)
                match = next((x for x in runs if x.get("headSha") == sha), None)
                if match:
                    if match.get("status") == "completed":
                        deploy_note = f"{match.get('conclusion')} ({match.get('url', '')})"
                        break
                    deploy_note = f"in_progress ({match.get('url', '')})"
            except Exception:
                pass
        time.sleep(15)
    return sha, deploy_note


def record_included(state_path: Path, added: list[dict]) -> None:
    if not added:
        return
    state_tool = HERE / "state_tool.py"
    for item in added:
        aid = item.get("arxiv")
        if not aid:
            continue
        reason = item.get("reason") or "VENUS team paper"
        subprocess.run(
            ["/opt/miniconda3/bin/python3", str(state_tool), "--state", str(state_path), "judge", str(aid), "include", str(reason)[:240]],
            check=True,
            capture_output=True,
            text=True,
            env=_child_env(),
        )


def format_report_email(
    *,
    today_str: str,
    result: dict,
    sha: str,
    deploy_note: str,
    pushed: bool,
    no_push: bool,
) -> tuple[str, str]:
    added = result.get("added") or []
    enriched = result.get("enriched") or []
    excluded = result.get("excluded") or []
    deferred = result.get("deferred") or []
    notes = result.get("notes") or []

    if pushed:
        subj = f"[VENUS pubs] 自動更新・公開完了（追加 {len(added)} 件 / 補完 {len(enriched)} 件 / 除外 {len(excluded)} 件 / 保留 {len(deferred)} 件）（{today_str}）"
    elif added or enriched:
        subj = f"[VENUS pubs] 自動更新・ローカル反映（未push: 追加 {len(added)} 件 / 補完 {len(enriched)} 件）（{today_str}）"
    else:
        subj = f"[VENUS pubs] 自動処理完了（新規掲載なし / 除外 {len(excluded)} 件 / 保留 {len(deferred)} 件）（{today_str}）"

    L = [
        f"JWST VENUS 公開サイト Publications 自動更新報告（{today_str}）",
        "",
        "公開サイト: https://jwst-venus.github.io/pubs.html",
        f"状態: {'push 完了' if pushed else ('--no-push のためローカル変更のみ' if no_push else 'サイト変更なし')}",
    ]
    if sha:
        L.append(f"Commit: {sha[:7]} (origin main)")
        L.append(f"GitHub Pages: {deploy_note}")
    L.append("")

    L.append(f"【公開した新規論文】 {len(added)} 件")
    if added:
        for a in added:
            L.append(f"  - arXiv:{a.get('arxiv')}  ({a.get('date', '')}, {a.get('authors', '')})")
            L.append(f"    Title: {a.get('title')}")
            L.append(f"    Figure: {a.get('figure')}")
            L.append(f"    Blurb: {a.get('blurb')}")
            if a.get("reason"):
                L.append(f"    判定根拠: {a.get('reason')}")
    else:
        L.append("  （なし）")
    L.append("")

    L.append(f"【既存カードの図・要約補完】 {len(enriched)} 件")
    if enriched:
        for e in enriched:
            parts = []
            if e.get("added_figure"):
                parts.append("図追加")
            if e.get("added_blurb"):
                parts.append("要約追加")
            L.append(f"  - {e.get('key')}  [{', '.join(parts) or '更新'}]  {e.get('title', '')[:80]}")
            if e.get("reason"):
                L.append(f"    内容: {e.get('reason')}")
    else:
        L.append("  （なし）")
    L.append("")

    L.append(f"【不掲載（除外）とした候補】 {len(excluded)} 件")
    if excluded:
        for ex in excluded:
            L.append(f"  - {ex.get('key')}  {ex.get('title', '')[:90]}")
            L.append(f"    理由: {ex.get('reason', '')}")
    else:
        L.append("  （なし）")
    L.append("")

    L.append(f"【保留・要確認（外部データ利用・borderline 等）】 {len(deferred)} 件")
    if deferred:
        for df in deferred:
            L.append(f"  - {df.get('key')}  {df.get('title', '')[:90]}")
            L.append(f"    理由: {df.get('reason', '')}")
    else:
        L.append("  （なし）")
    L.append("")

    if notes:
        L.append("【補足メモ】")
        for n in notes:
            L.append(f"  - {n}")
        L.append("")

    L.append("追加・削除・図/要約の差し替えがあれば、Antigravity で「VENUS pubs で arXiv:XXXX を追加/修正/削除して」と指示してください。")
    return subj, "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-stage1", action="store_true")
    ap.add_argument("--since", help="Override start month YYYY-MM for stage 1")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--repo", default=str(DEFAULT_REPO))
    ap.add_argument("--model", default=os.environ.get("VENUS_PUBS_AGY_MODEL", "gemini-4-neon-high"))
    ap.add_argument("--timeout", type=int, default=3600)
    args = ap.parse_args()

    state_path = Path(args.state).expanduser().resolve()
    out_dir = state_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = Path(args.repo).expanduser().resolve()
    today_str = dt.date.today().isoformat()

    lock = out_dir / "autopilot.lock"
    if not sw.take_lock(lock):
        log(f"another autopilot run holds {lock}; exiting")
        return 0

    try:
        # Ensure clean repo and sync with remote (daily GH Action commits)
        dirty = _git(repo, "status", "--porcelain").stdout.strip()
        if dirty:
            raise RuntimeError(f"repository has uncommitted changes before start:\n{dirty}")
        if not args.dry_run:
            _git(repo, "pull", "--ff-only", "origin", "main")
            log("pulled latest origin/main")

        # Stage 1
        if not args.skip_stage1:
            cmd1 = ["/opt/miniconda3/bin/python3", str(HERE / "sweep_venus.py"), "--state", str(state_path), "--repo", str(repo)]
            if args.since:
                cmd1 += ["--since", args.since]
            if args.dry_run:
                cmd1.append("--dry-run")
            log(f"running stage 1: {' '.join(cmd1)}")
            r1 = subprocess.run(cmd1, env=_child_env())
            if r1.returncode != 0:
                raise RuntimeError(f"sweep_venus.py exited with code {r1.returncode}")

        cand_path = out_dir / "candidates_latest.json"
        if not cand_path.exists():
            raise RuntimeError(f"candidates file missing: {cand_path}")
        cand = json.loads(cand_path.read_text(encoding="utf-8"))
        new_c = cand.get("new_candidates") or []
        carried = cand.get("carried_over") or []
        audit = cand.get("audit") or []
        errors = cand.get("errors") or []
        log(f"stage 1 summary: new={len(new_c)} carried={len(carried)} audit={len(audit)} errors={len(errors)}")

        if not (new_c or carried or audit):
            if errors and not args.no_email:
                send_self_email(
                    f"[VENUS pubs] 検索で一部失敗（{today_str}）",
                    json.dumps(errors, indent=2, ensure_ascii=False),
                    out_dir,
                )
            else:
                log("no new candidates or audit gaps; exiting silently")
            return 0

        if args.dry_run:
            log("dry-run requested; skipping Stage 2 and push")
            return 0

        work_dir = out_dir / "work" / today_str
        work_dir.mkdir(parents=True, exist_ok=True)
        result_path = work_dir / "autopilot_result.json"
        if result_path.exists():
            result_path.unlink()
        agent_log = work_dir / "autopilot_agent.log"

        prompt = build_prompt(
            repo=repo,
            state_path=state_path,
            cand_path=cand_path,
            work_dir=work_dir,
            result_path=result_path,
            today_str=today_str,
        )
        run_agent(prompt, repo=repo, model=args.model, timeout=args.timeout, log_path=agent_log)

        if not result_path.exists():
            raise RuntimeError(f"agent finished without writing {result_path}; see {agent_log}")
        result = json.loads(result_path.read_text(encoding="utf-8"))

        changed = validate_repo_changes(repo, result)
        sha = ""
        deploy_note = ""
        pushed = False
        if changed and not args.no_push:
            sha, deploy_note = commit_and_push(repo, changed, result, today_str)
            pushed = bool(sha)
            if pushed:
                record_included(state_path, result.get("added") or [])
                if "failure" in deploy_note or "cancelled" in deploy_note:
                    raise RuntimeError(f"GitHub Pages deploy failed for {sha}: {deploy_note}")

        if not args.no_email:
            subj, body = format_report_email(
                today_str=today_str,
                result=result,
                sha=sha,
                deploy_note=deploy_note,
                pushed=pushed,
                no_push=args.no_push,
            )
            send_self_email(subj, body, out_dir)

        return 0
    except Exception:
        tb = traceback.format_exc()
        log(tb)
        (out_dir / "last_crash.txt").write_text(f"{dt.datetime.now().isoformat(timespec='seconds')}\n{tb}")
        if not args.no_email:
            send_self_email(
                f"[VENUS pubs] 自動更新が失敗（{today_str}）",
                "JWST VENUS Publications の自動更新処理でエラーが発生しました。\n\n" + tb[-3500:],
                out_dir,
            )
        return 1
    finally:
        if lock.exists() and lock.read_text().strip() == str(os.getpid()):
            lock.unlink()


if __name__ == "__main__":
    sys.exit(main())
