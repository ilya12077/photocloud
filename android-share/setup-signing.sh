#!/usr/bin/env bash
set -euo pipefail
umask 077
repo=ilya12077/photocloud
secrets=$(gh secret list --repo "$repo")
if grep -q '^PHOTOCLOUD_SIGNING[[:space:]]' <<< "$secrets"; then
  echo 'Signing secret already exists. Refusing to replace it.' >&2
  exit 1
fi
dir="$HOME/.photocloud-signing"
mkdir -p "$dir"
cd "$dir"
if [[ ! -e key.p12 && ! -e password ]]; then
  openssl rand -hex 32 > password
  keytool -genkeypair -keystore key.p12 -storetype PKCS12 -storepass:file password -alias photocloud -keyalg RSA -keysize 3072 -validity 15000 -dname 'CN=PhotoCloud'
fi
keytool -list -keystore key.p12 -storepass:file password -alias photocloud
{ printf '%s:' "$(cat password)"; base64 < key.p12 | tr -d '\r\n'; } | gh secret set PHOTOCLOUD_SIGNING --repo "$repo"
echo "Keep an encrypted backup of $dir. Run Build PhotoCloud Share on feature/android-share-exif."
