#!/usr/bin/env bash
# tracker_vault.sh -- keeps the private applications tracker out of the
# public repo.
#
#   open  decrypts tracker/applications.db.enc into tracker/applications.db
#         (gitignored), then moves any applications still sitting in the
#         public tracker/jobs.db into it.
#   seal  encrypts tracker/applications.db back into the .enc file, only
#         when its content actually changed (AES-256 with a fresh salt gives
#         new bytes every time, which would mean a commit every run).
#
# The key is the TRACKER_KEY environment variable (a GitHub secret in CI,
# your password manager locally). Without it both commands do nothing and
# say so: nothing is moved out of jobs.db, so nothing can be lost. A key
# that cannot decrypt the file is an error, because sealing a fresh database
# with it would overwrite the real one.
set -euo pipefail

PLAIN="${APPLICATIONS_DB_PATH:-tracker/applications.db}"
SEALED="${PLAIN}.enc"
ITER=200000
PYTHON="${PYTHON:-python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

crypt() {  # crypt <-e|-d> <in> <out>
  openssl enc "$1" -aes-256-cbc -pbkdf2 -iter "$ITER" -md sha256 \
    -pass env:TRACKER_KEY -in "$2" -out "$3"
}

have_key() {
  if [ -z "${TRACKER_KEY:-}" ]; then
    echo "::warning::TRACKER_KEY not configured -- applications tracker not $1. Applications recorded in this run are not kept."
    return 1
  fi
}

case "${1:-}" in
  open)
    have_key opened || exit 0
    mkdir -p "$(dirname "$PLAIN")"
    if [ -f "$SEALED" ]; then
      if ! crypt -d "$SEALED" "$PLAIN" 2>/dev/null; then
        rm -f "$PLAIN"
        echo "::error::Could not decrypt $SEALED -- TRACKER_KEY is not the key it was sealed with. Stopping so a fresh tracker cannot overwrite it."
        exit 1
      fi
      echo "Opened $PLAIN"
    fi
    APPLICATIONS_DB_PATH="$PLAIN" "$PYTHON" "$SCRIPT_DIR/tracker_updater.py" migrate
    ;;
  seal)
    have_key sealed || exit 0
    if [ ! -f "$PLAIN" ]; then
      echo "No $PLAIN to seal"
      exit 0
    fi
    if [ -f "$SEALED" ]; then
      current="$(mktemp)"
      if crypt -d "$SEALED" "$current" 2>/dev/null && cmp -s "$current" "$PLAIN"; then
        rm -f "$current"
        echo "Applications tracker unchanged"
        exit 0
      fi
      rm -f "$current"
    fi
    crypt -e "$PLAIN" "$SEALED.tmp"
    mv "$SEALED.tmp" "$SEALED"
    echo "Sealed $SEALED"
    ;;
  *)
    echo "usage: $0 open|seal" >&2
    exit 2
    ;;
esac
