#!/bin/sh
# Launch Extension Sharer on Linux or macOS (also works under WSL / Git Bash).
#   ./run.sh                 open the GUI
#   ./run.sh list            command line (see ./run.sh --help)
cd "$(dirname "$0")" || exit 1
for py in python3 python; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
    exec "$py" ext_sharer.py "$@"
  fi
done
echo "Python 3.8 or newer is required but was not found." >&2
case "$(uname -s)" in
  Darwin) echo "Install it with: brew install python   (or from https://www.python.org/downloads/)" >&2 ;;
  *)      echo "Install it with your package manager, e.g.: sudo apt install python3 python3-tk" >&2 ;;
esac
exit 1
