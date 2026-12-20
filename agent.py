"""Duplicate folder finder as a Claude Agent SDK agent.

The orchestrator agent drives the loop and delegates each judgement to a `judge` subagent.
It has two tools:
    next_item()     - the next duplicate group to judge (ZIP items and empty folders are
                      handled here, with the human, and the final summary comes back when done)
    review_group()  - submit a judgement; the human decides; only then is anything deleted

The agent can never delete by itself: deletion happens in Python, after the human's answer,
with the same safety checks as the LangGraph version (actions.py, scanner.py are unchanged).
"""

import asyncio
import json
import os
import uuid
from typing import Any, Callable

from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions, create_sdk_mcp_server, query, tool

import actions
import config
import scanner

SHARED_DELETE_VERDICTS = ("identical", "copy_with_changes")
BLOCK_MESSAGE = "התיקיות שייכות לפרויקטים שונים. מחיקה עלולה לשבור את הפרויקט, ולכן אינה אפשרית כאן."

ORCHESTRATOR_PROMPT = """\
You manage a loop that helps a user clean up duplicate folders. You do not judge groups yourself.
Repeat: call next_item; give the whole text it returns to the `judge` subagent; take the JSON the \
judge returns and call review_group with it (group_id, verdict, confidence, reason, keep). \
If review_group returns an error, send the error to the judge again and retry. \
When next_item says the run is done, reply with one short sentence in Hebrew."""

JUDGE_PROMPT = """\
You are a judge of duplicate folder groups on a Windows computer. You get the description of one group.
Reply with ONLY a JSON object: {"group_id": ..., "verdict": ..., "confidence": ..., "reason": ..., "keep": [...]}.

How to judge. verdict: "identical" (copies with the same content), "copy_with_changes" (copies \
of the same folder, but some have added or changed files) or "different" (not copies). \
confidence: 0 to 1. reason: 1-3 sentences in Hebrew that name the IDs to keep and to delete, \
for example "לשמור את A, למחוק את B". keep: IDs to keep; empty if "different", otherwise not empty.

How to read the input:
- Files are compared by content hash, so file names do not affect the overlap.
- overlap_jaccard = shared / all files in both folders. containment = shared / files in the smaller folder.
- unique files exist only in that member and would be lost if it were deleted.

Criteria:
1. Names such as "- עותק", "- Copy", "Copy of", "(2)", "_old", "גיבוי", "ישן" suggest a copy but are \
not conclusive. Rely on the overlap and the unique files.
2. A copy is not always the redundant version: with newer unique files it may be the one to keep.
3. Similar names with different content ("דוח 2024" and "דוח 2025") are "different".
4. Prefer keeping a copy in an organized location (Documents, Projects) over a temporary one \
(Downloads, Desktop). Judge location only by the distinct part of each path; if both are in the \
same kind of location, location is not a consideration.
5. For copy_with_changes, the reason must say which unique files would be lost if either side were deleted.
6. Give low confidence when the indicators conflict.
7. If members are inside different projects, each project may need its own copy (css, fontawesome, ...). \
Keep every member, give confidence below 0.5, and say so in the reason.
The user always makes the final decision."""


# ------------------------------------------------------------------ Helpers


# הצגת גודל ב-KB או MB
def format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    return f"{size_bytes / 1024:.0f} KB"


# המיקום המשותף לכל החברים והחלק השונה בנתיב של כל אחד
def split_common_location(paths: list[str]) -> tuple[str, list[str]]:
    split = [os.path.normpath(p).split(os.sep) for p in paths]
    common = 0
    while all(len(parts) > common + 1 for parts in split) and \
            len({parts[common].casefold() for parts in split}) == 1:
        common += 1
    prefix = os.sep.join(split[0][:common]) + (os.sep if common == 1 else "")
    return prefix, [os.sep.join(parts[common:]) for parts in split]


# תיאור הקבוצה למודל: חפיפה, מטא-דאטה, קבצים ייחודיים ופרויקט (בלי תוכן קבצים)
def describe_group(group: dict) -> str:
    members = group["members"]
    common, distinct_parts = split_common_location([m["path"] for m in members])
    lines = [f"group_id: {group['id']}", f"overlap_jaccard: {group['jaccard'] * 100:.0f}%",
             f"containment: {group['containment'] * 100:.0f}%",
             f"common location of all members: {common or '(none)'}", "", "Folders:"]
    for member, distinct in zip(members, distinct_parts):
        lines += [f'{member["id"]}: name="{member["name"]}"', f'   path: {member["path"]}',
                  f"   distinct part of the path: {distinct}",
                  f'   inside project: {member.get("project") or "none"}',
                  f'   size: {format_size(member["size_bytes"])}, files: {member["file_count"]}, '
                  f'latest modification: {member["latest_modified"]}']
        unique = member["unique_files"][: config.MAX_UNIQUE_FILES_TO_LLM]
        lines.append(f'   unique files (showing {len(unique)} of {member["unique_count"]}):' if unique
                     else "   unique files: none")
        lines += [f'     - {u["relative_path"]} ({format_size(u["size_bytes"])})' for u in unique]
    return "\n".join(lines)


# בדיקת הפלט של הסוכן; מחזיר הודעת שגיאה או None
def validate_judgement(group: dict, args: dict) -> str | None:
    ids = {m["id"] for m in group["members"]}
    keep = args.get("keep") or []
    if args.get("verdict") not in ("identical", "copy_with_changes", "different"):
        return "verdict must be identical, copy_with_changes or different"
    if not 0 <= args.get("confidence", -1) <= 1:
        return "confidence must be between 0 and 1"
    if set(keep) - ids:
        return f"keep contains unknown IDs {sorted(set(keep) - ids)}; use only {sorted(ids)}"
    if (args["verdict"] == "different") != (not keep):
        return "keep must be empty if and only if the verdict is 'different'"
    return None


# כל הנתיבים של פריט (חברי קבוצה, או ה-ZIP והתיקייה שלו)
def item_paths(item: dict) -> list[str]:
    if item["type"] == "duplicate":
        return [m["path"] for m in item["members"]]
    return [item["zip_path"], item["folder_path"]]


# הגודל הכולל של פריט, לרישום ביומן
def item_size(item: dict) -> int:
    if item["type"] == "duplicate":
        return sum(m["size_bytes"] for m in item["members"])
    return item["zip_size_bytes"] + item["folder_size_bytes"]


# האם המחיקה חסומה בקבוצה (כל החברים בפרויקטים שונים)
def deletion_blocked(item: dict) -> bool:
    return item["type"] == "duplicate" and scanner.is_cross_project(item)


# ------------------------------------------------------------------ The run


# הרצה אחת: המצב (נשמר ל-JSON אחרי כל פעולה), הכלים של הסוכן, והמשתמשת שמאשרת
class Run:
    def __init__(self, state: dict, ask: dict[str, Callable[[dict], Any]]):
        """ask has three functions: "duplicate", "zip", "empty_folders"; each gets a payload
        and returns the user's decision."""
        self.state, self.ask, self.attempts = state, ask, {}
        if state["current"]:  # Stopped between next_item and a decision: show it again
            state["queue"].insert(0, state["current"])
            state["current"] = None

    # הרצה חדשה: סריקה ובניית התור
    @classmethod
    def new(cls, roots: list[str], ask: dict, include_cross_project: bool = False,
            overlap: float = config.DEFAULT_OVERLAP_THRESHOLD, min_mb: float = config.DEFAULT_MIN_FOLDER_SIZE_MB,
            confidence: float = config.DEFAULT_CONFIDENCE_THRESHOLD) -> "Run":
        scan_result = scanner.scan(roots)
        found = scanner.find_candidates(scan_result, overlap, min_mb, include_cross_project=include_cross_project)
        state = {"id": uuid.uuid4().hex[:8], "roots": roots, "queue": found["queue"],
                 "hidden_children": found["hidden_children"], "current": None, "judgement": None,
                 "deleted_paths": [], "protected_paths": [], "freed_bytes": 0, "shared_files_deleted": 0,
                 "skipped_cross_project": found["skipped_cross_project"], "warnings": scan_result.warnings,
                 "log": [], "summary": None, "confidence_threshold": confidence}
        return cls(state, ask)

    # המשך הרצה שנעצרה, לפי המזהה
    @classmethod
    def load(cls, run_id: str, ask: dict) -> "Run":
        with open(cls.path(run_id), encoding="utf-8") as handle:
            return cls(json.load(handle), ask)

    @staticmethod
    def path(run_id: str) -> str:
        return os.path.join(config.RUNS_DIR, f"{run_id}.json")

    # שמירת המצב (במקום ה-checkpointer של LangGraph)
    def save(self) -> None:
        os.makedirs(config.RUNS_DIR, exist_ok=True)
        with open(self.path(self.state["id"]), "w", encoding="utf-8") as handle:
            json.dump(self.state, handle, ensure_ascii=False)

    # הוספת שורות ליומן (CSV) ולמצב
    def _log(self, rows: list[dict]) -> None:
        actions.append_log(rows)
        self.state["log"] += rows

    # פריט קבוצת כפילויות או ZIP: מוסיף אזהרה למצב
    def _warn(self, message: str | None) -> None:
        if message:
            self.state["warnings"].append(message)

    # ---- tool 1: next item

    # הפריט הבא לשיפוט. ZIP ותיקיות ריקות מטופלים כאן עם המשתמשת, בלי המודל
    def next_item(self) -> str:
        state = self.state
        while state["queue"]:
            item = state["queue"].pop(0)
            if any(scanner.is_within(p, d) for p in item_paths(item) for d in state["deleted_paths"]):
                continue  # Already deleted together with a bigger folder
            if item["type"] == "zip":
                self._review(item, None)
                continue
            state["current"] = item
            self.save()
            member_view = {**item, "members": [{k: v for k, v in m.items() if k != "shared_with"}
                                               for m in item["members"]]}
            return describe_group(member_view)
        self._review_empty_folders()
        state["current"] = None
        state["summary"] = self.summary()
        self.save()
        return "הריצה הסתיימה. אין עוד פריטים."

    # ---- tool 2: judgement from the agent, then the human

    # מקבל את ההמלצה מהסוכן; אם היא לא תקינה מחזיר שגיאה כדי שינסה שוב
    def review_group(self, args: dict) -> tuple[str, bool]:
        item = self.state["current"]
        if item is None or args.get("group_id") != item["id"]:
            return "No group is waiting for review. Call next_item.", True
        error = validate_judgement(item, args)
        if error:
            self.attempts[item["id"]] = self.attempts.get(item["id"], 0) + 1
            if self.attempts[item["id"]] < config.MAX_JUDGE_ATTEMPTS:
                return f"Invalid judgement: {error}. Call review_group again.", True
            self._warn(f"לא התקבלה המלצה מהמערכת עבור קבוצה {item['id']}: {error}")
            self._review(item, None)
        else:
            judgement = {k: args[k] for k in ("verdict", "confidence", "reason", "keep")}
            if judgement["verdict"] == "different":
                self._log([self._row(item, actions.ACTION_DIFFERENT, item_size(item), judgement, "", "")])
            else:
                self._review(item, judgement)
        self.state["current"] = None
        self.save()
        return "Recorded. Call next_item.", False

    # ---- the human decision

    # מציג את הפריט למשתמשת, בודק את ההחלטה, ומבצע אותה
    def _review(self, item: dict, judgement: dict | None) -> None:
        payload = {"type": item["type"], "item": item, "recommendation": judgement,
                   "low_confidence": bool(judgement) and judgement["confidence"] < self.state["confidence_threshold"],
                   "blocked_reason": BLOCK_MESSAGE if deletion_blocked(item) else None,
                   "shared_allowed": bool(judgement) and judgement["verdict"] in SHARED_DELETE_VERDICTS
                   and not deletion_blocked(item)}
        decision, warning = self._sanitize(item, self.ask[item["type"]](payload), payload)
        self._warn(warning)
        if decision["action"] == "skip":
            self._log([self._row(item, actions.ACTION_SKIPPED, item_size(item), judgement, "skip",
                                 self._outcome(item, decision, judgement))])
            if item["id"] in self.state["hidden_children"]:  # Show what was hidden under it
                self.state["queue"][:0] = self.state["hidden_children"][item["id"]]
        elif decision["action"] == "delete_shared":
            self._delete_shared(item, decision, judgement)
        else:
            self._delete(item, decision, judgement)

    # שורה ליומן עבור פריט
    def _row(self, item: dict, action: str, size: int, judgement: dict | None, decision: str,
             outcome: str, path: str | None = None, **extra) -> dict:
        return actions.make_log_row(item["id"], item["type"], action, path or "; ".join(item_paths(item)),
                                    size, judgement, decision, outcome, **extra)

    # followed / overridden / skipped, או "" כשאין המלצה
    def _outcome(self, item: dict, decision: dict, judgement: dict | None) -> str:
        if item["type"] != "duplicate" or judgement is None:
            return ""
        if decision["action"] == "skip":
            return actions.OUTCOME_SKIPPED
        if decision["action"] == "delete_shared":
            return actions.OUTCOME_OVERRIDDEN if decision["from"] in judgement["keep"] else actions.OUTCOME_FOLLOWED
        recommended = {m["path"] for m in item["members"] if m["id"] not in judgement["keep"]}
        return actions.OUTCOME_FOLLOWED if set(decision["paths"]) == recommended else actions.OUTCOME_OVERRIDDEN

    # בודק את החלטת המשתמשת וההופך כל החלטה לא תקינה לדילוג
    def _sanitize(self, item: dict, decision: Any, payload: dict) -> tuple[dict, str | None]:
        action = decision.get("action") if isinstance(decision, dict) else None
        skip = {"action": "skip"}
        if deletion_blocked(item) and action not in (None, "skip"):
            return skip, f"{BLOCK_MESSAGE} הפריט דולג."
        if action == "delete_shared":
            members = {m["id"]: m for m in item.get("members", [])}
            source, keep_in = decision.get("from"), decision.get("keep_in")
            if (payload["shared_allowed"] and source in members and keep_in in members and source != keep_in
                    and keep_in in members[source].get("shared_with", {})):
                return {"action": action, "from": source, "keep_in": keep_in}, None
            return skip, "בקשה לא תקינה למחיקת קבצים משותפים, הפריט דולג"
        if item["type"] == "duplicate" and action == "delete":
            member_paths = [m["path"] for m in item["members"]]
            paths = [p for p in member_paths if p in decision.get("paths", [])]
            if 0 < len(paths) < len(member_paths):
                return {"action": "delete", "paths": paths}, None
            return skip, "בחירה לא תקינה (אסור למחוק את כל העותקים או אף אחד), הפריט דולג"
        if item["type"] == "zip" and action in ("delete_zip", "delete_folder"):
            return {"action": action}, None
        return skip, (None if action in (None, "skip") else f"החלטה לא מוכרת ({action}), הפריט דולג")

    # הנתיב מוגן: מחזיק עותק יחיד של קבצים שנמחקו קודם
    def _protection_problem(self, path: str) -> str | None:
        for protected in self.state["protected_paths"]:
            if scanner.is_within(path, protected) or scanner.is_within(protected, path):
                return f"לא נמחק: {path} מכיל את העותק היחיד שנשאר של קבצים שנמחקו קודם (מחיקת קבצים משותפים בלבד)"
        return None

    # מחיקה (לסל המחזור) אחרי בדיקה חוזרת, ורישום ביומן
    def _delete(self, item: dict, decision: dict, judgement: dict | None) -> None:
        state, outcome = self.state, self._outcome(item, decision, judgement)
        if item["type"] == "duplicate":
            by_path = {m["path"]: m for m in item["members"]}
            targets = [(p, by_path[p]["size_bytes"], by_path[p]["file_count"], False) for p in decision["paths"]]
        elif decision["action"] == "delete_zip":
            targets = [(item["zip_path"], item["zip_size_bytes"], 1, True)]
        else:
            targets = [(item["folder_path"], item["folder_size_bytes"], item["folder_file_count"], False)]
        rows = []
        for path, size, count, is_file in targets:
            problem = (self._protection_problem(path) or actions.revalidate(path, size, count, is_file)
                       or actions.move_to_recycle_bin(path))
            self._warn(problem)
            if not problem:
                state["deleted_paths"].append(path)
                state["freed_bytes"] += size
            rows.append(self._row(item, actions.ACTION_NOT_DELETED if problem else actions.ACTION_MOVED,
                                  size, judgement, decision["action"], outcome, path))
        self._log(rows)

    # מוחק מחבר אחד רק קבצים שיש להם עותק זהה בחבר אחר, עם בדיקה לכל קובץ
    def _delete_shared(self, item: dict, decision: dict, judgement: dict | None) -> None:
        state = self.state
        members = {m["id"]: m for m in item["members"]}
        source, keep_in = members[decision["from"]], members[decision["keep_in"]]
        deleted, freed, skipped = 0, 0, []
        for entry in source["shared_with"][keep_in["id"]]["files"]:
            path = os.path.join(source["path"], entry["relative_path"])
            problem = (self._protection_problem(path)
                       or actions.verify_shared_file(path, os.path.join(keep_in["path"], entry["other_relative_path"]),
                                                     entry["sha256"])
                       or actions.move_to_recycle_bin(path))
            self._warn(problem)
            if problem:
                skipped.append(entry["relative_path"])
            else:
                deleted, freed = deleted + 1, freed + entry["size_bytes"]
        self._log([self._row(item, actions.ACTION_SHARED_DELETED, freed, judgement, "delete_shared",
                             self._outcome(item, decision, judgement), source["path"],
                             files_deleted=deleted, skipped_files=skipped)])
        state["freed_bytes"] += freed
        state["shared_files_deleted"] += deleted
        if deleted and keep_in["path"] not in state["protected_paths"]:
            state["protected_paths"].append(keep_in["path"])

    # תיקיות ריקות: חישוב מחדש מהדיסק, בחירה אחת, ומחיקה
    def _review_empty_folders(self) -> None:
        state = self.state
        folders = scanner.find_empty_folders_on_disk(state["roots"])
        if not folders:
            return
        requested = (self.ask["empty_folders"]({"type": "empty_folders", "folders": folders}) or {}).get("delete", [])
        rows = []
        for path in folders:
            row = lambda action, decision: actions.make_log_row(  # noqa: E731
                f"empty:{path}", "empty_folder", action, path, 0, None, decision, "")
            if path not in requested:
                rows.append(row(actions.ACTION_SKIPPED, "skip"))
                continue
            problem = None if scanner.is_empty_on_disk(path) else f"התיקייה כבר לא ריקה, לא נמחקה: {path}"
            problem = problem or actions.move_to_recycle_bin(path)
            self._warn(problem)
            if not problem:
                state["deleted_paths"].append(path)
            rows.append(row(actions.ACTION_NOT_DELETED if problem else actions.ACTION_MOVED, "delete"))
        self._log(rows)

    # סיכום ההרצה
    def summary(self) -> dict:
        log, state = self.state["log"], self.state
        ids = lambda keep: {r["item_id"] for r in log if keep(r)}  # noqa: E731
        return {"reviewed": len(ids(lambda r: r["user_decision"])), "deleted": len(state["deleted_paths"]),
                "shared_files_deleted": state["shared_files_deleted"],
                "skipped": len(ids(lambda r: r["user_decision"] == "skip")),
                "classified_different": len(ids(lambda r: r["action"] == actions.ACTION_DIFFERENT)),
                "skipped_cross_project": state["skipped_cross_project"], "freed_bytes": state["freed_bytes"],
                "warnings": state["warnings"], "log_file": config.ACTIONS_LOG_PATH}


# ------------------------------------------------------------------ SDK wiring


# מחבר את Run לסוכן: שני כלים בשרת MCP פנימי, והרצת הסוכן עד הסוף
async def run_agent(run: Run) -> dict:
    @tool("next_item", "Get the next duplicate group to judge, or the end of the run.", {})
    async def next_item(_args):
        # The user is asked inside the tool, so run it in a thread and keep the event loop free.
        return {"content": [{"type": "text", "text": await asyncio.to_thread(run.next_item)}]}

    @tool("review_group", "Submit your judgement for the current group; the user then decides.",
          {"group_id": str, "verdict": str, "confidence": float, "reason": str, "keep": list})
    async def review_group(args):
        text, is_error = await asyncio.to_thread(run.review_group, args)
        return {"content": [{"type": "text", "text": text}], "is_error": is_error}

    options = ClaudeAgentOptions(
        model=config.ORCHESTRATOR_MODEL, system_prompt=ORCHESTRATOR_PROMPT,
        tools=["Agent"],  # The only built-in tool: delegating to the judge (no files, no shell)
        agents={"judge": AgentDefinition(description="Judges one duplicate folder group and returns JSON.",
                                         prompt=JUDGE_PROMPT, tools=[], model=config.CLAUDE_MODEL)},
        mcp_servers={"dupes": create_sdk_mcp_server("dupes", tools=[next_item, review_group])},
        allowed_tools=["Agent", "mcp__dupes__next_item", "mcp__dupes__review_group"], max_turns=5000)
    async for _ in query(prompt="Start: call next_item.", options=options):
        pass
    return run.state["summary"]  # None if the agent stopped early; the run can be resumed
