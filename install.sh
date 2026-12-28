#!/bin/sh
# install.sh            install the command
# install.sh --service  also give each session its own row in KDE System Monitor
set -eu
here=$(cd "$(dirname "$0")" && pwd)
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if [ "${1:-}" = "--service" ] && ! systemctl --user show-environment >/dev/null 2>&1; then
    echo "no systemd user session; run without --service" >&2
    exit 1
fi
install -Dm755 "$here/sessiontop" "$HOME/.local/bin/sessiontop"
if [ "${1:-}" = "--service" ]; then
    install -Dm644 "$here/sessiontop.service" "$units/sessiontop.service"
    systemctl --user daemon-reload
    systemctl --user enable sessiontop.service
    systemctl --user restart sessiontop.service
fi
case ":$PATH:" in
    *":$HOME/.local/bin:"*) echo "installed; run: sessiontop" ;;
    *) echo "installed; add ~/.local/bin to your PATH" ;;
esac
