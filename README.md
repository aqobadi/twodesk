<img src="data/io.github.aqobadi.Twodesk.svg" width="96" alt="">

# Twodesk

Use your Mac's folders, files and terminal from Fedora, over your own Tailscale network.

- **Folders**: a Mac folder appears as a normal local folder and reconnects by itself.
- **Files**: copy both ways, side by side. Interrupted transfers resume.
- **Terminal**: tabs that run on the Mac.

It uses your SSH key, never sees your password, and needs no root and nothing installed on the Mac beyond Tailscale.

## Install

You need Fedora with GNOME, and a Mac with Tailscale (same account) and Remote Login turned on.

```
git clone https://github.com/aqobadi/twodesk.git
cd twodesk
./install.sh
```

It names any missing Fedora package. Run it again to update; remove with `./uninstall.sh`.

Limits, shortcuts, security, troubleshooting and development: [guide](docs/guide.md).

## Disclaimer

This software is provided **as is**, without warranty of any kind. You use it at your own risk. The author is not responsible for any data loss, damage or other problem that comes from using it. Keep backups of your files.

Not affiliated with Apple or Tailscale.

## License

[MIT](LICENSE)
