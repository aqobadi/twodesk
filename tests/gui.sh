#!/bin/bash
# Runs the window scenarios in parallel, each on its own invisible display. usage: tests/gui.sh OUTPUT_DIR [scenario...]
out=$1; shift; mkdir -p "$out"; here=$(dirname "$(realpath "$0")"); [ $# -gt 0 ] || set -- folders transfer terminal states
for s; do
  GVFS_DISABLE_FUSE=1 GIO_USE_VFS=local GDK_DEBUG=no-portals ADW_DISABLE_PORTAL=1 GTK_A11Y=none timeout 90 dbus-run-session -- mutter --headless --wayland --no-x11 --virtual-monitor 1280x800 \
    --wayland-display "ds-$s-$$" -- /usr/bin/python3 "$here/gui_drive.py" "$s" "$out" >"$out/$s.log" 2>&1 &
done; wait
for s; do echo "== $s"; grep -vE 'libmutter|mutter|dbus-daemon|Gdk-Message|^$|accessibility bus|MESA|glamor' "$out/$s.log" | tail -40; done
