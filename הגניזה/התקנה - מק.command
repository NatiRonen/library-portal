#!/bin/bash
# התקנה — פעם ראשונה בכל מחשב. מכינה את מה שהתוכנה צריכה (Python) ובודקת שהכול תקין.
# אפשר להריץ שוב בכל זמן; אם הכול כבר מותקן, היא רק בודקת.
cd "$(dirname "$0")" || exit 1
PORTAL="$PWD/מערכת/פורטל"

say() { printf '%s\n' "$*"; }
end() { say ""; say "$*"; read -r -p "הקש Enter לסגירה " _; exit "${2:-0}"; }

[ -f "$PORTAL/hub.py" ] || end "לא נמצאה התיקייה 'מערכת' ליד הקובץ הזה. יש להשאיר את הקובץ בתוך תיקיית האוסף." 1
# shellcheck source=/dev/null
. "$PORTAL/python-mac.sh"

# Files copied from the internet or another Mac may carry the "downloaded"
# flag, which makes macOS refuse to open the launchers. Clear it here, once.
xattr -dr com.apple.quarantine "$PWD" "$PWD/.." 2>/dev/null

say "התקנה — $(basename "$PWD")"
say "=================="
say ""
say "1. Python"
if PY="$(find_python)"; then
  say "   כבר מותקן: $("$PY" -c 'import sys; print(sys.version.split()[0])')"
else
  say "   לא נמצא במחשב — מתקין עותק פרטי (דורש חיבור לאינטרנט הפעם)."
  install_python || end "ההתקנה נכשלה. בדקו את החיבור לאינטרנט ונסו שוב." 1
  PY="$(find_python)" || end "ההתקנה נכשלה." 1
  say "   הותקן."
fi

say ""
say "2. בדיקת התוכנה"
"$PY" "$PORTAL/hub.py" --help >/dev/null 2>&1 || end "   הבדיקה נכשלה — ייתכן שקבצים בתיקייה 'מערכת' חסרים." 1
say "   תקין."

say ""
say "3. חלון התוכנה"
if "$PY" "$PORTAL/desktop.py" --check-gui >/dev/null 2>&1; then
  say "   כבר מותקן."
elif "$PY" "$PORTAL/desktop.py" --install-gui; then
  say "   הותקן."
else
  say "   לא הותקן — התוכנה תיפתח בדפדפן במקום בחלון משלה."
fi

end "ההתקנה הושלמה. מעכשיו פותחים בלחיצה כפולה על '$(basename "$PWD")'."
