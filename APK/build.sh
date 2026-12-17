#!/usr/bin/env bash
set -euo pipefail
if [[ -n "${JAVA_HOME_17_X64:-}" ]]; then
  export JAVA_HOME="$JAVA_HOME_17_X64"
  export PATH="$JAVA_HOME/bin:$PATH"
fi
sdk="${ANDROID_HOME:?Set ANDROID_HOME}"
jar="$sdk/platforms/android-35/android.jar"
export PATH="$sdk/build-tools/35.0.0:$PATH"
umask 077
signing="${PHOTOCLOUD_SIGNING:-}"
unset PHOTOCLOUD_SIGNING
rm -f out/PhotoCloud.apk out/PhotoCloud-check.apk
mkdir -p out
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/src/main/java"
cp ShareActivity.java UpdateActivity.java SyncActivity.java Channels.java "$tmp/src/main/java/"
cp -r AndroidManifest.xml res "$tmp/src/main/"
cp build.gradle settings.gradle "$tmp/"
echo android.useAndroidX=true > "$tmp/gradle.properties"
curl -fsSL --retry 3 https://services.gradle.org/distributions/gradle-8.11.1-bin.zip -o "$tmp/gradle.zip"
echo "f397b287023acdba1e9f6fc5ea72d22dd63669d59ed4a289a29b1a76eee151c6  $tmp/gradle.zip" | sha256sum -c -
unzip -q "$tmp/gradle.zip" -d "$tmp"
"$tmp/gradle-8.11.1/bin/gradle" --no-daemon -p "$tmp" assembleRelease
cp "$tmp"/build/outputs/apk/release/*-unsigned.apk out/aligned.apk
apk=out/PhotoCloud-check.apk
if [[ -n "$signing" ]]; then
  [[ "$signing" == *:* ]] || exit 1
  export KS_PASSWORD="${signing%%:*}"
  printf '%s' "${signing#*:}" | base64 -d > "$tmp/key.p12"
  apk=out/PhotoCloud.apk
else
  echo '::warning::Verification only. Configure PHOTOCLOUD_SIGNING for release builds.'
  export KS_PASSWORD=android
  keytool -genkeypair -keystore "$tmp/key.p12" -storetype PKCS12 -alias photocloud -storepass:env KS_PASSWORD -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=PhotoCloud Check"
fi
unset signing
apksigner sign --ks "$tmp/key.p12" --ks-key-alias photocloud --ks-pass env:KS_PASSWORD --out "$apk" out/aligned.apk
unset KS_PASSWORD
apksigner verify --verbose --print-certs "$apk"

aapt2 dump badging "$apk" > out/badging.txt
grep -E '^(application:|launchable-activity:)' out/badging.txt
grep -q "^application: .*label='PhotoCloud'.*icon='res/" out/badging.txt
grep -q "^launchable-activity: .*label='PhotoCloud'.*icon='res/" out/badging.txt
