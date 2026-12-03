#!/usr/bin/env bash
set -euo pipefail

APP_ID="io.github.gitpaper.Gitpaper"
APP_NAME="Gitpaper"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
APP_DIR="$DATA_HOME/gitpaper"
APPS_DIR="$DATA_HOME/applications"
ICONS_DIR="$DATA_HOME/icons/hicolor/scalable/apps"

refresh_caches() {
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
    fi
}

case "${1:-}" in
    --uninstall|--purge)
        rm -f "$BIN_DIR/gitpaper"
        rm -f "$APPS_DIR/$APP_ID.desktop"
        rm -f "$ICONS_DIR/$APP_ID.svg"
        rm -f "$APP_DIR/gitpaper.py" "$APP_DIR/gitpaper_core.py"
        rm -rf "$APP_DIR/__pycache__"
        if [[ "${1:-}" == "--purge" ]]; then
            rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/gitpaper"
            rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/gitpaper"
            rm -rf "$APP_DIR"
            echo "Gitpaper desinstalado por completo (configuración, caché y fondos guardados)."
        else
            echo "Gitpaper desinstalado. Se conservaron la configuración y los fondos guardados."
            echo "Usa ./install.sh --purge para borrarlos también."
        fi
        refresh_caches
        exit 0
        ;;
    -h|--help)
        cat <<'EOF'
Uso:
  ./install.sh             Instala Gitpaper para el usuario actual.
  ./install.sh --uninstall Desinstala la app y conserva configuración/fondos.
  ./install.sh --purge     Desinstala todo, incluida la configuración y la caché.
EOF
        exit 0
        ;;
esac

if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: falta python3." >&2
    exit 1
fi

if ! python3 - <<'PY' >/dev/null 2>&1
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, Adw, GdkPixbuf
PY
then
    cat >&2 <<'EOF'
Error: faltan las dependencias de GTK 4 / libadwaita.

En Debian/Ubuntu:
  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libgdk-pixbuf-2.0-0

En Fedora:
  sudo dnf install python3-gobject gtk4 libadwaita

En Arch:
  sudo pacman -S python-gobject gtk4 libadwaita
EOF
    exit 1
fi

if ! python3 - <<'PY' >/dev/null 2>&1
import gi
gi.require_version("Adw", "1")
from gi.repository import Adw
raise SystemExit(
    0 if (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 5) else 1
)
PY
then
    echo "Error: Gitpaper necesita libadwaita 1.5 o superior (GNOME 46 o posterior)." >&2
    exit 1
fi

mkdir -p "$APP_DIR" "$BIN_DIR" "$APPS_DIR" "$ICONS_DIR"

install -m 0644 "$SRC_DIR/gitpaper.py" "$APP_DIR/gitpaper.py"
install -m 0644 "$SRC_DIR/gitpaper_core.py" "$APP_DIR/gitpaper_core.py"
install -m 0644 "$SRC_DIR/assets/$APP_ID.svg" "$ICONS_DIR/$APP_ID.svg"

cat > "$BIN_DIR/gitpaper" <<EOF
#!/bin/sh
exec python3 "$APP_DIR/gitpaper.py" "\$@"
EOF
chmod 0755 "$BIN_DIR/gitpaper"

sed \
    -e "s|@EXEC@|$BIN_DIR/gitpaper|g" \
    -e "s|@ICON@|$APP_ID|g" \
    "$SRC_DIR/gitpaper.desktop.in" > "$APPS_DIR/$APP_ID.desktop"
chmod 0644 "$APPS_DIR/$APP_ID.desktop"

refresh_caches

echo "Gitpaper instalado en $APP_DIR"
echo "Lanzador: $BIN_DIR/gitpaper"
echo "También aparecerá en el menú de aplicaciones de GNOME."

case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        echo
        echo "Aviso: $BIN_DIR no está en PATH. Abre una terminal nueva o ejecuta:"
        echo "  export PATH=\"$BIN_DIR:\$PATH\""
        ;;
esac
