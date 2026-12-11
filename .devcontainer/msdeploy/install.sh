#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
apt-get update
# mono-runtime (~63 MB) is enough for msdeploy.exe; mono-complete is ~200 MB.
# msitools unpacks the Web Deploy MSI, which is fetched in the user's
# container after build (see fetch-webdeploy.sh), not baked into the image.
apt-get install -y --no-install-recommends mono-runtime msitools bash-completion ca-certificates curl

# Python for the auth proxy. Prefer the python feature's interpreter; fall
# back to the distro's.
PYTHON=/usr/local/python/current/bin/python3
if [[ ! -x "$PYTHON" ]]; then
  apt-get install -y --no-install-recommends python3 python3-venv
  PYTHON=/usr/bin/python3
fi
rm -rf /var/lib/apt/lists/*

"$PYTHON" -m venv /opt/msdeploy/venv
/opt/msdeploy/venv/bin/pip install --no-cache-dir --disable-pip-version-check --quiet pyspnego
/opt/msdeploy/venv/bin/pip uninstall --yes --quiet pip

# Empty target for Web Deploy, writable by the container user who fetches it.
install -d -o "${_REMOTE_USER:-root}" /opt/msdeploy/webdeploy

here="$(dirname "$0")"
install -m 0755 "$here/fetch-webdeploy.sh" /opt/msdeploy/fetch-webdeploy.sh
install -m 0755 "$here/msdeploy.py" /usr/local/bin/msdeploy
install -m 0644 "$here/msdeploy.bash-completion" /usr/share/bash-completion/completions/msdeploy
