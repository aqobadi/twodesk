#!/bin/bash
# Disconnects mapped folders and removes Twodesk. Files on the Mac and your SSH keys are not touched.
set -euo pipefail
data=${XDG_DATA_HOME:-$HOME/.local/share}; app=$data/twodesk; id=io.github.aqobadi.Twodesk
if [ -d "$app/lib" ]; then PYTHONPATH="$app/lib" /usr/bin/python3 -P -m twodesk.uninstall; fi
systemctl --user daemon-reload
rm -rf "$app"
rm -f "$HOME/.local/bin/twodesk" "$data/applications/$id.desktop" "$data/icons/hicolor/scalable/apps/$id.svg"
echo "Removed. Your settings are kept in ${XDG_CONFIG_HOME:-$HOME/.config}/twodesk; delete that folder to forget them."
