#!/bin/sh
# Installs the Plasma launcher for the from-sources version.
#
# Generates ~/.local/share/applications/basalt-o-matic.desktop from the repo
# template (the @PROJECT_DIR@ placeholder is replaced by the current checkout
# path), copies the icon into the hicolor theme and regenerates the Plasma
# caches. Re-run if the folder is moved.
set -eu
cd "$(dirname "$0")"

DIR="$PWD"
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"

mkdir -p "$APPS" "$ICONS"
sed "s|@PROJECT_DIR@|$DIR|g" basalt-o-matic.desktop > "$APPS/basalt-o-matic.desktop"
cp icons/basalt-o-matic.svg "$ICONS/basalt-o-matic.svg"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPS" || true
fi
if command -v kbuildsycoca6 >/dev/null 2>&1; then
    kbuildsycoca6 --noincremental || true
fi

echo "Lanceur installé : $APPS/basalt-o-matic.desktop (→ $DIR)"
