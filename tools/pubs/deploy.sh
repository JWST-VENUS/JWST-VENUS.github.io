#!/bin/bash
# Install the weekly VENUS pubs autopilot outside iCloud/Dropbox and (re)load its launchd job.
# Run after editing anything in tools/pubs/:  bash tools/pubs/deploy.sh
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.local/share/venus_pubs"
PLIST="$HOME/Library/LaunchAgents/com.sfseiji.venus-pubs-weekly.plist"
mkdir -p "$DEST" "$HOME/Library/Logs"
for f in sweep_venus.py state_tool.py apply_venus_pubs.py run_weekly.py; do
  cp "$SRC/$f" "$DEST/$f"
done
sed "s#__HOME__#$HOME#g" "$SRC/com.sfseiji.venus-pubs-weekly.plist" > "$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$(id -u)/com.sfseiji.venus-pubs-weekly" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "deployed to $DEST; launchd job loaded:"
launchctl print "gui/$(id -u)/com.sfseiji.venus-pubs-weekly" | grep -E "state =|path =|last exit" | head -5
