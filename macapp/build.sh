#!/bin/bash
set -e
# Repo root: derived from this script's location; override with VISIONARY_ROOT if needed.
ROOT="${VISIONARY_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
APP="$ROOT/Visionary.app"
TMP="$(mktemp -d)"
BIN="$TMP/Visionary"
# Local overrides (gitignored): e.g. BUNDLE_ID for an existing install's TCC continuity.
[ -f "$ROOT/.env" ] && . "$ROOT/.env"
# Bundle id: env-overridable. TCC keys on the bundle id + the signing cert, so KEEP whatever
# id you first granted with — changing it resets grants.
# (The maintainer exports BUNDLE_ID=com.adambritsch.overnightupscaler locally for that reason.)
BUNDLE_ID="${BUNDLE_ID:-com.visionary.upscaler}"
# --release [version]: also produce a version-stamped distributable zip in dist/.
RELEASE=0
VERSION="${VISIONARY_VERSION:-0.8.1}"
if [ "${1:-}" = "--release" ]; then
  RELEASE=1
  [ -n "${2:-}" ] && VERSION="$2"
fi

# 1. COMPILE FIRST — to a temp path, so a build error never wrecks the working app.
swiftc \
  "$ROOT/macapp/Cadence.swift" \
  "$ROOT/macapp/Models.swift" \
  "$ROOT/macapp/MovieRoutes.swift" \
  "$ROOT/macapp/Snapshots.swift" \
  "$ROOT/macapp/Store.swift" \
  "$ROOT/macapp/Views.swift" \
  "$ROOT/macapp/SetupViews.swift" \
  "$ROOT/macapp/main.swift" \
  -o "$BIN" -framework AppKit -framework SwiftUI

# 2. Assemble the bundle. The bundle id is UNCHANGED across the Overnight Upscaler ->
#    Visionary rename ON PURPOSE: TCC keys on the bundle id + the cert-based designated
#    requirement, so keeping it makes the existing grants survive the rename.
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/engine"

# Icon: prefer the compiled Icon Composer .icon (Assets.car -> the live glass icon the
# system renders dynamically) when it's present; otherwise fall back to the flattened
# AppIcon.icns. Emit the matching Info.plist keys for whichever we have.
# Both are compiled from macapp/Visionary.icon by macapp/compile_icon.sh (needs Xcode; the outputs
# are committed so a build never does). Retired art is removed first: this bundle is rebuilt in
# place, so a file dropped from the repo would otherwise ship forever (the engine/ rsync below has
# --delete for the same reason).
rm -f "$APP/Contents/Resources/UpscalerDV.icns" "$APP/Contents/Resources/DolbyVision.svg"
# retired payloads an in-place build would otherwise keep (and ship in a release zip)
rm -rf "$APP/Contents/Resources/setup" "$APP/Contents/Resources/bundle"
ICON_KEYS='  <key>CFBundleIconFile</key><string>Visionary</string>'
if [ -f "$ROOT/macapp/Assets.car" ]; then
  cp "$ROOT/macapp/Assets.car" "$APP/Contents/Resources/Assets.car"
  ICON_KEYS='  <key>CFBundleIconName</key><string>Visionary</string>
  <key>CFBundleIconFile</key><string>Visionary</string>'
fi
[ -f "$ROOT/macapp/Visionary.icns" ] && cp "$ROOT/macapp/Visionary.icns" "$APP/Contents/Resources/Visionary.icns"
# Header mark: the Visionary logo in the steel badge gradient (NSImage renders the SVG at runtime).
[ -f "$ROOT/macapp/VisionaryLogo.svg" ] && cp "$ROOT/macapp/VisionaryLogo.svg" "$APP/Contents/Resources/VisionaryLogo.svg"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Visionary</string>
  <key>CFBundleDisplayName</key><string>Visionary</string>
  <key>CFBundleExecutable</key><string>Visionary</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
$ICON_KEYS
</dict></plist>
PLIST

# --delete: the bundle MIRRORS engine/, it does not accumulate. Without it a file deleted or
# renamed in the repo lived on inside the .app forever — test_drain_gate.py survived months that
# way, shipped in a release zip once, and turned up again in an audit as evidence that the build
# had been made from an old commit. The bundle is the thing that runs; it must be the repo.
# --delete-excluded: an EXCLUDED path is otherwise protected from --delete, so bytecode some older
# Python wrote into the bundle (cpython-312, June) rode along in every release zip since.
# The unit tests and their fixtures stay in the repo: nothing in the app imports them.
rsync -a --delete --delete-excluded --exclude __pycache__ --exclude '*.pyc' \
    --exclude 'test_*.py' --exclude test_fixtures "$ROOT/engine/" "$APP/Contents/Resources/engine/"
# Ship the SETUP-TIME artifact too, mirroring the repo layout (the server derives its path from
# its own location, so Resources/nas beside engine/ makes a drop-in .app self-sufficient — the
# in-app Setup section's "Upload to NAS" uses it):
mkdir -p "$APP/Contents/Resources/nas"
cp "$ROOT/nas/dv_probe.py" "$APP/Contents/Resources/nas/dv_probe.py"
# The pinned Dolby Vision toolchain files (dv/README.md): the server installs a missing one at
# launch (engine/dvinstall.py). Copied byte-exact — they are checked by sha256.
rsync -a --delete "$ROOT/dv/" "$APP/Contents/Resources/dv/"
cp "$BIN" "$APP/Contents/MacOS/Visionary"
# Sign with the STABLE self-signed identity (see setup-signing-cert.sh) so TCC keys on
# the cert-based designated requirement, not the binary hash — grants then survive
# rebuilds. Falls back to ad-hoc if the cert is gone.
IDENTITY="Overnight Upscaler Local Signing"
if codesign --force --deep -s "$IDENTITY" --timestamp=none "$APP" 2>/dev/null; then
  echo "signed with stable identity ($IDENTITY) — grants survive rebuilds"
else
  echo "WARN: '$IDENTITY' not found — ad-hoc fallback (grants WILL reset). Run macapp/setup-signing-cert.sh"
  codesign --force --deep -s - "$APP" 2>/dev/null || true
fi
rm -rf "$TMP"
echo "built: $APP"
if [ "$RELEASE" = 1 ]; then
  # Distribution: a plain zip attached to a GitHub Release. Not notarized — the README
  # documents the one-time right-click-Open (and drag to /Applications first, or macOS
  # App Translocation runs it from a randomized read-only path and TCC grants won't stick).
  mkdir -p "$ROOT/dist"
  ZIP="$ROOT/dist/Visionary-v$VERSION.zip"
  rm -f "$ZIP"
  ditto -c -k --norsrc --keepParent "$APP" "$ZIP"   # --norsrc: no ._ AppleDouble noise
  echo "release: $ZIP"
fi
