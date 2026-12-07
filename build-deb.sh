#!/usr/bin/env bash
# Usage: ./build-deb.sh 1.0.0
set -euo pipefail
VER="${1:-1.0.0}"
PKG="parrotvault_${VER}_all"
rm -rf "$PKG" && mkdir -p "$PKG/DEBIAN" "$PKG/usr/bin"

install -m 755 parrotvault.py "$PKG/usr/bin/parrotvault"

cat > "$PKG/DEBIAN/control" <<EOF
Package: parrotvault
Version: ${VER}
Section: utils
Priority: optional
Architecture: all
Depends: python3
Recommends: sudo, dpkg-repack
Maintainer: ParrotVault <noreply@example.com>
Description: List installed tools and back them up as offline re-installable bundles
 Lists apt, snap, flatpak, pipx, pip and npm packages, lets you pick what to
 back up, and produces a portable archive with a restore script.
EOF

dpkg-deb --build --root-owner-group "$PKG"
echo "Built: ${PKG}.deb"
