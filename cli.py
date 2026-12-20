"""Run the agent in the terminal.

Usage:
    python cli.py PATH [PATH ...]     Start a new run
    python cli.py --run ID            Continue a stopped run
"""

import argparse
import asyncio
import sys

from dotenv import load_dotenv

import scanner
from agent import Run, format_size, run_agent

VERDICT_LABELS = {"identical": "זהות", "copy_with_changes": "עותק עם שינויים", "different": "שונות"}


# קריאת שורה מהמשתמשת
def ask(prompt: str) -> str:
    return input(prompt).strip()


# הצגת קבוצת כפילויות וקריאת ההחלטה (מחיקה, קבצים משותפים או דילוג)
def ask_duplicate(payload: dict) -> dict:
    group = payload["item"]
    print(f"\n=== קבוצה {group['id']}: {len(group['members'])} תיקיות | "
          f"חפיפה {group['jaccard'] * 100:.0f}% | הכלה {group['containment'] * 100:.0f}% ===")
    for m in group["members"]:
        print(f"  {m['id']}  {m['path']}\n     {format_size(m['size_bytes'])} | {m['file_count']} קבצים | "
              f"שינוי אחרון: {m['latest_modified']}")
        if m.get("project"):
            print(f"     בתוך פרויקט: {m['project']}")
        for other, info in m.get("shared_with", {}).items():
            print(f"     {info['count']} קבצים משותפים עם {other} ({format_size(info['size_bytes'])})")
        if m["unique_count"]:
            print(f"     קבצים ייחודיים ({m['unique_count']}) - יימחקו אם תמחקי תיקייה זו:")
            for u in m["unique_files"][:10]:
                print(f"       - {u['relative_path']} ({format_size(u['size_bytes'])})")
    rec = payload["recommendation"]
    if rec is None:
        print("  לא התקבלה המלצה מהמערכת")
    else:
        print(f"  המלצה: {VERDICT_LABELS[rec['verdict']]} (ביטחון {rec['confidence']:.2f}) | "
              f"לשמור: {', '.join(rec['keep'])}\n  נימוק: {rec['reason']}")
        if payload["low_confidence"]:
            print("  !!! המערכת לא בטוחה, כדאי לבדוק !!!")
    if payload["blocked_reason"]:
        print(f"  {payload['blocked_reason']}")
        while ask("  פקודה [s = דלג]: ").lower() != "s":
            print("  אפשר רק לדלג על הקבוצה הזו.")
        return {"action": "skip"}
    members = {m["id"]: m["path"] for m in group["members"]}
    shared = "x A B = מחק מ-A רק קבצים שקיימים גם ב-B | " if payload["shared_allowed"] else ""
    while True:
        answer = ask(f"  פקודה [d A,B = מחק את המסומנים | {shared}s = דלג]: ")
        parts = answer.upper().split()
        if answer.lower() == "s":
            return {"action": "skip"}
        if payload["shared_allowed"] and len(parts) == 3 and parts[0] == "X":
            return {"action": "delete_shared", "from": parts[1], "keep_in": parts[2]}
        if answer.lower().startswith("d "):
            ids = [i.strip().upper() for i in answer[2:].split(",") if i.strip()]
            if ids and all(i in members for i in ids) and len(set(ids)) < len(members):
                return {"action": "delete", "paths": [members[i] for i in ids]}
        print("  פקודה לא תקינה. יש לבחור מזהים קיימים, ולא את כל התיקיות בקבוצה.")


# הצגת פריט ZIP וקריאת ההחלטה
def ask_zip(payload: dict) -> dict:
    z = payload["item"]
    print(f"\n=== ZIP {z['id']}: {'חולץ במלואו' if z['fully_extracted'] else 'חולץ חלקית'} ===")
    print(f"  ZIP:     {z['zip_path']} ({format_size(z['zip_size_bytes'])}, {z['zip_file_count']} קבצים)")
    print(f"  תיקייה:  {z['folder_path']} ({format_size(z['folder_size_bytes'])}, {z['folder_file_count']} קבצים)")
    if z["missing_files"]:
        print("  אזהרה: הקבצים הבאים חסרים בתיקייה ויאבדו אם ה-ZIP יימחק:")
        print("\n".join(f"    - {name}" for name in z["missing_files"]))
    commands = {"z": "delete_zip", "f": "delete_folder", "s": "skip"}
    while (answer := ask("  פקודה [z = מחק את ה-ZIP | f = מחק את התיקייה | s = דלג]: ").lower()) not in commands:
        print("  פקודה לא תקינה.")
    return {"action": commands[answer]}


# הצגת התיקיות הריקות וקריאת הבחירה
def ask_empty_folders(payload: dict) -> dict:
    folders = payload["folders"]
    print(f"\n=== תיקיות ריקות ({len(folders)}) ===")
    print("\n".join(f"  {n}. {path}" for n, path in enumerate(folders, start=1)))
    while True:
        answer = ask("  פקודה [מספרים מופרדים בפסיק | all = בחר הכל | s = אל תמחק]: ").lower()
        if answer == "s":
            return {"delete": []}
        if answer == "all":
            return {"delete": list(folders)}
        try:
            numbers = {int(n) for n in answer.split(",") if n.strip()}
        except ValueError:
            numbers = set()
        if numbers and all(1 <= n <= len(folders) for n in numbers):
            return {"delete": [folders[n - 1] for n in sorted(numbers)]}
        print("  פקודה לא תקינה.")


# הדפסת הסיכום בסוף ההרצה
def print_summary(s: dict) -> None:
    print(f"\n=== סיכום ===\n  פריטים שנבדקו: {s['reviewed']}\n  נמחקו (לסל המחזור): {s['deleted']}\n"
          f"  דולגו: {s['skipped']}\n  סווגו כשונים: {s['classified_different']}")
    if s["shared_files_deleted"]:
        print(f"  קבצים משותפים שנמחקו (בלי התיקייה): {s['shared_files_deleted']}")
    if s["skipped_cross_project"]:
        print(f"  קבוצות בין פרויקטים שונים שלא הוצגו: {s['skipped_cross_project']} (להצגה: --include-cross-project)")
    print(f"  מקום שהתפנה: {format_size(s['freed_bytes'])}\n  אזהרות ({len(s['warnings'])}):")
    print("\n".join(f"    - {w}" for w in s["warnings"]) + f"\n  יומן פעולות: {s['log_file']}")


# נקודת הכניסה: הרצה חדשה עם נתיבים או המשך עם --run
def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    parser = argparse.ArgumentParser(description="איתור תיקיות כפולות (Claude Agent SDK)")
    parser.add_argument("paths", nargs="*", help="תיקיות לסריקה")
    parser.add_argument("--run", help="מזהה הרצה קיימת להמשך")
    parser.add_argument("--include-cross-project", action="store_true",
                        help="הצג גם כפילויות שכל החברים בהן בפרויקטים שונים")
    args = parser.parse_args()
    handlers = {"duplicate": ask_duplicate, "zip": ask_zip, "empty_folders": ask_empty_folders}

    if args.run:
        run = Run.load(args.run, handlers)
    else:
        if not args.paths:
            parser.error("יש לציין לפחות תיקייה אחת לסריקה, או --run להמשך הרצה")
        if errors := [e for e in map(scanner.validate_root, args.paths) if e]:
            sys.exit("\n".join(errors))
        print("סורק... (זה עשוי לקחת זמן)")
        run = Run.new(args.paths, handlers, args.include_cross_project)
        run.save()
    print(f"מזהה הרצה: {run.state['id']}  (להמשך אחרי עצירה: python cli.py --run {run.state['id']})")
    try:
        summary = asyncio.run(run_agent(run))
    except (KeyboardInterrupt, EOFError):
        summary = None
    if summary:
        print_summary(summary)
    else:
        print(f"\nההרצה נשמרה; להמשך: python cli.py --run {run.state['id']}")


if __name__ == "__main__":
    main()
