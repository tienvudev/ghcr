#!/usr/bin/env bash
# Downloads Microsoft Web Deploy and unpacks msdeploy.exe into
# /opt/msdeploy/webdeploy. Runs in the user's container (postCreateCommand,
# or on first use of msdeploy), never at image build: Web Deploy's license
# only allows redistributing the MSI as a whole, so the published image must
# not contain the extracted files.
set -euo pipefail

MSI_URL="https://download.visualstudio.microsoft.com/download/pr/e1828da1-907a-46fe-a3cf-f3b9ea1c485c/035860f3c0d2bab0458e634685648385/webdeploy_amd64_en-us.msi"
MSI_SHA256="857e84efc3925440cb29dc585790c99e119f600b4c52edb4524b4799218b9771"
DEST=/opt/msdeploy/webdeploy

[[ -f "$DEST/msdeploy.exe" ]] && exit 0

echo "Fetching Microsoft Web Deploy..." >&2
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL -o "$tmp/webdeploy.msi" "$MSI_URL"
echo "$MSI_SHA256  $tmp/webdeploy.msi" | sha256sum -c --quiet -
(cd "$tmp" && msiextract webdeploy.msi >/dev/null)
cp -a "$tmp/.:x64/IIS/Microsoft Web Deploy V3/." "$DEST/"
echo "Web Deploy installed in $DEST" >&2
