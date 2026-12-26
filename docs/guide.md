# Twodesk guide

## Good to know

| Situation | What happens |
|---|---|
| The Mac sleeps or the network drops | Folders show Reconnecting and return by themselves. A program using a folder can get an error or wait up to about 20 seconds |
| A folder is off or disconnected | Its local folder is locked, so nothing is saved on the laptop by mistake |
| Desktop, Documents, Downloads look blocked | macOS protects them. The app shows the setting that allows it |
| A transfer is interrupted | It continues from the part that arrived |
| A file already exists | The app asks. Nothing is replaced without your choice |
| A terminal loses its connection | Programs in it stop, unless `tmux` is installed on the Mac; then they keep running and Reconnect returns to them |

For large files prefer the Files tab over saving straight into a mapped folder: it can resume.

**Copy command** opens the folder the tab was opened in, not a folder you moved to later with `cd`.

Keys: Alt+1, 2, 3 change tab. Ctrl+H hidden files. Backspace goes up. F5 refreshes. Ctrl+Shift+T and W open and close terminals. Ctrl+Shift+C and V copy and paste.

## Security

- Connects only to your own Tailscale devices, with your SSH key. The app never sees or stores a password.
- An unknown or changed Mac identity stops the connection.
- Nothing is forwarded to the Mac: no key agent, no ports.
- No open port, no root, nothing installed on the Mac.
- Settings (`~/.config/twodesk/config.json`) hold folder names only and are readable only by you.

## When something is wrong

```
systemctl --user list-units 'twodesk@*'
journalctl --user -u 'twodesk@*' -n 50
```

## Develop

```
uv sync
.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests && .venv/bin/mypy
.venv/bin/pytest                                             # offline
TWODESK_TEST_HOST=you@100.x.y.z .venv/bin/pytest --live  # with the Mac, in temporary folders
TWODESK_TEST_HOST=you@100.x.y.z tests/gui.sh /tmp/shots  # the real window, on an invisible display
```
