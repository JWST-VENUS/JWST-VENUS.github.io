# tools/pubs: weekly autopilot for JWST-VENUS Publications (`jwst-venus.github.io/pubs.html`)

Every Monday 08:00 (Toronto) launchd runs `run_weekly.py` (using Antigravity CLI `agy`, default `gemini-4-neon-high`; set `VENUS_PUBS_LLM_BACKEND=claude` to roll back):

1. **Pull latest `origin/main`**: picks up daily GitHub Action updates (`pubs/pubs.json`).
2. **Stage 1 (`sweep_venus.py`)**: searches ADS (`title:"VENUS"`, `abs:"VENUS"`, `full:"GO 6882"/"GO 12581"`) and arXiv API (`ti:"VENUS"`, `abs:"VENUS" + JWST/NIRCam/NIRSpec`), drops already listed/judged/deferred entries, and audits existing cards for missing figures or missing blurbs in `pubs/overrides.json`.
3. **Stage 2 (`run_weekly.py` -> headless `agy`)**: when new candidates or audit gaps exist, verifies primary sources and `team.html` coauthorship, runs adversarial checks, crops clean representative figures via PyMuPDF (visually inspected), writes 1-2 sentence blurbs, applies changes via `apply_venus_pubs.py` (which updates `pubs/extra_papers.json`, `pubs/overrides.json`, `pubs/figures/`, and regenerates `pubs/pubs.json`), and records exclusions/deferrals via `state_tool.py`.
4. **Stage 3 (`run_weekly.py`)**: validates `git status` and JSON/figure integrity, commits on `main`, pushes `origin main`, polls GitHub Pages deployment, records `judge ... include` in `state.json`, and sends a post-action report email to Seiji.

| file | role |
|---|---|
| `sweep_venus.py` | Stage 1: ADS + arXiv search, dedup, missing figure/blurb audit |
| `state_tool.py` | Record decisions (`judge include/exclude`, `defer`, `show`) in `state.json` |
| `apply_venus_pubs.py` | Stage 2 helper: merge `extra_papers.json`, `overrides.json`, `figures/`, regenerate `pubs.json` |
| `run_weekly.py` | Full autopilot orchestrator (pull, stage 1, `agy`, validate, push, Pages check, email) |
| `com.sfseiji.venus-pubs-weekly.plist`, `deploy.sh` | launchd job (`bash tools/pubs/deploy.sh` deploys to `~/.local/share/venus_pubs/`) |
