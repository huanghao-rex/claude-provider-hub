#!/bin/zsh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MACOS_DIR="${REPO_ROOT}/macos"
DIST_APP="${REPO_ROOT}/dist/clhub.app"
APP_BIN="${DIST_APP}/Contents/MacOS/clhub-dial"
VERSION="$(cat "${REPO_ROOT}/VERSION" | tr -d '[:space:]')"
ZIP_OUT="${REPO_ROOT}/dist/clhub-Launcher-v${VERSION}-macos-universal.zip"

SDK_PATH="$(xcrun --show-sdk-path)"
SOURCES=(
  "${MACOS_DIR}/Sources/ProviderService.swift"
  "${MACOS_DIR}/Sources/LivingDialView.swift"
  "${MACOS_DIR}/Sources/ClhubDialApp.swift"
)

mkdir -p "${REPO_ROOT}/dist"
rm -rf "$DIST_APP" "$ZIP_OUT"
mkdir -p "${DIST_APP}/Contents/MacOS" "${DIST_APP}/Contents/Resources/Providers"

TMP_BUILD="$(mktemp -d)"
trap 'rm -rf "$TMP_BUILD"' EXIT

echo "Compiling universal SwiftUI clhub.app (arm64 + x86_64, macOS 13.0+)..."
swiftc -O -parse-as-library \
  -target arm64-apple-macosx13.0 \
  -sdk "$SDK_PATH" \
  -framework AppKit \
  -framework SwiftUI \
  "${SOURCES[@]}" \
  -o "${TMP_BUILD}/clhub-dial-arm64"

swiftc -O -parse-as-library \
  -target x86_64-apple-macosx13.0 \
  -sdk "$SDK_PATH" \
  -framework AppKit \
  -framework SwiftUI \
  "${SOURCES[@]}" \
  -o "${TMP_BUILD}/clhub-dial-x86_64"

lipo -create \
  "${TMP_BUILD}/clhub-dial-arm64" \
  "${TMP_BUILD}/clhub-dial-x86_64" \
  -output "$APP_BIN"

cp "${MACOS_DIR}/Resources/AppIcon.icns" "${DIST_APP}/Contents/Resources/AppIcon.icns"
if [[ -d "${MACOS_DIR}/Resources/AppIcon.icon" ]]; then
  cp -R "${MACOS_DIR}/Resources/AppIcon.icon" "${DIST_APP}/Contents/Resources/AppIcon.icon"
fi
cp "${MACOS_DIR}/Resources/Providers/"*.png "${DIST_APP}/Contents/Resources/Providers/"
cp "${REPO_ROOT}/providers.json" "${DIST_APP}/Contents/Resources/providers.json"

cat > "${DIST_APP}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>clhub</string>
  <key>CFBundleExecutable</key>
  <string>clhub-dial</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.huanghao.clhub-dial</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>clhub</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleVersion</key>
  <string>3</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>CFBundleURLTypes</key>
  <array>
    <dict>
      <key>CFBundleTypeRole</key>
      <string>Editor</string>
      <key>CFBundleURLName</key>
      <string>com.huanghao.clhub-dial.url</string>
      <key>CFBundleURLSchemes</key>
      <array>
        <string>clhub</string>
      </array>
    </dict>
  </array>
  <key>NSAppleEventsUsageDescription</key>
  <string>选择模型后自动在终端中启动对应的 clhub 网关会话。</string>
</dict>
</plist>
EOF

codesign --force --deep --sign - --identifier "com.huanghao.clhub-dial" "$DIST_APP"
ditto -c -k --sequesterRsrc --keepParent "$DIST_APP" "$ZIP_OUT"

echo "✅ Built & signed universal app: ${DIST_APP}"
file "$APP_BIN"
echo "✅ Distributable ZIP: ${ZIP_OUT}"
ls -lh "$ZIP_OUT"
shasum -a 256 "$ZIP_OUT"
