#!/bin/bash
# עדכון — לחיצה כפולה מורידה את הגרסה העדכנית של התוכנה מהאינטרנט.
# מעדכן רק את קבצי התוכנה; הנתונים וההערות שלך לא נוגעים.
# The whole script is one block: the update replaces this file while it runs.
{
  cd "$(dirname "$0")" || exit 1
  UPD=""
  for f in "$PWD/מערכת/פורטל/update.sh" "$PWD"/*/מערכת/פורטל/update.sh; do
    [ -f "$f" ] && { UPD="$f"; break; }
  done
  if [ -z "$UPD" ]; then
    echo "לא נמצאה התיקייה 'מערכת' ליד הקובץ הזה."
  else
    # Run a copy: the original is replaced during the update.
    cp "$UPD" "${TMPDIR:-/tmp}/portal-update.sh"
    bash "${TMPDIR:-/tmp}/portal-update.sh" "$PWD"
  fi
  echo ""
  read -r -p "הקש Enter לסגירה " _
  exit
}
