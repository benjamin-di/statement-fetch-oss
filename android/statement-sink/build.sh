#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${BUILD_DIR:-$SCRIPT_DIR/build}"
OUT_APK="${OUT_APK:-$BUILD_DIR/statement-sink.apk}"

ANDROID_JAR="${ANDROID_JAR:-/usr/lib/android-sdk/platforms/android-23/android.jar}"
DX_BIN="${DX_BIN:-/usr/lib/android-sdk/build-tools/debian/dx}"
AAPT_BIN="${AAPT_BIN:-aapt}"
APKSIGNER_BIN="${APKSIGNER_BIN:-apksigner}"

KEYSTORE_PATH="${KEYSTORE_PATH:-$HOME/.local/share/statement-sink-apk/debug.keystore}"
KEYSTORE_PASS="${KEYSTORE_PASS:-android}"
KEY_ALIAS="${KEY_ALIAS:-statement-sink}"

if [[ ! -f "$ANDROID_JAR" ]]; then
  echo "error: android.jar not found at $ANDROID_JAR" >&2
  exit 1
fi
if [[ ! -x "$DX_BIN" ]]; then
  echo "error: dx not found or not executable at $DX_BIN" >&2
  exit 1
fi

rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR/classes"

javac \
  --release 8 \
  -classpath "$ANDROID_JAR" \
  -d "$BUILD_DIR/classes" \
  "$SCRIPT_DIR/src/io/github/statementfetch/sink/SaveActivity.java"

"$DX_BIN" \
  --dex \
  --output="$BUILD_DIR/classes.dex" \
  "$BUILD_DIR/classes"

"$AAPT_BIN" package \
  -f \
  -M "$SCRIPT_DIR/AndroidManifest.xml" \
  -I "$ANDROID_JAR" \
  -F "$BUILD_DIR/unsigned.apk"

(
  cd "$BUILD_DIR"
  "$AAPT_BIN" add unsigned.apk classes.dex >/dev/null
)

mkdir -p "$(dirname "$KEYSTORE_PATH")"
if [[ ! -f "$KEYSTORE_PATH" ]]; then
  keytool -genkeypair \
    -v \
    -keystore "$KEYSTORE_PATH" \
    -storepass "$KEYSTORE_PASS" \
    -keypass "$KEYSTORE_PASS" \
    -alias "$KEY_ALIAS" \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 \
    -dname "CN=Statement Sink,OU=Local,O=StatementFetch,C=US" >/dev/null 2>&1
  chmod 600 "$KEYSTORE_PATH"
fi

"$APKSIGNER_BIN" sign \
  --ks "$KEYSTORE_PATH" \
  --ks-key-alias "$KEY_ALIAS" \
  --ks-pass "pass:$KEYSTORE_PASS" \
  --key-pass "pass:$KEYSTORE_PASS" \
  --out "$OUT_APK" \
  "$BUILD_DIR/unsigned.apk"

"$APKSIGNER_BIN" verify "$OUT_APK"
echo "Built and signed: $OUT_APK"
