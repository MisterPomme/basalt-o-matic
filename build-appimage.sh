#!/bin/sh
# Builds Basalt-O-Matic.AppImage : PyInstaller (onedir) + appimagetool.
#
# Prerequisites :
#   - uv (https://docs.astral.sh/uv/) and /usr/bin/python3 with PySide6
#   - mksquashfs  (pacman -S squashfs-tools)
#   - network (first appimagetool download, cached afterwards)
set -eu

cd "$(dirname "$0")"

APP="Basalt-O-Matic"
BIN="basalt-o-matic"
ARCH="$(uname -m)"
VENV=".build-venv"
TOOLS="build-tools"
DIST="dist"

# -- 1. build venv (system python : reuses PySide6 and requests) ------
if [ ! -x "$VENV/bin/python" ]; then
    echo ":: venv de build ($VENV)…"
    uv venv --system-site-packages --python /usr/bin/python3 "$VENV"
fi
uv pip install --python "$VENV/bin/python" --quiet pyinstaller huggingface_hub

# -- 2. PyInstaller (onedir) --------------------------------------------------
echo ":: PyInstaller…"
"$VENV/bin/pyinstaller" --noconfirm "$BIN.spec"

# -- 3. AppDir -----------------------------------------------------------------
echo ":: assemblage de $DIST/$APP.AppDir…"
rm -rf "$DIST/$APP.AppDir"
mkdir -p "$DIST/$APP.AppDir/usr/lib/$APP"
cp -a "$DIST/$BIN/." "$DIST/$APP.AppDir/usr/lib/$APP/"

cat > "$DIST/$APP.AppDir/AppRun" <<'EOF'
#!/bin/sh
# AppImage launcher : the PyInstaller binary and its _internal/ are side by side
exec "$(dirname "$(readlink -f "$0")")/usr/lib/Basalt-O-Matic/basalt-o-matic" "$@"
EOF
chmod +x "$DIST/$APP.AppDir/AppRun"

# .desktop inside the AppImage (icon by name, Exec = binary name)
cat > "$DIST/$APP.AppDir/$BIN.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Basalt-O-Matic
GenericName=Gestionnaire de services IA
Comment=Lance, arrête et monitorise Basalt
Exec=basalt-o-matic
Icon=basalt-o-matic
Terminal=false
Categories=Utility;KDE;
EOF

cp "icons/basalt-o-matic.svg" "$DIST/$APP.AppDir/$BIN.svg"

# -- 4. appimagetool (download cached) -----------------------------
mkdir -p "$TOOLS"
TOOL="$TOOLS/appimagetool-$ARCH.AppImage"
if [ ! -f "$TOOL" ]; then
    echo ":: téléchargement d'appimagetool…"
    curl -fL --retry 3 -o "$TOOL" \
        "https://github.com/AppImage/AppImageKit/releases/download/continuous/appimagetool-$ARCH.AppImage"
    chmod +x "$TOOL"
fi

if ! command -v mksquashfs >/dev/null 2>&1; then
    echo "ERREUR : mksquashfs introuvable - installez squashfs-tools :" >&2
    echo "         sudo pacman -S squashfs-tools" >&2
    exit 1
fi

# -- 5. AppImage generation ------------------------------------------------
echo ":: génération de l'AppImage…"
OUT="$DIST/$APP-$ARCH.AppImage"
rm -f "$OUT"
if ! "$TOOL" "$DIST/$APP.AppDir" "$OUT"; then
    echo ":: échec en direct, nouvel essai avec --appimage-extract-and-run…"
    "$TOOL" --appimage-extract-and-run "$DIST/$APP.AppDir" "$OUT"
fi

echo ":: terminé : $OUT ($(du -h "$OUT" | cut -f1))"
