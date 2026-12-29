#!/usr/bin/env bash
set -euo pipefail

# Builds pausetest.apk wrapping liblogosdelivery.so into a standalone Android APK UID.
# Usage:
#   ./build_apk.sh <logos_delivery_repo_dir> [arm64-v8a|x86_64] [HAS_PAUSE_RESUME=1|0]
#
# Optional environment overrides:
#   ANDROID_SDK_ROOT   - Android SDK directory containing platforms/android-34 and build-tools/34.0.0
#   ANDROID_NDK_HOME   - Android NDK directory containing toolchains/llvm/prebuilt/linux-x86_64
#   JAVA_HOME          - JDK 11+ directory containing bin/javac and bin/keytool
#   D8_BIN             - Path to d8 DEX compiler binary
#   BUILD_TOOLS_DIR    - Explicit build-tools/<ver> path (defaults to $ANDROID_SDK_ROOT/build-tools/34.0.0)

REPO_DIR="${1:?usage: build_apk.sh <logos_delivery_repo_dir> [arm64-v8a|x86_64] [1|0]}"
ABI="${2:-arm64-v8a}"
HAS_PAUSE="${3:-1}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${SCRIPT_DIR}/build/${ABI}"
rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}/classes" "${OUT_DIR}/dex" "${OUT_DIR}/apkroot/lib/${ABI}"

DEFAULT_NIX_SDK="/nix/store/yzqw9950qm9d6jzxz7kw4iidhk06z53k-androidsdk-mod-sdk"
DEFAULT_NIX_NDK="/nix/store/b1x5k8f6b36ldff2nkflg8hgagxwgs7q-androidsdk-mod-ndk"
DEFAULT_NIX_JDK="/nix/store/sbc8ib8q5hxl83dyi3h2iizsgl4qzy5p-openjdk-17.0.15+6"

SDK_ROOT="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
if [[ -z "${SDK_ROOT}" ]]; then
  if [[ -d "${DEFAULT_NIX_SDK}" ]]; then
    SDK_ROOT="${DEFAULT_NIX_SDK}"
  else
    SDK_ROOT="${HOME}/Android/Sdk"
  fi
fi

NDK_ROOT="${ANDROID_NDK_HOME:-}"
if [[ -z "${NDK_ROOT}" ]]; then
  if [[ -d "${DEFAULT_NIX_NDK}" ]]; then
    NDK_ROOT="${DEFAULT_NIX_NDK}"
  else
    NDK_ROOT="$(ls -d "${SDK_ROOT}"/ndk/* 2>/dev/null | tail -n 1 || true)"
  fi
fi

if [[ -n "${JAVA_HOME:-}" && -x "${JAVA_HOME}/bin/javac" ]]; then
  JAVAC="${JAVA_HOME}/bin/javac"
elif [[ -x "${DEFAULT_NIX_JDK}/bin/javac" ]]; then
  JAVAC="${DEFAULT_NIX_JDK}/bin/javac"
else
  JAVAC="$(command -v javac)"
fi

BUILD_TOOLS="${BUILD_TOOLS_DIR:-${SDK_ROOT}/build-tools/34.0.0}"
if [[ ! -d "${BUILD_TOOLS}" ]]; then
  BUILD_TOOLS="$(ls -d "${SDK_ROOT}"/build-tools/* 2>/dev/null | tail -n 1)"
fi

if [[ -n "${D8_BIN:-}" ]]; then
  D8="${D8_BIN}"
elif [[ -x "${BUILD_TOOLS}/d8" ]]; then
  D8="${BUILD_TOOLS}/d8"
elif [[ -x "${HOME}/Android/Sdk/cmdline-tools/latest/bin/d8" ]]; then
  D8="${HOME}/Android/Sdk/cmdline-tools/latest/bin/d8"
else
  D8="$(command -v d8)"
fi

ANDROID_JAR="${SDK_ROOT}/platforms/android-34/android.jar"
LIB_DIR="${REPO_DIR}/build/android/${ABI}"
test -f "${LIB_DIR}/liblogosdelivery.so" || { echo "Missing ${LIB_DIR}/liblogosdelivery.so" >&2; exit 1; }

TINYCBOR_DIR="$(ls -dt "${REPO_DIR}"/nimbledeps/pkgs2/ffi-* | head -1)/ffi/codegen/templates/cpp/vendor"
test -d "${TINYCBOR_DIR}/tinycbor" || { echo "Missing tinycbor in ${TINYCBOR_DIR}" >&2; exit 1; }

if [[ "${ABI}" == "arm64-v8a" ]]; then
  CC="${NDK_ROOT}/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android30-clang"
elif [[ "${ABI}" == "x86_64" ]]; then
  CC="${NDK_ROOT}/toolchains/llvm/prebuilt/linux-x86_64/bin/x86_64-linux-android30-clang"
else
  echo "Unsupported ABI: ${ABI}" >&2
  exit 1
fi

EXTRA_DEF=""
if [[ "${HAS_PAUSE}" == "1" ]]; then
  EXTRA_DEF="-DHAS_PAUSE_RESUME"
  if grep -rq "bool keepReceiving" "${LIB_DIR}" 2>/dev/null; then
    EXTRA_DEF="${EXTRA_DEF} -DHAS_KEEP_RECEIVING"
  fi
  if grep -rq "logosdelivery_ctx_heartbeat" "${LIB_DIR}" 2>/dev/null; then
    EXTRA_DEF="${EXTRA_DEF} -DHAS_HEARTBEAT"
  fi
fi

echo "==> Compiling JNI bridge + TinyCBOR (${ABI})..."
"${CC}" -shared -fPIC -O2 ${EXTRA_DEF} \
  -I"${LIB_DIR}" \
  -I"${TINYCBOR_DIR}" \
  "${SCRIPT_DIR}/jni/pausetest_jni.c" \
  "${TINYCBOR_DIR}/tinycbor/cborencoder.c" \
  "${TINYCBOR_DIR}/tinycbor/cborencoder_close_container_checked.c" \
  "${TINYCBOR_DIR}/tinycbor/cborparser.c" \
  "${TINYCBOR_DIR}/tinycbor/cborparser_dup_string.c" \
  "${TINYCBOR_DIR}/tinycbor/cborerrorstrings.c" \
  -L"${LIB_DIR}" -llogosdelivery -llog \
  -Wl,-rpath,'$ORIGIN' \
  -o "${OUT_DIR}/apkroot/lib/${ABI}/libpausetest_jni.so"

cp "${LIB_DIR}/liblogosdelivery.so" "${OUT_DIR}/apkroot/lib/${ABI}/liblogosdelivery.so"

echo "==> Compiling Java sources..."
"${JAVAC}" --release 11 -classpath "${ANDROID_JAR}" -d "${OUT_DIR}/classes" \
  "${SCRIPT_DIR}"/src/org/logosdelivery/pausetest/*.java

echo "==> Running d8..."
"${D8}" --min-api 30 --lib "${ANDROID_JAR}" \
  --output "${OUT_DIR}/dex" \
  "${OUT_DIR}"/classes/org/logosdelivery/pausetest/*.class

echo "==> Linking APK with aapt2..."
"${BUILD_TOOLS}/aapt2" link \
  -o "${OUT_DIR}/unsigned.apk" \
  -I "${ANDROID_JAR}" \
  --manifest "${SCRIPT_DIR}/AndroidManifest.xml" \
  --min-sdk-version 30 \
  --target-sdk-version 34

cp "${OUT_DIR}/dex/classes.dex" "${OUT_DIR}/apkroot/classes.dex"
(cd "${OUT_DIR}/apkroot" && zip -q -r "${OUT_DIR}/unsigned.apk" classes.dex lib/)

"${BUILD_TOOLS}/zipalign" -f -p 4 "${OUT_DIR}/unsigned.apk" "${OUT_DIR}/aligned.apk"

KEYSTORE="${SCRIPT_DIR}/debug.keystore"
if [[ ! -f "${KEYSTORE}" ]]; then
  keytool -genkeypair -v -keystore "${KEYSTORE}" -storepass android \
    -alias androiddebugkey -keypass android -keyalg RSA -keysize 2048 \
    -validity 10000 -dname "CN=Debug,O=Logos,C=US" >/dev/null 2>&1
fi

"${BUILD_TOOLS}/apksigner" sign \
  --ks "${KEYSTORE}" --ks-pass pass:android --key-pass pass:android \
  --out "${OUT_DIR}/pausetest.apk" "${OUT_DIR}/aligned.apk"

echo "==> Built ${OUT_DIR}/pausetest.apk"
ls -lh "${OUT_DIR}/pausetest.apk"
