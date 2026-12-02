#!/bin/bash
# Updater (Mac). Called by "עדכון - מק.command" with the folder to update:
#   update.sh <folder>
# <folder> is a collection folder (has מערכת/project.json) or the drive root
# beside several of them. Shows the installed version and the published ones
# (newest first, the newest preselected), then downloads the chosen version
# from GitHub and copies it over the code only: נתונים, databases (*.sqlite)
# and the user's notes (kept on the drive in 'הערות ומאגרים') are never touched, because
# the published code does not contain them and nothing outside the pure code
# folders is deleted. Choosing an older version goes back to it the same way.
# Everything runs inside main(): bash reads a script as it goes, and this file
# replaces itself while it runs.
REPO="NatiRonen/library-portal"
PORT=8780

# The version list as a dialog. Prints the chosen version, or nothing.
choose() {   # versions.json-text  installed
  osascript -l JavaScript - "$1" "$2" <<'JXA' 2>/dev/null
function run(argv) {
  const app = Application.currentApplication();
  app.includeStandardAdditions = true;
  let vs = [];
  try { vs = JSON.parse(argv[0]); } catch (e) {}
  if (!vs.length) return "";
  const cur = argv[1];
  const label = (v, i) => v.version + (i === 0 ? "  (החדשה ביותר)" : "") +
    (v.version === cur ? "  (מותקנת)" : "") + (v.note ? "  —  " + v.note : "");
  const items = vs.map(label);
  const head = cur ? "הגרסה המותקנת: " + cur : "הגרסה המותקנת אינה ידועה";
  const tail = cur === vs[0].version ? "יש לך את הגרסה החדשה ביותר." : "יש גרסה חדשה.";
  const r = app.chooseFromList(items, {
    withTitle: "עדכון פורטל הספרייה",
    withPrompt: head + "\n" + tail + "\n\nבחר גרסה להתקנה:",
    defaultItems: [items[0]], okButtonName: "התקן", cancelButtonName: "ביטול" });
  if (!r) return "";
  return vs[items.indexOf(r[0])].version;
}
JXA
}

main() {
  local target="${1:?usage: update.sh <folder>}" tmp list latest want src id cur
  say() { printf '%s\n' "$*"; }
  done_msg() { say ""; say "$1"; osascript -e "display dialog \"$1\" buttons {\"אישור\"} default button 1 with title \"עדכון פורטל הספרייה\"" >/dev/null 2>&1; }
  fail() { done_msg "$1"; return 1; }
  ver() { tr -d '\r\n' 2>/dev/null < "$1/מערכת/version.txt"; }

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

  # Installed: the folders' common version, or nothing if they differ.
  cur="$(ver "${folders[0]}")"
  for f in "${folders[@]}"; do [ "$(ver "$f")" = "$cur" ] || cur=""; done

  say "בודק אילו גרסאות קיימות..."
  local raw="https://raw.githubusercontent.com/$REPO/main"
  latest="$(curl -fsSL --max-time 20 "$raw/VERSION?$(date +%s)" | tr -d '\r\n')" \
    || { fail "אין חיבור לשרת העדכונים. יש לבדוק את החיבור לאינטרנט ולנסות שוב."; return; }
  list="$(curl -fsSL --max-time 20 "$raw/versions.json?$(date +%s)")" \
    || list="[{\"version\":\"$latest\",\"note\":\"\"}]"
  want="$(choose "$list" "$cur")"
  [ -n "$want" ] || { say "בוטל."; return; }
  if [ "$want" = "$cur" ]; then
    done_msg "גרסה $want כבר מותקנת."; return
  fi

  say "מוריד את גרסה $want..."
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  curl -fsSL --max-time 600 -o "$tmp/code.zip" "https://github.com/$REPO/archive/refs/tags/v$want.zip" \
    || { [ "$want" = "$latest" ] && curl -fsSL --max-time 600 -o "$tmp/code.zip" "https://github.com/$REPO/archive/refs/heads/main.zip"; } \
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
    [ -n "$from" ] || { say "דילוג: $(basename "$f") (לא נמצא בגרסה הזו)"; continue; }
    say "מעדכן את $(basename "$f")..."
    # Pure code folders are mirrored, so removed files go too.
    for app in "$from"/*.app; do
      [ -d "$app" ] && copy --delete "$app/" "$f/$(basename "$app")/"
    done
    copy --delete "$from/מערכת/פורטל/web/" "$f/מערכת/פורטל/web/"
    # Everything else is added or replaced, never deleted (שרת holds databases).
    copy --exclude '*.app' --exclude 'web/' "$from/" "$f/"
    # Kept hidden, so it is not deleted or moved by accident (build.sh).
    chflags hidden "$f/מערכת" 2>/dev/null
    n=$((n + 1))
  done
  # Run from the drive root: also its launchers and the all-collections app.
  if [ ! -f "$target/מערכת/project.json" ]; then
    find "$src" -mindepth 1 -maxdepth 1 -type f ! -name 'VERSION' ! -name 'versions.json' ! -name '.gitignore' \
      -exec rsync -t {} "$target/" \;
    for app in "$src"/*.app; do
      [ -d "$app" ] && copy --delete "$app/" "$target/$(basename "$app")/"
    done
  fi
  find "$target" -maxdepth 3 -name '._*' -delete 2>/dev/null
  [ "$n" -gt 0 ] || { fail "לא עודכן דבר."; return; }
  done_msg "העדכון הושלם. הגרסה המותקנת כעת: $want"
}

main "$@"; exit
