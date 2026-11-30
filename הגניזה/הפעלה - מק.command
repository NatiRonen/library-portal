#!/bin/bash
# הפעלה — לחיצה כפולה פותחת את האוסף בדפדפן. סגירת החלון הזה עוצרת אותו.
# אם זו הפעם הראשונה במחשב הזה, ההתקנה נעשית קודם, לבד.
cd "$(dirname "$0")" || exit 1
PORTAL="$PWD/מערכת/פורטל"
ID="genizah"
PORT=8780
URL="http://127.0.0.1:$PORT/p/$ID/"

say() { printf '%s\n' "$*"; }
end() { say ""; say "$*"; read -r -p "הקש Enter לסגירה " _; exit 1; }

[ -f "$PORTAL/hub.py" ] || end "לא נמצאה התיקייה 'מערכת' ליד הקובץ הזה. יש להשאיר את הקובץ בתוך תיקיית האוסף."

# Already open (from this folder or another)? Just show this collection.
if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/api/projects"; then
  say "כבר פתוח."; open "$URL"; exit 0
fi

# shellcheck source=/dev/null
. "$PORTAL/python-mac.sh"
if ! PY="$(find_python)"; then
  say "הפעלה ראשונה במחשב הזה — מתקין את Python…"
  install_python && PY="$(find_python)" \
    || end "ההתקנה נכשלה. בדקו את החיבור לאינטרנט, או הריצו את 'התקנה - מק'."
fi

say "פותח… (בפעם הראשונה זה יכול לקחת דקה)"
say "יש להשאיר את החלון הזה פתוח ברקע. סגירתו עוצרת את התוכנה."
say ""
"$PY" -u "$PORTAL/hub.py" --port "$PORT" --start "$ID" --open-project "$ID" --open
end "התוכנה נעצרה."
