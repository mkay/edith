#!/usr/bin/env bash
# Download Monaco Editor, Emmet, terser, csso and marked into
# edith/data/monaco/. Whatever is already there is left alone; remove a file
# to fetch it again.
set -euo pipefail

MONACO_VERSION="0.52.2"
EMMET_VERSION="5.0.0"
TERSER_VERSION="5.51.2"
CSSO_VERSION="5.0.5"
MARKED_VERSION="18.4.4"
DATADIR="$(cd "$(dirname "$0")/.." && pwd)/edith/data/monaco"

TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT

mkdir -p "$DATADIR"

# fetch <package> <version> <path in package> <name in DATADIR>
fetch() {
    local dest="$DATADIR/$4"
    if [ -e "$dest" ]; then
        echo "$4 already present"
        return
    fi
    echo "Downloading $1@$2…"
    mkdir "$TMPDIR/$1"
    npm pack "$1@$2" --pack-destination "$TMPDIR/$1" >/dev/null 2>&1
    tar -xzf "$TMPDIR/$1"/*.tgz -C "$TMPDIR/$1"
    mv "$TMPDIR/$1/package/$3" "$dest"
}

fetch monaco-editor   "$MONACO_VERSION" min/vs                   vs
fetch emmet-monaco-es "$EMMET_VERSION"  dist/emmet-monaco.min.js emmet.js
# services/minifier.py runs these two under JavaScriptCore
fetch terser          "$TERSER_VERSION" dist/bundle.min.js       terser.js
fetch csso            "$CSSO_VERSION"   dist/csso.js             csso.js
# services/markdown_render.py likewise
fetch marked          "$MARKED_VERSION" lib/marked.umd.js        marked.js

echo "Done — $DATADIR"
