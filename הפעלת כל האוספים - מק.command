#!/bin/bash
# הפעלת כל האוספים — פותחת את מסך הבית שמציג את כל תיקיות האוספים שליד הקובץ הזה.
# סגירת החלון הזה עוצרת את התוכנה.
cd "$(dirname "$0")" || exit 1
ROOT="$PWD"
PORT=8780
URL="http://127.0.0.1:$PORT/"

say() { printf '%s\n' "$*"; }
end() { say ""; say "$*"; read -r -p "הקש Enter לסגירה " _; exit 1; }

PORTAL=""
for d in "$ROOT"/*/מערכת/פורטל; do
  [ -f "$d/hub.py" ] && { PORTAL="$d"; break; }
done
[ -n "$PORTAL" ] || end "לא נמצאו תיקיות אוספים ליד הקובץ הזה."

if curl -s -o /dev/null --max-time 2 "${URL}api/projects"; then
  say "כבר פתוח."; open "$URL"; exit 0
fi

# shellcheck source=/dev/null
. "$PORTAL/python-mac.sh"
if ! PY="$(find_python)"; then
  say "הפעלה ראשונה במחשב הזה — מתקין את Python…"
  install_python && PY="$(find_python)" \
    || end "ההתקנה נכשלה. בדקו את החיבור לאינטרנט, או הריצו 'התקנה - מק' באחת התיקיות."
fi

say "פותח את כל האוספים… (בפעם הראשונה זה יכול לקחת דקה)"
say "יש להשאיר את החלון הזה פתוח ברקע. סגירתו עוצרת את התוכנה."
say ""
"$PY" -u "$PORTAL/hub.py" --port "$PORT" --root "$ROOT" --open
end "התוכנה נעצרה."
