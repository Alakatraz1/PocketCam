#!/usr/bin/env bash
# Optional developer script to rebuild PocketCam.apk and pocketcam_bridge from source.
# Normal users do NOT need to run this — prebuilt binaries are already included in bin/!
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 1. Auto-detect Android SDK
SDK_DIR="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-${HOME}/Android/Sdk}}"
if [[ ! -d "${SDK_DIR}" && -d "/opt/android-sdk" ]]; then
  SDK_DIR="/opt/android-sdk"
fi
if [[ ! -d "${SDK_DIR}" ]]; then
  echo "Error: Android SDK not found. Set ANDROID_HOME or use the prebuilt APK in bin/PocketCam.apk."
  exit 1
fi

# Prefer stable integer release SDKs over preview/beta SDKs (e.g., android-35 over android-37.0)
BUILD_TOOLS="$(ls -d "${SDK_DIR}/build-tools/"* 2>/dev/null | grep -E '/(3[456])\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1 || true)"
if [[ -z "${BUILD_TOOLS}" ]]; then
  BUILD_TOOLS="$(ls -d "${SDK_DIR}/build-tools/"* 2>/dev/null | grep -E '/[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1 || true)"
fi
if [[ -z "${BUILD_TOOLS}" ]]; then
  BUILD_TOOLS="$(ls -d "${SDK_DIR}/build-tools/"* 2>/dev/null | sort -V | tail -n 1 || true)"
fi

PLATFORM_DIR="$(ls -d "${SDK_DIR}/platforms/android-"* 2>/dev/null | grep -E '/android-[0-9]+$' | sort -V | tail -n 1 || true)"
if [[ -z "${PLATFORM_DIR}" ]]; then
  PLATFORM_DIR="$(ls -d "${SDK_DIR}/platforms/android-"* 2>/dev/null | sort -V | tail -n 1 || true)"
fi
ANDROID_JAR="${PLATFORM_DIR}/android.jar"
echo "Using Android SDK: ${PLATFORM_DIR##*/} | build-tools: ${BUILD_TOOLS##*/}"

if [[ -z "${BUILD_TOOLS}" || ! -f "${ANDROID_JAR}" ]]; then
  echo "Error: Android build-tools or platforms/android-* missing inside ${SDK_DIR}."
  exit 1
fi

# 2. Auto-detect JDK 17 or 21 (compatible with d8)
if [[ -z "${JAVA_HOME:-}" ]]; then
  for candidate in /usr/lib/jvm/java-17-openjdk* /usr/lib/jvm/java-21-openjdk* /usr/lib/jvm/default-java; do
    if [[ -x "${candidate}/bin/javac" ]]; then
      JAVA_HOME="${candidate}"
      break
    fi
  done
fi
export PATH="${JAVA_HOME:+${JAVA_HOME}/bin:}${PATH}"

BUILD_DIR="${ROOT_DIR}/build"
BIN_DIR="${ROOT_DIR}/bin"
DIST_DIR="${ROOT_DIR}/dist"

rm -rf "${BUILD_DIR}"
mkdir -p "${BUILD_DIR}/gen" "${BUILD_DIR}/classes" "${BUILD_DIR}/dex" "${BIN_DIR}" "${DIST_DIR}"

echo "[1/5] Compiling Android resources with aapt2 (${BUILD_TOOLS##*/})..."
"${BUILD_TOOLS}/aapt2" compile --dir "${ROOT_DIR}/android/res" -o "${BUILD_DIR}/res.zip"

"${BUILD_TOOLS}/aapt2" link \
  -o "${BUILD_DIR}/unsigned.apk" \
  -I "${ANDROID_JAR}" \
  --manifest "${ROOT_DIR}/android/AndroidManifest.xml" \
  --java "${BUILD_DIR}/gen" \
  "${BUILD_DIR}/res.zip"

echo "[2/5] Compiling Android Java sources..."
javac \
  --release 11 \
  -classpath "${ANDROID_JAR}" \
  -d "${BUILD_DIR}/classes" \
  $(find "${BUILD_DIR}/gen" "${ROOT_DIR}/android/src" -name "*.java")

jar cf "${BUILD_DIR}/classes.jar" -C "${BUILD_DIR}/classes" .

echo "[3/5] Converting bytecode to DEX with d8..."
"${BUILD_TOOLS}/d8" \
  --lib "${ANDROID_JAR}" \
  --min-api 29 \
  --output "${BUILD_DIR}/dex" \
  "${BUILD_DIR}/classes.jar"

python3 - "${BUILD_DIR}/unsigned.apk" "${BUILD_DIR}/dex/classes.dex" <<'PY'
import sys, zipfile
apk_path, dex_path = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(apk_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.write(dex_path, "classes.dex")
PY

echo "[4/5] Aligning and signing PocketCam.apk (APK Signature Scheme v2/v3)..."
"${BUILD_TOOLS}/zipalign" -f -p 4 "${BUILD_DIR}/unsigned.apk" "${BUILD_DIR}/aligned.apk"

KEYSTORE="${KEYSTORE_PATH:-${ROOT_DIR}/.pocketcam-dev.jks}"
if [[ ! -f "${KEYSTORE}" ]]; then
  keytool -genkeypair \
    -keystore "${KEYSTORE}" \
    -alias pocketcam \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 \
    -storepass pocketcam123 \
    -keypass pocketcam123 \
    -dname "CN=PocketCam, OU=OpenSource, O=PocketCam, L=Global, S=Global, C=US" >/dev/null 2>&1
fi

"${BUILD_TOOLS}/apksigner" sign \
  --v4-signing-enabled false \
  --ks "${KEYSTORE}" \
  --ks-key-alias pocketcam \
  --ks-pass pass:pocketcam123 \
  --key-pass pass:pocketcam123 \
  --out "${BIN_DIR}/PocketCam.apk" \
  "${BUILD_DIR}/aligned.apk"

"${BUILD_TOOLS}/apksigner" verify "${BIN_DIR}/PocketCam.apk"
cp -f "${BIN_DIR}/PocketCam.apk" "${DIST_DIR}/PocketCam.apk"

echo "[5/6] Compiling Linux C V4L2 Bridge (pocketcam_bridge)..."
gcc -O2 -Wall -Wextra -o "${BIN_DIR}/pocketcam_bridge" "${ROOT_DIR}/linux/pocketcam_bridge.c"
cp -f "${BIN_DIR}/pocketcam_bridge" "${DIST_DIR}/pocketcam_bridge"

NVCC_BIN="$(command -v nvcc || ls /usr/local/cuda*/bin/nvcc 2>/dev/null | head -n 1 || true)"
if [[ -n "${NVCC_BIN}" && -f "${ROOT_DIR}/linux/pocketcam_cuda.cu" ]]; then
  echo "[6/6] Compiling NVIDIA CUDA Astro Kernels (libpocketcam_cuda.so)..."
  CCBIN_FLAG=""
  if command -v clang++ >/dev/null 2>&1; then
    CCBIN_FLAG="-ccbin clang++"
  fi
  if "${NVCC_BIN}" -O3 ${CCBIN_FLAG} -allow-unsupported-compiler \
       -gencode arch=compute_86,code=sm_86 \
       -gencode arch=compute_86,code=compute_86 \
       --shared -Xcompiler -fPIC \
       -o "${BIN_DIR}/libpocketcam_cuda.so" "${ROOT_DIR}/linux/pocketcam_cuda.cu"; then
    cp -f "${BIN_DIR}/libpocketcam_cuda.so" "${DIST_DIR}/libpocketcam_cuda.so"
  else
    echo "Warning: CUDA compilation failed; Python CPU/OpenCV fallback remains active."
  fi
else
  echo "[6/6] nvcc not found — keeping prebuilt libpocketcam_cuda.so / CPU fallback."
fi

echo "Build complete:"
ls -lh "${BIN_DIR}/PocketCam.apk" "${BIN_DIR}/pocketcam_bridge" "${BIN_DIR}/libpocketcam_cuda.so" 2>/dev/null || ls -lh "${BIN_DIR}/PocketCam.apk" "${BIN_DIR}/pocketcam_bridge"
