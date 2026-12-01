#!/bin/sh
# macOS: double-click this file in Finder to open Extension Sharer.
# (First time only: right-click > Open, since it is not signed.)
sh "$(dirname "$0")/run.sh" "$@"
status=$?
if [ "$status" -ne 0 ]; then
  echo
  echo "Extension Sharer exited with an error. Press Return to close."
  read -r _
fi
exit "$status"
