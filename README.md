# איתור תיקיות כפולות עם אישור אנושי (Claude Agent SDK)

אותו סוכן כמו בגרסת LangGraph, ממומש עם Claude Agent SDK.
הסריקה, ההשוואה, הבדיקות לפני מחיקה, סל המחזור ויומן הפעולות לא השתנו (`scanner.py`, `actions.py`).

## איך זה עובד

- `cli.py` סורק את התיקיות ומתחיל סוכן מנהל. הוא מעביר כל קבוצה לתת-סוכן (`judge`) שמחזיר JSON עם ההמלצה.
- לסוכן שני כלים בלבד (שרת MCP פנימי, בלי כלי קבצים או shell):
  - `next_item`: מחזיר את הקבוצה הבאה לשיפוט. פריטי ZIP ותיקיות ריקות מטופלים בתוך הכלי, ישירות מול המשתמשת.
  - `review_group`: הסוכן שולח verdict, ביטחון, נימוק ו-keep. הקוד בודק אותם, מציג למשתמשת, ורק אחרי ההחלטה שלה מוחק.
- **הסוכן לא יכול למחוק בעצמו.** המחיקה היא קוד Python שרץ אחרי אישור, עם אותן בדיקות כמו בגרסה הקודמת.
- פלט לא תקין מהסוכן מוחזר אליו כשגיאה כדי שיתקן. אחרי שני כשלים הקבוצה מוצגת בלי המלצה.
- המצב נשמר ב-`runs/<id>.json` אחרי כל פעולה, ואפשר להמשיך עם `--run`.

## התקנה והרצה

```
python -m venv .venv
.venv\Scripts\activate
pip install claude-agent-sdk send2trash python-dotenv pytest streamlit
streamlit run app.py
python cli.py <נתיב>   # או בטרמינל
python cli.py --run <מזהה הרצה>
python -m pytest
```

נדרשת התחברות ל-Claude (`claude login`) או `ANTHROPIC_API_KEY` ב-`.env`.
המודל נקבע ב-`config.py` (`CLAUDE_MODEL`).

## מה לא הועבר


"# duplicate-finder-with-sdk" 
