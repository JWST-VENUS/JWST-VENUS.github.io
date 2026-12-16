# JWST-VENUS.github.io

Public website of the JWST VENUS Treasury survey: https://jwst-venus.github.io/

## Structure

- `index.html` - landing page (full-screen slideshow of VENUS NIRCam RGB images in `cover_image/venus/`)
- `about.html`, `news.html`, `team.html`, `data.html`, `events.html` - content pages
- `pubs.html` - publications page (cards with key figures; data driven, see below)
- `assets/` - theme (HTML5 UP "Spectral") CSS/JS
- `icon/` - logos and favicons

## Publications automation (2 layers)

`pubs.html` renders `pubs/pubs.json` merged with manual curations from `pubs/overrides.json`:

1. **Daily GitHub Action (`.github/workflows/update-publications.yml`, 06:17 UTC)**:
   Runs `scripts/update_pubs.py`, which fetches the
   [public ADS library](https://ui.adsabs.harvard.edu/public-libraries/81Jnu02bT_-A-8TngvUXPA),
   merges any verified arXiv IDs in `pubs/extra_papers.json` (falling back to the arXiv API if ADS
   has not indexed a brand-new paper yet), deduplicates by arXiv ID / bibcode, downloads missing
   HTML first figures as fallback, and commits `pubs/pubs.json` / `pubs/figures/`.
2. **Weekly autopilot (`tools/pubs/run_weekly.py`, Monday 08:00 Toronto via launchd)**:
   Runs `sweep_venus.py` (ADS + arXiv search for new VENUS / GO 6882 / GO 12581 papers and audit
   for missing figures/blurbs) and invokes Antigravity CLI (`agy`) to verify primary sources and
   `team.html` coauthorship, extract clean key figures from PDFs, write 1–2 sentence blurbs into
   `pubs/overrides.json`, append verified VENUS team papers to `pubs/extra_papers.json`, push to
   `main`, and e-mail a summary report. External-team public-data papers are deferred for review.

To curate an entry (better figure, custom 1-2 sentence blurb, or hide it),
edit `pubs/overrides.json` keyed by **arXiv ID** (recommended, e.g. `"2602.14074"`) or ADS
bibcode — `pubs.html` checks both, so overrides survive ADS bibcode changes on journal publication.

Notes:
- No API token is required (the script falls back to the anonymous ADS UI
  token), but a personal ADS token can be set as the `ADS_API_TOKEN`
  repository secret for a more robust path.
- GitHub disables scheduled workflows after ~60 days without repository
  activity; a manual run from the Actions tab re-enables them.
