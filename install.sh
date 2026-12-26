#!/bin/bash
# Installs Twodesk for the current user only. No root. Run again to update.
set -euo pipefail
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not root." >&2; exit 1; }
here=$(dirname "$(realpath "$0")")
data=${XDG_DATA_HOME:-$HOME/.local/share}; bin=$HOME/.local/bin; app=$data/twodesk; id=io.github.aqobadi.Twodesk

missing=()
for pair in tailscale:tailscale ssh:openssh-clients sshfs:fuse-sshfs fusermount3:fuse3 rsync:rsync; do
  command -v "${pair%%:*}" >/dev/null || missing+=("${pair##*:}")
done
/usr/bin/python3 -c 'import gi
for n, v in (("Gtk", "4.0"), ("Adw", "1"), ("Vte", "3.91")): gi.require_version(n, v)' 2>/dev/null \
  || missing+=(python3-gobject libadwaita vte291-gtk4)
/usr/bin/python3 -c 'import cairo' 2>/dev/null || missing+=(python3-cairo)
if [ ${#missing[@]} -gt 0 ]; then
  echo "Some Fedora packages are missing. Install them, then run this again:" >&2
  echo "  sudo dnf install ${missing[*]}" >&2
  exit 1
fi

mkdir -p "$app" "$bin" "$data/applications" "$data/icons/hicolor/scalable/apps"
rm -rf "$app/new"; mkdir "$app/new"
cp -r "$here/src/twodesk" "$app/new/"
find "$app/new" -name __pycache__ -type d -prune -exec rm -r {} +
/usr/bin/python3 -m compileall -q "$app/new"
rm -rf "$app/old"; [ ! -d "$app/lib" ] || mv "$app/lib" "$app/old"
mv "$app/new" "$app/lib"; rm -rf "$app/old"

printf '#!/bin/sh\nPYTHONPATH=%q exec /usr/bin/python3 -P -m twodesk "$@"\n' "$app/lib" >"$bin/twodesk.new"
chmod 755 "$bin/twodesk.new"; mv "$bin/twodesk.new" "$bin/twodesk"
sed "s|@BIN@|$bin|" "$here/data/$id.desktop" >"$data/applications/$id.desktop"
cp "$here/data/$id.svg" "$data/icons/hicolor/scalable/apps/"
update-desktop-database -q "$data/applications" 2>/dev/null || true
echo "Installed. Open “Twodesk” from Activities."
