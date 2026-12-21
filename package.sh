#!/bin/bash
# Build an update package: dist/LocalLLMProxy-<version>-<date>.zip. It never contains config/config.json or .env,
# so unzipping it over an existing folder (direct or Docker install) keeps them. Then tell the agent on that machine
# to follow docs/UPDATING.md.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$DIR/app/proxy.py")
mkdir -p "$DIR/dist"
ZIP="$DIR/dist/LocalLLMProxy-$VERSION-$(date +%Y%m%d).zip"
rm -f "$ZIP"
(cd "$DIR" && zip -qr "$ZIP" app config/config.example.json install.sh uninstall.sh package.sh \
   Dockerfile docker-compose.yml .dockerignore .gitattributes .gitignore .env.example \
   README.md LICENSE CHANGELOG.md docs tools \
   -x '*/__pycache__/*' '*.pyc' '*/.DS_Store' '.DS_Store')
echo "Update package: $ZIP"
