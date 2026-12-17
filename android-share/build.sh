#!/usr/bin/env bash
set -euo pipefail
sdk="${ANDROID_HOME:?Set ANDROID_HOME}"
jar="$sdk/platforms/android-35/android.jar"
export PATH="$sdk/build-tools/35.0.0:$PATH"
mkdir -p out/classes
javac -encoding UTF-8 -source 8 -target 8 -bootclasspath "$jar" -d out/classes ShareActivity.java
d8 --min-api 29 --lib "$jar" --output out out/classes/ru/photocloud/share/*.class
aapt2 link -I "$jar" --manifest AndroidManifest.xml -o out/base.apk
(cd out && zip -q -0 base.apk classes.dex)
zipalign -f 4 out/base.apk out/aligned.apk
if [[ ! -f out/test.jks ]]; then
  keytool -genkeypair -keystore out/test.jks -alias test -storepass android -keypass android -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=PhotoCloud Test"
fi
apksigner sign --ks out/test.jks --ks-pass pass:android --out out/PhotoCloud.apk out/aligned.apk
apksigner verify --verbose out/PhotoCloud.apk
