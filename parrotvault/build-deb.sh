#!/usr/bin/env bash
# Usage: ./build-deb.sh 3.1.0
set -euo pipefail
VER="${1:-3.1.0}"
PKG="parrotvault_${VER}_all"
rm -rf "$PKG" && mkdir -p "$PKG/DEBIAN" "$PKG/usr/bin" "$PKG/usr/lib/parrotvault" "$PKG/usr/share/applications"

install -m 755 parrotvault.py     "$PKG/usr/lib/parrotvault/parrotvault.py"
install -m 755 parrotvault_gui.py "$PKG/usr/lib/parrotvault/parrotvault_gui.py"

printf '#!/bin/sh\nexec python3 /usr/lib/parrotvault/parrotvault.py "$@"\n'     > "$PKG/usr/bin/parrotvault"
printf '#!/bin/sh\nexec python3 /usr/lib/parrotvault/parrotvault_gui.py "$@"\n' > "$PKG/usr/bin/parrotvault-gui"
chmod 755 "$PKG/usr/bin/parrotvault" "$PKG/usr/bin/parrotvault-gui"

cat > "$PKG/usr/share/applications/parrotvault.desktop" <<'DESK'
[Desktop Entry]
Type=Application
Name=ParrotVault
Comment=List installed tools and back them up for offline reinstall
Comment[ar]=عرض الأدوات المثبّتة وعمل نسخة احتياطية قابلة للتثبيت
Name[ar]=ParrotVault - نسخ احتياطي للأدوات
Exec=parrotvault-gui
Icon=system-software-install
Terminal=false
Categories=System;Utility;
DESK

cat > "$PKG/DEBIAN/control" <<CTRL
Package: parrotvault
Version: ${VER}
Section: utils
Priority: optional
Architecture: all
Depends: python3, python3-gi, gir1.2-gtk-3.0
Recommends: sudo, policykit-1 | pkexec, dpkg-repack
Maintainer: ParrotVault <noreply@example.com>
Description: List installed tools and back them up as offline re-installable bundles
 Lists apt, snap, flatpak, pipx, pip and npm packages, lets you pick what to
 back up, and produces a portable archive with a restore script.
 Includes a graphical interface (parrotvault-gui) and a CLI (parrotvault).
CTRL

dpkg-deb --build --root-owner-group "$PKG"
echo "Built: ${PKG}.deb"
