# Sourced by the Mac launchers: finds a Python 3.9+, or installs a private one.
#
# The private copy goes to the user's own Library (no password, no Apple
# installer dialog, nothing written to the drive), from python-build-standalone:
# a self-contained Python that runs from any folder.

PY_HOME="$HOME/Library/Application Support/פורטל הספרייה/python"
PY_VER="3.12.8"
PY_TAG="20241206"

ok_py() { "$1" -c 'import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; }

find_python() {
  local c
  for c in "$PY_HOME/bin/python3" /opt/homebrew/bin/python3 /usr/local/bin/python3 \
           /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
    [ -x "$c" ] && ok_py "$c" && { printf '%s\n' "$c"; return 0; }
  done
  # Apple's /usr/bin/python3 only works once the Command Line Tools are in;
  # before that, running it pops up their installer. Ask xcode-select first.
  if xcode-select -p >/dev/null 2>&1 && ok_py /usr/bin/python3; then
    printf '%s\n' /usr/bin/python3; return 0
  fi
  return 1
}

install_python() {
  local arch tmp url rc
  case "$(uname -m)" in
    arm64)  arch=aarch64 ;;
    x86_64) arch=x86_64 ;;
    *) echo "סוג מעבד לא מוכר: $(uname -m)"; return 1 ;;
  esac
  url="https://github.com/astral-sh/python-build-standalone/releases/download/$PY_TAG/cpython-$PY_VER+$PY_TAG-$arch-apple-darwin-install_only.tar.gz"
  echo "מוריד את Python (כ-17MB, פעם אחת בלבד)…"
  tmp="$(mktemp -d)"
  curl -fL --progress-bar "$url" -o "$tmp/python.tar.gz" \
    && tar -xzf "$tmp/python.tar.gz" -C "$tmp" \
    && mkdir -p "$(dirname "$PY_HOME")" \
    && rm -rf "$PY_HOME" \
    && mv "$tmp/python" "$PY_HOME"
  rc=$?
  rm -rf "$tmp"
  [ $rc -eq 0 ] && ok_py "$PY_HOME/bin/python3"
}
