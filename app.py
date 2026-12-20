"""Streamlit interface (Hebrew, right-to-left) for the Claude Agent SDK version.

Run:  streamlit run app.py

The agent runs in a background thread. When it needs a decision, its tool waits (see Controller)
while this page shows the card. Every decision button carries the id of the question it was
rendered for, so a double click, a stale page or a refresh never answers twice.
"""

import html
import os
import queue
import threading
import time
import uuid
import asyncio

import streamlit as st
from dotenv import load_dotenv

import config
import scanner
from agent import Run, run_agent
from cli import VERDICT_LABELS, format_size

load_dotenv()
NO_RECOMMENDATION_MESSAGE = "לא התקבלה המלצה מהמערכת"

st.set_page_config(page_title="איתור תיקיות כפולות", page_icon="🗂️", layout="wide")

RTL_CSS = """
<style>
.stApp, [data-testid="stSidebar"], [data-testid="stMarkdownContainer"],
[data-testid="stExpander"], [data-testid="stAlert"], [data-testid="stMetric"] {
    direction: rtl; text-align: right;
}
[data-testid="stSlider"], textarea, input { direction: ltr; }
[data-testid="stWidgetLabel"] { direction: rtl; text-align: right; }
table.rtl-table { direction: rtl; width: 100%; border-collapse: collapse; margin-bottom: 1rem; }
table.rtl-table th, table.rtl-table td {
    text-align: right; padding: 6px 10px; border-bottom: 1px solid rgba(128, 128, 128, 0.3);
}
.ltr { direction: ltr; unicode-bidi: isolate; display: inline-block; }
ul.rtl-list { direction: rtl; text-align: right; padding-right: 1.2rem; }
</style>
"""

PATH_INSTRUCTIONS = (
    "איך מעתיקים נתיב מסייר הקבצים: פותחים את התיקייה, לוחצים על שורת הכתובת למעלה "
    "ומעתיקים (Ctrl+C). אפשר גם ללחוץ על תיקייה עם לחצן ימני ולבחור \"העתק כנתיב\" – "
    "המירכאות יוסרו אוטומטית."
)


# ----------------------------------------------------------- Shared resources


# גשר בין הסוכן (רץ ב-thread ברקע) לבין הדף: הכלי של הסוכן ממתין עד שהמשתמשת מחליטה
class Controller:
    def __init__(self):
        self.run: Run | None = None
        self.pending: dict | None = None  # {"id", "payload"}: the question waiting for the user
        self.error: str | None = None
        self.finished = False
        self._answers: queue.Queue = queue.Queue()
        self.handlers = {kind: self._make_handler(kind) for kind in ("duplicate", "zip", "empty_folders")}

    # פונקציית שאלה לסוג פריט: מציגה את השאלה וממתינה לתשובה
    def _make_handler(self, kind: str):
        def ask(payload: dict):
            self.pending = {"id": uuid.uuid4().hex, "payload": payload}
            answer = self._answers.get()
            self.pending = None
            return answer
        return ask

    # הפעלת הסוכן ב-thread נפרד
    def start(self, run: Run) -> None:
        self.run, self.finished, self.error = run, False, None

        def work():
            try:
                asyncio.run(run_agent(run))
            except Exception as error:  # Shown to the user; the run is saved and can be continued
                self.error = f"{type(error).__name__}: {error}"
            self.finished = True

        threading.Thread(target=work, daemon=True).start()

    # תשובה לשאלה; מתעלם אם השאלה כבר נענתה (לחיצה כפולה או דף ישן)
    def answer(self, question_id: str, decision: dict) -> None:
        pending = self.pending
        if pending and pending["id"] == question_id:
            self.pending = None
            self._answers.put(decision)

    @property
    def running(self) -> bool:
        return self.run is not None and not self.finished


# כל ההרצות הפעילות בתהליך, לפי מזהה
@st.cache_resource
def get_controllers() -> dict[str, Controller]:
    return {}


# ------------------------------------------------------------------ Helpers

# נתיב בתוך HTML, מוצג משמאל לימין
def path_html(path: str) -> str:
    return f'<span class="ltr">{html.escape(path)}</span>'


# בידוד ערך משמאל לימין (כמו גודל) בתוך HTML בעברית
def bdi(text: str) -> str:
    """Isolate a left-to-right value (such as "1.25 MB") inside right-to-left HTML."""
    return f"<bdi>{html.escape(text)}</bdi>"


# בידוד ערך משמאל לימין בטקסט רגיל, בעזרת סימני כיוון
def ltr(text: str) -> str:
    """Same as bdi() for plain-text labels: Unicode LEFT-TO-RIGHT ISOLATE ... POP DIRECTIONAL ISOLATE."""
    return f"⁦{text}⁩"


# בידוד שם שיכול להיות בעברית או באנגלית
def isolate(text: str) -> str:
    """FIRST STRONG ISOLATE: for names that may be Hebrew or English."""
    return f"⁨{text}⁩"


# גודל מעוצב ומבודד לתצוגה ב-HTML
def size_html(size_bytes: int) -> str:
    return bdi(format_size(size_bytes))


# טבלת HTML מימין לשמאל
def html_table(headers: list[str], rows: list[list[str]]) -> str:
    """Cells must already be HTML-escaped."""
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<table class="rtl-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


# רשימת HTML מימין לשמאל
def html_list(items: list[str]) -> str:
    return '<ul class="rtl-list">' + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


# פירוק תיבת הנתיבים לרשימה, בלי שורות ריקות, מירכאות וכפילויות
def parse_roots(text: str) -> list[str]:
    roots = []
    for line in text.splitlines():
        path = line.strip().strip('"').strip()
        if path and path not in roots:
            roots.append(path)
    return roots



# הבקר של ההרצה הנוכחית
def current() -> Controller | None:
    return get_controllers().get(st.session_state.get("run_id"))


# שמירת מזהה ההרצה ב-session וב-URL
def set_run(run_id: str) -> None:
    st.session_state.run_id = run_id
    st.query_params["run"] = run_id


# ---------------------------------------------------- Requests (callbacks)
# Callbacks only record the request; it is executed once in process_request().

# לחיצה על "התחל סריקה": בדיקת הנתיבים ורישום בקשה (פעם אחת בלבד)
def request_start(token: str) -> None:
    if token != st.session_state.get("start_token"):
        return  # A second click on a button rendered before the first click was handled
    roots = parse_roots(st.session_state.get("roots_text", ""))
    errors = [e for e in (scanner.validate_root(r) for r in roots) if e]
    if not roots:
        errors = ["יש להזין לפחות תיקייה אחת לסריקה."]
    st.session_state.form_errors = errors
    if errors:
        return
    st.session_state.start_token = uuid.uuid4().hex  # The old button can no longer start a scan
    st.session_state.request = {"kind": "start", "roots": roots, "settings": {
        "overlap_threshold": st.session_state.overlap_threshold,
        "min_folder_size_mb": st.session_state.min_folder_size_mb,
        "confidence_threshold": st.session_state.confidence_threshold,
        "include_cross_project": st.session_state.get("include_cross_project", False),
    }}


# לחיצה על כפתור החלטה: רישום תשובה עם מזהה השאלה
def request_resume(question_id: str, decision: dict) -> None:
    st.session_state.request = {"kind": "resume", "question_id": question_id, "decision": decision}


# המשך הרצה קודמת לפי המזהה שהוזן
def request_open_run() -> None:
    run_id = st.session_state.get("run_input", "").strip()
    if not run_id or not os.path.exists(Run.path(run_id)):
        st.session_state.run_error = f"לא נמצאה הרצה עם המזהה {run_id}"
        return
    st.session_state.run_error = None
    st.session_state.request = {"kind": "open", "run_id": run_id}

# סימון או ניקוי של כל תיבות הסימון (בחר הכל / נקה הכל)
def set_checkboxes(keys: list[str], value: bool) -> None:
    for key in keys:
        st.session_state[key] = value


# ביצוע הבקשה שנרשמה, פעם אחת
def process_request() -> None:
    request = st.session_state.pop("request", None)
    if request is None:
        return
    controllers = get_controllers()
    if request["kind"] == "resume":
        if controller := current():
            controller.answer(request["question_id"], request["decision"])
        return
    controller = Controller()
    if request["kind"] == "start":
        s = request["settings"]
        with st.spinner("סורק את התיקיות ומנתח את הממצאים... בתיקיות גדולות זה עשוי לקחת כמה דקות."):
            run = Run.new(request["roots"], controller.handlers, s["include_cross_project"],
                          s["overlap_threshold"], s["min_folder_size_mb"], s["confidence_threshold"])
        run.save()
    else:  # open: continue a saved run
        if request["run_id"] in controllers and controllers[request["run_id"]].running:
            set_run(request["run_id"])
            return
        run = Run.load(request["run_id"], controller.handlers)
    controllers[run.state["id"]] = controller
    set_run(run.state["id"])
    if run.state["summary"] is None:
        controller.start(run)
    else:
        controller.finished = True
        controller.run = run


# -------------------------------------------------------------------- Sidebar

# סרגל הצד: נתיבים, ספים, תיבת סימון, התחלה והמשך הרצה
def sidebar() -> None:
    with st.sidebar:
        st.header("סריקה חדשה")
        st.text_area("תיקיות לסריקה (נתיב אחד בכל שורה)", key="roots_text", height=130,
                     placeholder=r"C:\Users\...\Documents")
        st.caption(PATH_INSTRUCTIONS)
        st.slider("סף חפיפה", 0.5, 1.0, config.DEFAULT_OVERLAP_THRESHOLD, 0.05, key="overlap_threshold")
        st.slider("גודל תיקייה מינימלי (MB)", 0, 100, config.DEFAULT_MIN_FOLDER_SIZE_MB, 1,
                  key="min_folder_size_mb")
        st.slider("סף ביטחון", 0.0, 1.0, config.DEFAULT_CONFIDENCE_THRESHOLD, 0.05,
                  key="confidence_threshold")
        st.checkbox("הצג גם כפילויות בין פרויקטים שונים", value=False, key="include_cross_project",
                    help="ספרייה שהועתקה לשני פרויקטים (למשל css או fontawesome) נחוצה בשניהם, "
                         "ולכן קבוצות כאלה לא מוצגות כברירת מחדל.")
        st.session_state.setdefault("start_token", uuid.uuid4().hex)
        st.button("התחל סריקה", type="primary", on_click=request_start,
                  args=(st.session_state.start_token,), key="start_button", use_container_width=True)
        for error in st.session_state.get("form_errors") or []:
            st.error(error)

        st.divider()
        st.header("המשך הרצה קודמת")
        st.text_input("מזהה הרצה", key="run_input")
        st.button("המשך", on_click=request_open_run, key="open_run_button")
        if st.session_state.get("run_error"):
            st.error(st.session_state.run_error)
        if st.session_state.get("run_id"):
            st.caption("מזהה ההרצה הנוכחית (לשמירה, להמשך אחרי סגירה):")
            st.code(st.session_state.run_id, language=None)

# ---------------------------------------------------------------------- Cards


# כרטיס קבוצת כפילויות: טבלה, המלצה, קבצים ייחודיים וכפתורי החלטה
def duplicate_card(payload: dict, question_id: str) -> None:
    group = payload["item"]
    members = group["members"]
    st.subheader(f"קבוצת כפילויות {ltr(group['id'])} · {len(members)} תיקיות")
    left, right = st.columns(2)
    left.metric("חפיפה (Jaccard)", ltr(f"{group['jaccard'] * 100:.0f}%"))
    right.metric("הכלה (containment)", ltr(f"{group['containment'] * 100:.0f}%"))

    st.markdown(html_table(
        ["מזהה", "נתיב", "גודל", "קבצים", "שינוי אחרון", "פרויקט"],
        [[bdi(m["id"]), path_html(m["path"]), size_html(m["size_bytes"]), str(m["file_count"]),
          bdi(m["latest_modified"]), path_html(m["project"]) if m.get("project") else "—"]
         for m in members],
    ), unsafe_allow_html=True)

    recommendation = payload["recommendation"]
    if recommendation is None:
        st.info(NO_RECOMMENDATION_MESSAGE)
    else:
        if payload["low_confidence"]:
            st.error("⚠️ המערכת לא בטוחה, כדאי לבדוק")
        names = {m["id"]: m["name"] for m in members}
        keep = ", ".join(f"{ltr(k)} ({isolate(names[k])})" for k in recommendation["keep"])
        st.markdown(
            f"**המלצה:** {VERDICT_LABELS[recommendation['verdict']]} · "
            f"ביטחון {ltr(format(recommendation['confidence'], '.2f'))} · לשמור: {keep}"
        )
        st.markdown(f"**נימוק:** {recommendation['reason']}")

    for member in members:
        if not member["unique_count"]:
            continue
        label = (f"קבצים ייחודיים בתיקייה {ltr(member['id'])} ({isolate(member['name'])}): "
                 f"{member['unique_count']}")
        with st.expander(label):
            st.warning("קבצים אלה יימחקו אם תמחקי תיקייה זו")
            st.markdown(html_list([
                f"{path_html(u['relative_path'])} ({size_html(u['size_bytes'])})"
                for u in member["unique_files"]
            ]), unsafe_allow_html=True)

    st.markdown("**סימון תיקיות למחיקה:**")
    selected = [
        m["path"] for m in members
        if st.checkbox(f"תיקייה {ltr(m['id'])} · {isolate(m['name'])}", key=f"{question_id}:{m['id']}",
                       disabled=bool(payload.get("blocked_reason")))
    ]
    blocked = payload.get("blocked_reason")
    if blocked:
        st.warning(blocked)
    deletes_all = len(selected) == len(members)
    if deletes_all:
        st.error("אי אפשר למחוק את כל התיקיות בקבוצה – לפחות אחת חייבת להישאר.")
    delete_column, skip_column, _ = st.columns([1, 1, 3])
    delete_column.button(
        "מחק את המסומנים", type="primary", disabled=bool(blocked) or not selected or deletes_all,
        on_click=request_resume, args=(question_id, {"action": "delete", "paths": selected}),
        key=f"{question_id}:delete",
    )
    skip_column.button("דלג", on_click=request_resume, args=(question_id, {"action": "skip"}),
                       key=f"{question_id}:skip")

    if payload["shared_allowed"] or blocked:
        shared_delete_buttons(members, question_id, disabled=bool(blocked))


# כפתורי "מחק רק את הקבצים המשותפים" לכל זוג חברים
def shared_delete_buttons(members: list[dict], question_id: str, disabled: bool = False) -> None:
    """For each member and each other member: delete only the files that also exist there."""
    options = [
        (member, other_id, info)
        for member in members
        for other_id, info in member.get("shared_with", {}).items()
    ]
    if not options:
        return
    names = {m["id"]: m["name"] for m in members}
    st.markdown("**מחיקת קבצים משותפים בלבד** (התיקייה עצמה נשארת, וגם הקבצים הייחודיים שבה):")
    st.caption("רק קבצים שיש להם עותק זהה בתיקייה השנייה יימחקו, אחרי בדיקה חוזרת של כל קובץ. "
               "התיקייה שהעותקים נשארים בה תהיה מוגנת ולא תימחק בהמשך ההרצה.")
    for member, other_id, info in options:
        label = (f"מחק מתיקייה {ltr(member['id'])} רק את הקבצים שקיימים גם ב-{ltr(other_id)} "
                 f"({isolate(names[other_id])}): {info['count']} קבצים, "
                 f"יתפנו {ltr(format_size(info['size_bytes']))}")
        st.button(
            label, on_click=request_resume, disabled=disabled,
            args=(question_id, {"action": "delete_shared", "from": member["id"], "keep_in": other_id}),
            key=f"{question_id}:shared:{member['id']}:{other_id}",
        )


# כרטיס ZIP: נתיבים, גדלים, קבצים חסרים וכפתורי החלטה
def zip_card(payload: dict, question_id: str) -> None:
    item = payload["item"]
    status = "חולץ במלואו" if item["fully_extracted"] else "חולץ חלקית"
    st.subheader(f"קובץ {ltr('ZIP')} שחולץ · {status}")
    st.markdown(html_table(
        ["", "נתיב", "גודל", "קבצים"],
        [[bdi("ZIP"), path_html(item["zip_path"]), size_html(item["zip_size_bytes"]), str(item["zip_file_count"])],
         ["תיקייה", path_html(item["folder_path"]), size_html(item["folder_size_bytes"]),
          str(item["folder_file_count"])]],
    ), unsafe_allow_html=True)
    if item["missing_files"]:
        st.warning(f"החילוץ חלקי: {len(item['missing_files'])} קבצים מה-ZIP חסרים בתיקייה, "
                   "והם יאבדו אם ה-ZIP יימחק.")
        st.markdown(html_list([path_html(p) for p in item["missing_files"]]), unsafe_allow_html=True)
    columns = st.columns([1, 1, 1, 2])
    for column, (label, action) in zip(columns, [
        ("מחק את ה-ZIP", "delete_zip"), ("מחק את התיקייה", "delete_folder"), ("דלג", "skip"),
    ]):
        column.button(label, on_click=request_resume, args=(question_id, {"action": action}),
                      key=f"{question_id}:{action}")


# מסך התיקיות הריקות עם תיבות סימון ומחיקה
def empty_folders_card(payload: dict, question_id: str) -> None:
    folders = payload["folders"]
    st.subheader(f"תיקיות ריקות · {len(folders)}")
    st.caption("תיקיות שאין בהן אף קובץ, בשום עומק. מוצגת רק התיקייה העליונה בכל ענף.")
    keys = [f"{question_id}:empty:{n}" for n in range(len(folders))]
    select_column, clear_column, _ = st.columns([1, 1, 3])
    select_column.button("בחר הכל", on_click=set_checkboxes, args=(keys, True), key=f"{question_id}:all")
    clear_column.button("נקה הכל", on_click=set_checkboxes, args=(keys, False), key=f"{question_id}:none")
    selected = [path for path, key in zip(folders, keys) if st.checkbox(ltr(path), key=key)]
    st.button(
        "מחק את המסומנות", type="primary", on_click=request_resume,
        args=(question_id, {"delete": selected}), key=f"{question_id}:delete",
    )
    if not selected:
        st.caption("אם לא מסומנת אף תיקייה, הלחיצה תמשיך לסיכום בלי למחוק.")


# מסך הסיכום: מדדים, אזהרות וקישור ליומן
def summary_card(summary: dict) -> None:
    st.subheader("סיכום")
    columns = st.columns(5)
    columns[0].metric("פריטים שנבדקו", summary["reviewed"])
    columns[1].metric("נמחקו (לסל המחזור)", summary["deleted"])
    if summary.get("shared_files_deleted"):
        st.caption(f"בנוסף נמחקו {ltr(str(summary['shared_files_deleted']))} קבצים משותפים "
                   "(מחיקה של קבצים בלבד, בלי התיקייה).")
    columns[2].metric("דולגו", summary["skipped"])
    columns[3].metric("סווגו כשונים", summary["classified_different"])
    columns[4].metric("מקום שהתפנה", ltr(format_size(summary["freed_bytes"])))
    if summary.get("skipped_cross_project"):
        st.caption(f"קבוצות כפילות בין פרויקטים שונים שלא הוצגו: {ltr(str(summary['skipped_cross_project']))} "
                   "(אפשר להציג אותן בתיבת הסימון בסרגל הצד)")
    if summary["warnings"]:
        with st.expander(f"אזהרות ({len(summary['warnings'])})", expanded=True):
            st.markdown(html_list([html.escape(w) for w in summary["warnings"]]), unsafe_allow_html=True)
    log_file = summary["log_file"]
    st.markdown(f"**יומן הפעולות:** {path_html(log_file)}", unsafe_allow_html=True)
    if os.path.exists(log_file):
        with open(log_file, "rb") as handle:
            st.download_button("הורדת יומן הפעולות (CSV)", handle.read(), file_name="actions_log.csv",
                               mime="text/csv")
    st.caption("לסריקה חדשה, יש להזין תיקיות בסרגל הצד וללחוץ על \"התחל סריקה\".")


# ----------------------------------------------------------------------- Main


# נקודת הכניסה: סרגל צד, ביצוע בקשות והצגת הכרטיס המתאים
def main() -> None:
    st.markdown(RTL_CSS, unsafe_allow_html=True)
    if "run_id" not in st.session_state and st.query_params.get("run"):
        st.session_state.run_id = st.query_params["run"]  # Restored after a refresh
    sidebar()
    st.title("🗂️ איתור תיקיות כפולות")
    process_request()

    if not st.session_state.get("run_id"):
        st.info("כדי להתחיל, יש להזין תיקיות בסרגל הצד וללחוץ על \"התחל סריקה\". "
                "שום דבר לא נמחק בלי אישור, וכל מחיקה עוברת לסל המחזור.")
        return
    controller = current()
    if controller is None:  # A refresh after the process restarted: continue from the saved file
        st.session_state.request = {"kind": "open", "run_id": st.session_state.run_id}
        st.rerun()
    state = controller.run.state
    st.caption(f"מזהה הרצה: {ltr(state['id'])} · ממתינים בתור: {len(state['queue'])} · "
               f"נמחקו עד כה: {len(state['deleted_paths'])}")
    if controller.error:
        st.error(f"הסוכן נעצר בגלל שגיאה: {controller.error}. ההרצה נשמרה, ואפשר להמשיך אותה עם המזהה.")
    if controller.pending:
        question = controller.pending
        card = {"duplicate": duplicate_card, "zip": zip_card, "empty_folders": empty_folders_card}
        card[question["payload"]["type"]](question["payload"], question["id"])
    elif state["summary"]:
        summary_card(state["summary"])
    elif controller.running:
        st.info("הסוכן מנתח את הפריט הבא...")
        time.sleep(1)
        st.rerun()


main()
