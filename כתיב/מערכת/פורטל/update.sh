#!/bin/bash
# Updater (Mac). Called by "עדכון - מק.command" with the folder to update:
#   update.sh <folder>
# <folder> is a collection folder (has מערכת/project.json) or the drive root
# beside several of them. Downloads the latest published code from GitHub and
# copies it over the code only: נתונים, databases (*.sqlite) and the user's
# notes (kept in the home folder) are never touched, because the published
# code does not contain them and nothing outside the code folders is deleted.
# Everything runs inside main(): bash reads a script as it goes, and this file
# replaces itself while it runs.
REPO="NatiRonen/library-portal"
PORT=8780

main() {
  local target="${1:?usage: update.sh <folder>}" tmp remote src id local_v
  say() { printf '%s\n' "$*"; }
  done_msg() { say ""; say "$1"; osascript -e "display dialog \"$1\" buttons {\"אישור\"} default button 1 with title \"עדכון פורטל הספרייה\"" >/dev/null 2>&1; }
  fail() { done_msg "$1"; return 1; }

  # Collection folders to update: the target itself, or those beside it.
  local folders=()
  if [ -f "$target/מערכת/project.json" ]; then
    folders=("$target")
  else
    for d in "$target"/*/; do
      [ -f "$d/מערכת/project.json" ] && folders+=("${d%/}")
    done
  fi
  [ ${#folders[@]} -gt 0 ] || { fail "לא נמצאו תיקיות אוסף ליד קובץ העדכון."; return; }

  if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/api/projects"; then
    fail "התוכנה פתוחה כרגע. יש לסגור את חלון התוכנה ולהפעיל את העדכון שוב."; return
  fi

  say "בודק אם יש גרסה חדשה..."
  remote="$(curl -fsSL --max-time 20 "https://raw.githubusercontent.com/$REPO/main/VERSION?$(date +%s)" | tr -d '\r\n')" \
    || { fail "אין חיבור לשרת העדכונים. יש לבדוק את החיבור לאינטרנט ולנסות שוב."; return; }
  local outdated=0
  for f in "${folders[@]}"; do
    local_v="$(tr -d '\r\n' 2>/dev/null < "$f/מערכת/version.txt")"
    [ "$local_v" = "$remote" ] || outdated=1
  done
  if [ "$outdated" = 0 ]; then
    done_msg "יש לך כבר את הגרסה העדכנית ($remote)."; return
  fi

  say "מוריד את גרסה $remote..."
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  curl -fsSL --max-time 600 -o "$tmp/code.zip" "https://github.com/$REPO/archive/refs/heads/main.zip" \
    || { fail "ההורדה נכשלה. יש לנסות שוב מאוחר יותר."; return; }
  ditto -x -k "$tmp/code.zip" "$tmp/x" || { fail "קובץ העדכון פגום. יש לנסות שוב."; return; }
  src="$(find "$tmp/x" -mindepth 1 -maxdepth 1 -type d | head -1)"
  [ -f "$src/VERSION" ] || { fail "קובץ העדכון פגום. יש לנסות שוב."; return; }

  # exFAT keeps no owners or permissions: contents and times only.
  copy() { rsync -rt --exclude '._*' --exclude '.DS_Store' "$@"; }
  local n=0
  for f in "${folders[@]}"; do
    id="$(sed -n 's/.*"id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$f/מערכת/project.json" | head -1)"
    local from=""
    for c in "$src"/*/; do
      grep -q "\"id\"[[:space:]]*:[[:space:]]*\"$id\"" "$c/מערכת/project.json" 2>/dev/null && from="${c%/}"
    done
    [ -n "$from" ] || { say "דילוג: $(basename "$f") (לא נמצא בעדכון)"; continue; }
    say "מעדכן את $(basename "$f")..."
    # Pure code folders are mirrored, so removed files go too.
    for app in "$from"/*.app; do
      [ -d "$app" ] && copy --delete "$app/" "$f/$(basename "$app")/"
    done
    copy --delete "$from/מערכת/פורטל/web/" "$f/מערכת/פורטל/web/"
    # Everything else is added or replaced, never deleted (שרת holds databases).
    copy --exclude '*.app' --exclude 'web/' "$from/" "$f/"
    n=$((n + 1))
  done
  # Run from the drive root: also its launchers and the all-collections app.
  if [ ! -f "$target/מערכת/project.json" ]; then
    find "$src" -mindepth 1 -maxdepth 1 -type f ! -name 'VERSION' ! -name '.gitignore' -exec rsync -t {} "$target/" \;
    for app in "$src"/*.app; do
      [ -d "$app" ] && copy --delete "$app/" "$target/$(basename "$app")/"
    done
  fi
  find "$target" -maxdepth 3 -name '._*' -delete 2>/dev/null
  [ "$n" -gt 0 ] || { fail "לא עודכן דבר."; return; }
  done_msg "העדכון הושלם. הגרסה כעת: $remote"
}

main "$@"; exit
