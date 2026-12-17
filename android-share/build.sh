#!/usr/bin/env bash
set -euo pipefail
sdk="${ANDROID_HOME:?Set ANDROID_HOME}"
jar="$sdk/platforms/android-35/android.jar"
export PATH="$sdk/build-tools/35.0.0:$PATH"
mkdir -p out/classes
javac -encoding UTF-8 --release 8 -classpath "$jar" -d out/classes ShareActivity.java
d8 --min-api 29 --lib "$jar" --output out out/classes/ru/photocloud/share/*.class
aapt2 compile --dir res -o out/resources.zip
aapt2 link out/resources.zip -I "$jar" --manifest AndroidManifest.xml -o out/base.apk
(cd out && zip -q -0 base.apk classes.dex)
zipalign -f 4 out/base.apk out/aligned.apk
if [[ ! -f out/test.jks ]]; then
  keytool -genkeypair -keystore out/test.jks -alias test -storepass android -keypass android -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=PhotoCloud Test"
fi
apksigner sign --ks out/test.jks --ks-pass pass:android --out out/PhotoCloud.apk out/aligned.apk
apksigner verify --verbose out/PhotoCloud.apk

aapt2 dump badging out/PhotoCloud.apk > out/badging.txt
grep -E '^(application:|launchable-activity:)' out/badging.txt
grep -q "^application: .*label='Фотоклауд'.*icon='res/" out/badging.txt
grep -q "^launchable-activity: .*label='Фотоклауд'.*icon='res/" out/badging.txt
