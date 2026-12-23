#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_NAME="Video Master"
BUNDLE_ID="local.videoprocessing.video-master"
EXECUTABLE="VideoMaster"
INSTALL_DIR="${INSTALL_DIR:-/Applications}"
APP_BUNDLE="${INSTALL_DIR}/${APP_NAME}.app"
STAGE_BUNDLE="${SCRIPT_DIR}/${APP_NAME}.app"

echo "Building ${APP_NAME}.app for project: ${PROJECT_DIR}"

# Pick a Python with Pillow for icon generation
ICON_PY=""
for cand in "${PROJECT_DIR}/.venvs/faces/bin/python" "${PROJECT_DIR}/venv/bin/python" python3; do
  if command -v "$cand" >/dev/null 2>&1 || [[ -x "$cand" ]]; then
    if "$cand" -c "import PIL, numpy" >/dev/null 2>&1; then
      ICON_PY="$cand"
      break
    fi
  fi
done

ICON_SRC=""
if [[ -f "${SCRIPT_DIR}/icon_source.png" ]]; then
  ICON_SRC="${SCRIPT_DIR}/icon_source.png"
elif [[ -f "${SCRIPT_DIR}/icon_source.jpg" ]]; then
  ICON_SRC="${SCRIPT_DIR}/icon_source.jpg"
fi

# 1. Build AppIcon.icns from icon_source if needed
if [[ -n "${ICON_SRC}" && -n "${ICON_PY}" ]]; then
  if [[ ! -f "${SCRIPT_DIR}/AppIcon.icns" || "${ICON_SRC}" -nt "${SCRIPT_DIR}/AppIcon.icns" || "${SCRIPT_DIR}/make_icon.py" -nt "${SCRIPT_DIR}/AppIcon.icns" ]]; then
    echo "Generating AppIcon.icns..."
    "${ICON_PY}" "${SCRIPT_DIR}/make_icon.py" "${ICON_SRC}"
  fi
fi

# 2. Assemble .app bundle in staging folder first
rm -rf "${STAGE_BUNDLE}"
mkdir -p "${STAGE_BUNDLE}/Contents/MacOS" "${STAGE_BUNDLE}/Contents/Resources"

echo "Compiling Swift native wrapper..."
swiftc -O \
  -framework Cocoa \
  -framework WebKit \
  "${SCRIPT_DIR}/VideoMaster.swift" \
  -o "${STAGE_BUNDLE}/Contents/MacOS/${EXECUTABLE}"

if [[ -f "${SCRIPT_DIR}/AppIcon.icns" ]]; then
  cp "${SCRIPT_DIR}/AppIcon.icns" "${STAGE_BUNDLE}/Contents/Resources/AppIcon.icns"
fi

cat > "${STAGE_BUNDLE}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleExecutable</key>
  <string>${EXECUTABLE}</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>0.5.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
  <key>ProjectPath</key>
  <string>${PROJECT_DIR}</string>
  <key>ServerPort</key>
  <integer>8787</integer>
</dict>
</plist>
EOF

# Ad-hoc sign so macOS Gatekeeper/LaunchServices is happy
codesign --force --deep --sign - "${STAGE_BUNDLE}"

# 3. Install to /Applications (replacing any previous build cleanly)
rm -rf "${APP_BUNDLE}"
mv "${STAGE_BUNDLE}" "${APP_BUNDLE}"
touch "${APP_BUNDLE}"

# Refresh LaunchServices & Spotlight indexing
LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [[ -x "${LSREGISTER}" ]]; then
  "${LSREGISTER}" -f "${APP_BUNDLE}"
fi

echo "Installed: ${APP_BUNDLE}"
