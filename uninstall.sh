#!/bin/sh
set -u
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
systemctl --user disable --now sessiontop.service 2>/dev/null
if [ -x "$HOME/.local/bin/sessiontop" ]; then
    "$HOME/.local/bin/sessiontop" ungroup
fi
rm -f "$units/sessiontop.service" "$HOME/.local/bin/sessiontop"
systemctl --user daemon-reload 2>/dev/null
echo "uninstalled"
