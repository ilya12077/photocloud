#!/usr/bin/env bash
set -euo pipefail
sdk="${ANDROID_HOME:?Set ANDROID_HOME}"
jar="$sdk/platforms/android-35/android.jar"
export PATH="$sdk/build-tools/35.0.0:$PATH"
umask 077
signing="${PHOTOCLOUD_SIGNING:-}"
unset PHOTOCLOUD_SIGNING
rm -f out/PhotoCloud.apk out/PhotoCloud-check.apk
mkdir -p out/classes
javac -encoding UTF-8 --release 8 -classpath "$jar" -d out/classes ShareActivity.java
d8 --min-api 29 --lib "$jar" --output out out/classes/ru/photocloud/share/*.class
aapt2 compile --dir res -o out/resources.zip
aapt2 link --version-code "$((3 + ${BUILD_NUMBER:-0}))" --replace-version out/resources.zip -I "$jar" --manifest AndroidManifest.xml -o out/base.apk
(cd out && zip -q -0 base.apk classes.dex)
zipalign -f 4 out/base.apk out/aligned.apk
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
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
grep -q "^application: .*label='Фотоклауд'.*icon='res/" out/badging.txt
grep -q "^launchable-activity: .*label='Фотоклауд'.*icon='res/" out/badging.txt
