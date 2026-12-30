#!/usr/bin/env python3
"""Build slim viz.json for 教育部工作文件進程（不包括HR）.

Read-only on /workspace/procure/{dataset,sheet_rows,history}.json.
Writes /workspace/procure-viz/data/viz.json.
Timezone: Asia/Macau. No secrets. No qualitative 快/慢 wording.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PROCURE = Path("/workspace/procure")
OUT_DIR = Path("/workspace/procure-viz")
DATA_DIR = OUT_DIR / "data"
TZ = ZoneInfo("Asia/Macau")

WORK_START = 9 * 60
WORK_END = 18 * 60 + 30

ADMIN_FOLDERS = {"04 Procure"}
EDU_FOLDERS = {"000[提交至行政採購文件]", "000 文件進度查詢"}

# 總覽看板分欄（左→右，不含「完成」）。「已提交待回覆」為第 4 欄（6 欄裡靠中、維持提交前／後節奏）。
# 「排期執委會中」與「排期董事會中」合成一欄。新狀態欄即使沒有文件也要顯示空欄。
# 未列於對照表的未完成狀態會追加在六欄之後，不會丟棄文件。
BOARD_COLUMNS = [
    "行政部已回覆待同事重交",
    "待對方補充資料後交行政",
    "報價進行中",
    "已提交待回覆",
    "排期執委會／董事會",
    "已獲執委會／董事會通過，待同事提交",
]

STATUS_TO_BOARD = {
    "行政部已回覆待同事重交": "行政部已回覆待同事重交",
    "待對方補充資料後交行政": "待對方補充資料後交行政",
    "報價進行中": "報價進行中",
    "已提交待回覆": "已提交待回覆",
    "排期執委會中": "排期執委會／董事會",
    "排期董事會中": "排期執委會／董事會",
    "已獲執委會／董事會通過，待同事提交": "已獲執委會／董事會通過，待同事提交",
}

# Backward-compatible alias used in sorts; starts as the official 6 columns
# and may gain unexpected incomplete statuses in main().
STATUS_ORDER = list(BOARD_COLUMNS)

STATUS_GROUP = {
    "已提交待回覆": "awaiting_admin",
    "報價進行中": "quotation",
    "行政部與甲方跟進中": "admin_client",
    "待對方補充資料後交行政": "awaiting_party",
    "行政部已回覆待同事重交": "pending_resubmit",
    "排期執委會中": "scheduled_exco",
    "排期董事會中": "scheduled_board",
    "已獲執委會／董事會通過，待同事提交": "pending_after_approval",
    "完成": "completed",
}

THIRD_STATUSES = {
    "報價進行中",
    "行政部與甲方跟進中",
    "待對方補充資料後交行政",
    "排期執委會中",
    "排期董事會中",
}

KIND_LABEL_ZH = {
    "submission": "提交",
    "revision": "修改回覆",
    "approval": "批准／通過",
    "info": "資訊",
    "notice": "通知",
    "other": "其他",
    "progress_inquiry": "進度查詢",
    "schedule": "排期會議",
    "committee_approval": "執委會／董事會批准",
    "resubmit_after_approval": "批准後再遞交",
}

STAGE_LABEL_ZH = {
    "Form 1": "Form 1",
    "Form 2": "Form 2",
    "不適用（無編號）": "無編號",
    "": "未分類",
}

# Display-layer title only. Source dataset titles are left unchanged.
# Keep confirmed short names; supplement missing year range for PA-26-316.
# Oscar 2026-12-31 00:37: year-transition renumber keeps the original case.
# Internal id stays the original id; only the outward label changes.
DISPLAY_DOC_ID = {
    "PP-26-092-EED": "PP-27-002 -EED（原編號：PP-26-092-EED）",
}


def display_doc_id(doc_id: str | None) -> str:
    s = str(doc_id or "").strip()
    return DISPLAY_DOC_ID.get(s, s)


TITLE_DISPLAY_OVERRIDES = {
    "PA-26-316": "引入租賃式AR導覽設備租用服務及導覽內容設置服務(2027-2030年)",
    "PA-26-288": "為澳門科學館採購無線導覽設備（開支許可）",
}

# Prefer these kinds when several emails share a PA + date.
_ADMIN_REPLY_KINDS = {"revision", "approval", "notice", "info", "other"}


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    s = str(s).strip()
    try:
        if "T" in s or "+" in s[10:] or s.endswith("Z"):
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            else:
                dt = dt.astimezone(TZ)
            return dt
    except Exception:
        pass
    for fmt, n in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
    ):
        try:
            dt = datetime.strptime(s[:n], fmt)
            return dt.replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def is_off_hours(dt: datetime | None) -> bool | None:
    if dt is None:
        return None
    if dt.weekday() >= 5:
        return True
    mins = dt.hour * 60 + dt.minute
    return not (WORK_START <= mins <= WORK_END)


def display_name(person) -> str:
    if not person:
        return ""
    if isinstance(person, list):
        return ", ".join(display_name(p) for p in person if p)
    s = str(person)
    m = re.match(r"^([^<]+)<", s)
    if m:
        return m.group(1).strip()
    return s.strip()


def round_submitter_who(r: dict, doc: dict) -> str:
    """輪次已有提交人就用輪次；若輪次明示空白（例如無原信補記），唔用文件級提交人填上。"""
    if "submitter" in r:
        return display_name(r.get("submitter") or "")
    return display_name(doc.get("submitter"))


def role_of_email(e: dict) -> str:
    folder = e.get("folder") or ""
    if folder in ADMIN_FOLDERS:
        return "admin"
    if folder in EDU_FOLDERS:
        return "edu"
    fa = (e.get("from_addr") or "").lower()
    if "procure@" in fa:
        return "admin"
    return "edu"



# Optional award / budget fields (Sheet columns still being added by 文件日數).
# English keys are canonical in viz.json; Chinese aliases match Sheet headers when present.
AWARD_SUPPLIER_KEYS = (
    "awarded_supplier",
    "獲判給的供應商",
    "最後獲判給的供應商",
    "判給供應商",
    "獲判給供應商",
)
BUDGET_AMOUNT_KEYS = (
    "budget_amount",
    "預算金額",
    "該次採購的預算金額",
    "採購預算金額",
)
AWARD_AMOUNT_KEYS = (
    "award_amount",
    "最終判給金額",
    "判給金額",
)
AWARD_DATE_KEYS = (
    "award_date",
    "判給日期",
    "獲判給日期",
    "最後獲判給日期",
)


def _blank_to_none(v):
    if v is None:
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    s = str(v).strip()
    if not s or s.lower() in {"null", "none", "n/a", "-", "—", "待補"}:
        return None
    return s


def pick_first(sources: list, keys: tuple):
    """Return first non-empty value among sources for any alias key (exact then strip-match)."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            if k in src:
                val = _blank_to_none(src.get(k))
                if val is not None:
                    return val
        # header may have trailing spaces / fullwidth variants
        norm = {str(hk).strip(): hv for hk, hv in src.items()}
        for k in keys:
            if k in norm:
                val = _blank_to_none(norm.get(k))
                if val is not None:
                    return val
    return None


def normalize_amount(v):
    """Keep numeric amounts as float when parseable; else trimmed string; else None."""
    v = _blank_to_none(v)
    if v is None:
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip().replace(",", "").replace("，", "")
    # strip common currency prefixes
    for prefix in ("MOP", "mop", "HKD", "hkd", "$", "＄", "澳門幣", "港幣"):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    try:
        return float(s)
    except ValueError:
        return str(v).strip()


def load_sheet_row_map() -> dict[str, dict]:
    """Map 採購編號 → row dict from sheet_rows.json「文件總表」(header+rows). Missing file → {}."""
    path = PROCURE / "sheet_rows.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    table = raw.get("文件總表") or []
    if not isinstance(table, list) or len(table) < 2:
        return {}
    headers = table[0]
    if not isinstance(headers, list):
        # already list of dicts
        out = {}
        for row in table:
            if not isinstance(row, dict):
                continue
            pid = str(row.get("採購編號") or row.get("key") or row.get("id") or "").strip()
            if pid:
                out[pid] = row
        return out
    out: dict[str, dict] = {}
    for row in table[1:]:
        if not isinstance(row, list):
            continue
        m = {str(headers[i]).strip(): row[i] if i < len(row) else None for i in range(len(headers))}
        pid = str(m.get("採購編號") or "").strip()
        if pid:
            out[pid] = m
    return out


def extract_award_fields(doc: dict, sheet_row: dict | None = None) -> dict:
    """Extensible award schema for viz. Missing Sheet columns → null (no crash)."""
    nested = doc.get("award") if isinstance(doc.get("award"), dict) else {}
    sources = [doc, nested, sheet_row or {}]
    supplier = pick_first(sources, AWARD_SUPPLIER_KEYS)
    if isinstance(supplier, (int, float)):
        supplier = str(supplier)
    budget = normalize_amount(pick_first(sources, BUDGET_AMOUNT_KEYS))
    award_amt = normalize_amount(pick_first(sources, AWARD_AMOUNT_KEYS))
    award_date = pick_first(sources, AWARD_DATE_KEYS)
    if award_date is not None:
        award_date = str(award_date).strip()
    return {
        "awarded_supplier": supplier,  # 獲判給的供應商
        "budget_amount": budget,  # 該次採購的預算金額
        "award_amount": award_amt,  # 最終判給金額
        "award_date": award_date,  # 獲判給／判給日期（缺則 UI 用 completed_at 排序）
    }

def to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def days_between(a: datetime | None, b: datetime | None) -> float | None:
    if not a or not b:
        return None
    return max(0.0, round((b - a).total_seconds() / 86400.0, 1))


def days_since(date_str: str | None, today_d) -> int | None:
    dt = parse_dt(date_str)
    if not dt:
        return None
    return max(0, (today_d - dt.date()).days)


# --- Quote-period end date (display only; never changes status or clocks) ---
# Calendar-day countdown from email / note text, Asia/Macau via caller today.
_QD_ISO = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")
_QD_CN = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_QD_MD = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_QD_EXPLICIT = re.compile(
    r"(?:報價期結?截止(?:日期)?|報價截止(?:日期)?|截標(?:日期|日)|報價期結束日期)"
    r"(?:通知)?"
    r"\s*[：:為是]?\s*"
)
_QD_EXTENSION = re.compile(r"延長報價期限至\s*")
_QD_ENDED_ON = re.compile(r"(?:報價邀請期|報價期)\s*已?於\s*")
_QD_ENDED_PHRASE = re.compile(r"報價期結束")
_QD_NOTICE_TS = re.compile(r"（日期\s*20\d{2}-\d{2}-\d{2}\s*約")
_QD_CAT = re.compile(r"第[一二三四五六七八九十0-9]+類別")
_QD_AFTER_GAP = re.compile(r"^[\s（(]*日期?\s*[：:]?$")


def _qd_ymd(y, m, d):
    try:
        return datetime(int(y), int(m), int(d), tzinfo=TZ).date()
    except ValueError:
        return None


def _qd_resolve_md(month, day, ctx, *, past_event: bool):
    year = ctx.year if ctx else datetime.now(TZ).year
    dt = _qd_ymd(year, month, day)
    if not dt:
        return None
    if ctx:
        if past_event and dt > ctx and (dt - ctx).days > 14:
            prev = _qd_ymd(year - 1, month, day)
            if prev:
                return prev
        if (not past_event) and dt < ctx and (ctx - dt).days > 300:
            nxt = _qd_ymd(year + 1, month, day)
            if nxt:
                return nxt
    return dt


def _qd_iter_dates(text: str, ctx, *, past_event: bool):
    found = []
    for m in _QD_ISO.finditer(text):
        dt = _qd_ymd(m.group(1), m.group(2), m.group(3))
        if dt:
            found.append((m.start(), m.end(), dt))
    for m in _QD_CN.finditer(text):
        dt = _qd_ymd(m.group(1), m.group(2), m.group(3))
        if dt:
            found.append((m.start(), m.end(), dt))
    for m in _QD_MD.finditer(text):
        if any(a <= m.start() and m.end() <= b and (b - a) > (m.end() - m.start()) for a, b, _ in found):
            continue
        dt = _qd_resolve_md(m.group(1), m.group(2), ctx, past_event=past_event)
        if dt:
            found.append((m.start(), m.end(), dt))
    return found


def _qd_first_date(fragment: str, ctx, *, past_event: bool, max_start: int):
    hits = [h for h in _qd_iter_dates(fragment, ctx, past_event=past_event) if h[0] <= max_start]
    if not hits:
        return None, None
    hits.sort(key=lambda h: h[0])
    return hits[0][2], hits[0][0]


def _qd_is_category_specific(text: str, start: int, end: int) -> bool:
    window = text[max(0, start - 60) : min(len(text), end + 24)]
    return bool(_QD_CAT.search(window))


def extract_quote_deadlines_from_text(text: str, ctx=None) -> list[tuple]:
    """Return (date, reason, category_specific) from one email/note body.

    Parses the *end date named in the text*, never the letter sent-at.
    Skips「報價期結束（日期 YYYY-MM-DD 約 …）」which is a notice timestamp.
    """
    if not text:
        return []
    out: list[tuple] = []

    for m in _QD_EXPLICIT.finditer(text):
        dt, _ = _qd_first_date(text[m.end() : m.end() + 24], ctx, past_event=False, max_start=2)
        if dt:
            out.append((dt, "explicit_deadline", _qd_is_category_specific(text, m.start(), m.end())))

    for m in _QD_EXTENSION.finditer(text):
        dt, _ = _qd_first_date(text[m.end() : m.end() + 20], ctx, past_event=False, max_start=2)
        if dt:
            out.append((dt, "extension", _qd_is_category_specific(text, m.start(), m.end())))

    for m in _QD_ENDED_ON.finditer(text):
        tail = text[m.end() : m.end() + 24]
        if "結束" not in tail and "截止" not in tail:
            continue
        dt, _ = _qd_first_date(tail, ctx, past_event=True, max_start=2)
        if dt:
            out.append((dt, "ended_on", False))

    for m in _QD_ENDED_PHRASE.finditer(text):
        after = text[m.end() : m.end() + 28]
        if _QD_NOTICE_TS.match(after):
            continue
        dt, start = _qd_first_date(after, ctx, past_event=True, max_start=8)
        if dt is not None and _QD_AFTER_GAP.fullmatch(after[:start] or ""):
            out.append((dt, "end_then_date", False))
            continue
        before = text[max(0, m.start() - 20) : m.start()]
        before_hits = _qd_iter_dates(before, ctx, past_event=True)
        if before_hits:
            last = max(before_hits, key=lambda h: h[1])
            if len(before) - last[1] <= 4:
                out.append((last[2], "date_then_end", False))
    return out


def format_quote_deadline_text(deadline, today) -> str:
    """Countdown copy. today/deadline are datetime.date."""
    remain = (deadline - today).days
    if remain > 0:
        return f"距報價結束還有 {remain} 日"
    if remain == 0:
        return "報價今天結束"
    return f"已過報價結束期 {-remain} 日"


def _qd_context_date(raw: str | None):
    dt = parse_dt(raw)
    if dt:
        return dt.date()
    if not raw:
        return None
    m = _QD_ISO.search(str(raw))
    return _qd_ymd(m.group(1), m.group(2), m.group(3)) if m else None


def _qd_rank(reason: str) -> int:
    return {
        "explicit_deadline": 5,
        "extension": 4,
        "ended_on": 3,
        "date_then_end": 2,
        "end_then_date": 1,
    }.get(reason, 0)


def build_quote_deadline_map(docs: list[dict], emails: list[dict]) -> dict[str, str]:
    """PA id → YYYY-MM-DD. Emails first; notes fill gaps (Inbox letters not in the three folders)."""
    hits: dict[str, list[dict]] = {}

    def add(pa: str, deadline, reason: str, cat: bool, src: str, src_dt):
        pa = (pa or "").strip()
        if not pa or cat or deadline is None:
            return
        hits.setdefault(pa, []).append(
            {
                "deadline": deadline,
                "reason": reason,
                "src": src,
                "src_dt": src_dt,
            }
        )

    for e in emails:
        ctx = _qd_context_date(e.get("date") or e.get("date_iso") or "")
        text = "\n".join(
            [
                str(e.get("subject") or ""),
                str(e.get("gist") or ""),
                str(e.get("body_text_unquoted") or ""),
            ]
        )
        for dt, reason, cat in extract_quote_deadlines_from_text(text, ctx):
            add(e.get("pa") or "", dt, reason, cat, "email", ctx)

    for d in docs:
        pa = d.get("key") or d.get("doc_id") or ""
        texts = list(d.get("notes") or [])
        for r in d.get("rounds") or []:
            texts.extend(r.get("notes") or [])
        fallback_ctx = _qd_context_date(d.get("first_submit") or "")
        for raw in texts:
            t = str(raw)
            ctx = _qd_context_date(t[:80]) or fallback_ctx
            for dt, reason, cat in extract_quote_deadlines_from_text(t, ctx):
                add(pa, dt, reason, cat, "note", ctx)

    out: dict[str, str] = {}
    for pa, items in hits.items():
        email_items = [it for it in items if it["src"] == "email"]
        pool = email_items or items
        if email_items:
            # Latest letter wins (a later notice / extension updates the date).
            # Tie-break: stronger pattern, then later deadline.
            def email_key(it):
                sd = it["src_dt"] or date.min
                return (sd, _qd_rank(it["reason"]), it["deadline"])

            chosen = max(pool, key=email_key)
            out[pa] = chosen["deadline"].isoformat()
            continue
        dates = {it["deadline"] for it in pool}
        if len(dates) == 1:
            out[pa] = dates.pop().isoformat()
            continue
        # Conflicting note-only dates: keep the strongest unique reason, else skip.
        best_rank = max(_qd_rank(it["reason"]) for it in pool)
        strong = {it["deadline"] for it in pool if _qd_rank(it["reason"]) == best_rank}
        if len(strong) == 1:
            out[pa] = strong.pop().isoformat()
    return out



def stage_short(stage: str) -> str:
    s = (stage or "").strip()
    if s in ("不適用（無編號）", "不適用", "無編號"):
        return "無編號"
    return s or "—"


def attr_label(doc: dict) -> str:
    rn = doc.get("current_round")
    rpart = f"R{rn}" if rn not in (None, "") else "R—"
    return f"{rpart} · {stage_short(doc.get('stage') or '')}"


def parse_reply_annotations(round_obj: dict) -> dict[str, str]:
    """Extract date → summary from round notes like 2026-10-09「行政部收到第三方回饋」."""
    out: dict[str, str] = {}
    for note in round_obj.get("notes") or []:
        if not note:
            continue
        for m in re.finditer(
            r"(20\d{2}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)\s*[「\"]([^」\"]+)[」\"]",
            str(note),
        ):
            out[m.group(1).strip()] = m.group(2).strip()
        # also bare: 行政部回覆 2026-09-07 …
        for m in re.finditer(
            r"行政部回覆\s+(20\d{2}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2})?)",
            str(note),
        ):
            out.setdefault(m.group(1).strip(), "行政部回覆")
    return out


def build_email_index(emails: list[dict]) -> dict:
    """Index source emails by file path and (pa, date) for subject lookup."""
    by_file: dict[str, dict] = {}
    by_pa_date: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in emails:
        f = (e.get("file") or "").strip()
        if f:
            by_file[f] = e
        pa = (e.get("pa") or "").strip()
        raw = (e.get("date") or "").strip()
        if not pa or not raw:
            continue
        by_pa_date[(pa, raw)].append(e)
        if len(raw) >= 16 and raw[:16] != raw:
            by_pa_date[(pa, raw[:16])].append(e)
        if len(raw) >= 10 and raw[:10] != raw:
            by_pa_date[(pa, raw[:10])].append(e)
    return {"by_file": by_file, "by_pa_date": by_pa_date}


def _unique_emails(cands: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for e in cands:
        mid = str(e.get("message_id") or e.get("file") or id(e))
        if mid in seen:
            continue
        seen.add(mid)
        out.append(e)
    return out


def _best_email_subject(cands: list[dict]) -> str:
    if not cands:
        return ""

    def score(e: dict) -> tuple[int, int]:
        kind = e.get("kind") or ""
        folder = e.get("folder") or ""
        addr = (e.get("from_addr") or "").lower()
        s = 0
        if kind in _ADMIN_REPLY_KINDS:
            s += 3
        if folder in ADMIN_FOLDERS or "procure@" in addr:
            s += 2
        if kind in {"submission", "progress_inquiry"}:
            s -= 3
        return (s, 1 if (e.get("subject") or "").strip() else 0)

    ranked = sorted(cands, key=score, reverse=True)
    for e in ranked:
        sub = (e.get("subject") or "").strip()
        if sub:
            return sub
    return ""


def email_subject_for_reply(
    email_index: dict | None,
    *,
    pa: str,
    date_raw: str,
    reply_file: str = "",
) -> str:
    """Return the full letter subject for an admin reply, or empty if unknown."""
    if not email_index:
        return ""
    if reply_file:
        em = email_index["by_file"].get(reply_file)
        if em:
            sub = (em.get("subject") or "").strip()
            if sub:
                return sub
    pa = (pa or "").strip()
    date_raw = (date_raw or "").strip()
    if not pa or not date_raw:
        return ""
    by = email_index["by_pa_date"]
    for key in (
        date_raw,
        date_raw[:16] if len(date_raw) >= 16 else "",
        date_raw[:10] if len(date_raw) >= 10 else "",
    ):
        if not key:
            continue
        sub = _best_email_subject(_unique_emails(by.get((pa, key), [])))
        if sub:
            return sub
    return ""


def last_reply_subject(doc: dict, email_index: dict | None) -> str:
    """Full subject of the document's latest admin reply; else source summary."""
    last_raw = (doc.get("last_reply") or "").strip()
    reply_file = ""
    if last_raw:
        for r in doc.get("rounds") or []:
            if (r.get("reply_date") or "").strip() == last_raw:
                reply_file = (r.get("reply") or "").strip()
                break
    sub = email_subject_for_reply(
        email_index,
        pa=doc.get("key") or doc.get("doc_id") or "",
        date_raw=last_raw,
        reply_file=reply_file,
    )
    return sub or (doc.get("last_reply_summary") or "").strip()


def resolve_first_submit(doc: dict) -> tuple[str, bool]:
    """Return (date_str, estimated). Prefer dataset first_submit; else earliest round date."""
    fs = (doc.get("first_submit") or "").strip()
    if fs:
        return fs, False
    candidates: list[tuple[int, float, str]] = []  # priority, ts, raw
    for r in doc.get("rounds") or []:
        for key, pri in (("submission_date", 0), ("resub_date", 1), ("reply_date", 2)):
            raw = r.get(key) or ""
            if not raw:
                continue
            dt = parse_dt(raw)
            if dt:
                candidates.append((pri, dt.timestamp(), raw))
        for rd in r.get("reply_dates") or []:
            if not rd:
                continue
            dt = parse_dt(rd)
            if dt:
                candidates.append((2, dt.timestamp(), rd))
    if not candidates:
        return "", True
    # earliest by time; if tie, prefer submission
    candidates.sort(key=lambda x: (x[1], x[0]))
    pri, _, raw = candidates[0]
    return raw, pri >= 2


def resolve_completed_at(doc: dict) -> str:
    """Best-effort completion / last-event timestamp for closed docs."""
    candidates: list[tuple[float, str]] = []
    ms = doc.get("manual_status") or {}
    if isinstance(ms, dict):
        # Prefer full confirmed_at; date-only counts as that calendar day.
        for key in ("confirmed_at", "date"):
            raw = ms.get(key) or ""
            if not raw:
                continue
            dt = parse_dt(raw)
            if dt:
                candidates.append((dt.timestamp(), str(raw).strip()))
                break  # confirmed_at wins over date when both present
    for raw in (doc.get("last_resubmit"), doc.get("last_reply")):
        if not raw:
            continue
        dt = parse_dt(raw)
        if dt:
            candidates.append((dt.timestamp(), raw))
    for r in doc.get("rounds") or []:
        for key in ("resub_date", "reply_date", "submission_date"):
            raw = r.get(key) or ""
            if not raw:
                continue
            dt = parse_dt(raw)
            if dt:
                candidates.append((dt.timestamp(), raw))
        for rd in r.get("reply_dates") or []:
            if not rd:
                continue
            dt = parse_dt(rd)
            if dt:
                candidates.append((dt.timestamp(), rd))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0])
    return candidates[-1][1]


def board_column_of(status: str | None) -> str:
    """Map a raw Sheet status to a board column. 完成 is not on the board."""
    s = (status or "").strip()
    if not s or s == "完成":
        return ""
    return STATUS_TO_BOARD.get(s, s)


def status_anchor_date(doc: dict) -> str:
    """Date when current status started (for days_in_status)."""
    status = doc.get("status") or ""
    first, _ = resolve_first_submit(doc)
    if status == "完成":
        return resolve_completed_at(doc) or doc.get("last_reply") or first or ""
    if status == "已獲執委會／董事會通過，待同事提交":
        return doc.get("approved_date") or doc.get("last_reply") or first or ""
    if status == "行政部已回覆待同事重交":
        # Oscar 2026-12-01 t131u: optional per-item clock_from (date-only is ok)
        # overrides last_reply as status_since / days_in_status, without changing last_reply itself.
        return (doc.get("clock_from") or doc.get("last_reply") or "")
    if status == "已提交待回覆":
        return doc.get("last_resubmit") or first or ""
    if status in ("排期執委會中", "排期董事會中"):
        return doc.get("schedule_date") or doc.get("last_reply") or first or ""
    if status in THIRD_STATUSES:
        # Oscar 2026-12-29 t344u「跟表上時鐘」: only these two display starts
        # follow the sheet clock_from. Other third-party statuses stay on last_reply.
        pid = str(doc.get("doc_id") or doc.get("key") or "")
        clock = (doc.get("clock_from") or "").strip()
        if clock and (
            (pid == "PA-26-271" and status == "報價進行中")
            or (pid == "科學館與蔚來簽署第二次補充合作協議" and status == "待對方補充資料後交行政")
            # Oscar 2026-12-31: PA-26-328 報價進行中 display start follows
            # clock_from 2026-12-30 15:53 (報價邀請), not last_reply 15:41.
            or (pid == "PA-26-328" and status == "報價進行中")
        ):
            return clock
        return (
            doc.get("last_reply")
            or doc.get("last_resubmit")
            or first
            or ""
        )
    return first or ""


def gap_role_between(prev: dict, nxt: dict | None, status: str, open_end: bool) -> str:
    """Assign interval colour role: admin | edu | third."""
    pk = prev.get("kind") or ""
    pr = prev.get("role") or ""

    if open_end or nxt is None:
        if status == "已提交待回覆":
            return "admin"
        if status in ("行政部已回覆待同事重交", "已獲執委會／董事會通過，待同事提交"):
            return "edu"
        if status in THIRD_STATUSES:
            return "third"
        if pr == "edu" or pk in ("submission", "resubmission", "first_submit"):
            return "admin"
        if pr == "admin" or pk == "admin_reply":
            return "edu"
        return "third"

    nk = nxt.get("kind") or ""
    nr = nxt.get("role") or ""

    # EDU提交 → 行政回覆：行政處理
    if pk in ("submission", "resubmission", "first_submit") and (
        nk == "admin_reply" or nr == "admin"
    ):
        return "admin"
    # 行政回覆 → EDU重交／提交：EDU處理
    if pk == "admin_reply" and nk in ("submission", "resubmission", "first_submit"):
        return "edu"
    # 涉及第三方／甲方節點：間隔用藍色
    if pr == "third" or nr == "third" or pk == "third_party" or nk == "third_party":
        if status in THIRD_STATUSES or pr == "third" or nr == "third":
            return "third"
    # 行政回覆 → 另一則行政回覆：仍算行政段（或第三方跟進中）
    if pk == "admin_reply" and nk == "admin_reply":
        if status in THIRD_STATUSES:
            return "third"
        return "admin"
    # 兩次 EDU 節點之間
    if pr == "edu" and nr == "edu":
        return "edu"
    if pr == "admin" and nr == "edu":
        return "edu"
    if pr == "edu" and nr == "admin":
        return "admin"
    if status in THIRD_STATUSES:
        return "third"
    if pr == "admin":
        return "admin"
    if pr == "edu":
        return "edu"
    return "third"


def build_timeline(
    doc: dict,
    progress: list[dict],
    today_dt: datetime,
    *,
    closed: bool = False,
    email_index: dict | None = None,
) -> dict:
    """nodes + gaps; gaps show days with role colour (admin/edu/third).

    closed=True（已完成）：唔加「至今」open gap；可加完成節點並喺終點收束。
    """
    status = doc.get("status") or ""
    nodes: list[dict] = []
    first, first_est = resolve_first_submit(doc)
    first_dt = parse_dt(first)

    # Ensure first-submit / 紀錄起點 node exists at timeline start
    if first:
        already_sub = any(
            (r.get("submission_date") or "") == first for r in (doc.get("rounds") or [])
        )
        if not already_sub:
            nodes.append(
                {
                    "t": first,
                    "ts": first_dt.timestamp() if first_dt else None,
                    "kind": "first_submit",
                    "role": "edu",
                    "label": "紀錄起點（缺首次提交時間）" if first_est else "首次提交",
                    "detail": "",
                    "who": display_name(doc.get("submitter")),
                    "round": None,
                    "secondary": False,
                }
            )

    rounds = sorted(doc.get("rounds") or [], key=lambda r: (r.get("round") is None, r.get("round") or 0))
    for r in rounds:
        rn = r.get("round")
        sub_raw = r.get("submission_date") or ""
        reply_raw = r.get("reply_date") or ""
        resub_raw = r.get("resub_date") or ""
        reply_dates = r.get("reply_dates") or ([] if not reply_raw else [reply_raw])

        if sub_raw:
            # skip duplicate of first_submit node with same timestamp
            sub_dt = parse_dt(sub_raw)
            nodes.append(
                {
                    "t": sub_raw,
                    "ts": sub_dt.timestamp() if sub_dt else None,
                    "kind": "submission",
                    "role": "edu",
                    "label": f"R{rn} 提交",
                    "detail": r.get("submission_subject") or r.get("label") or "",
                    "who": round_submitter_who(r, doc),
                    "round": rn,
                    "secondary": False,
                }
            )

        annotations = parse_reply_annotations(r)
        seen = set()
        for rd in reply_dates:
            if not rd or rd in seen:
                continue
            seen.add(rd)
            rdt = parse_dt(rd)
            is_main = rd == reply_raw
            summary = ""
            if is_main:
                summary = r.get("reply_summary") or ""
            if not summary:
                summary = annotations.get(rd) or ""
            # fuzzy: annotation key may be date-only while rd has time
            if not summary:
                rd_day = rd[:10]
                for ak, av in annotations.items():
                    if ak.startswith(rd_day) or rd.startswith(ak[:10]):
                        summary = av
                        break
            # 看回覆摘要裡有沒有「第三方」「甲方」或「供應商」，有則標第三方。
            # Oscar 2026-12-10 t275u：按寄件者改行政部只是特例，不套用到其他文件。
            # 特例：PA-26-273(2) 2026-12-09 16:18 Procure 補充資料，維持行政部。
            is_third = bool(summary and ("第三方" in summary or "甲方" in summary or "供應商" in summary))
            doc_key = str(doc.get("key") or doc.get("doc_id") or "")
            if doc_key == "PA-26-273(2)" and str(rd).startswith("2026-12-09 16:18"):
                is_third = False
            subject = email_subject_for_reply(
                email_index,
                pa=doc.get("key") or doc.get("doc_id") or "",
                date_raw=rd,
                reply_file=(r.get("reply") or "") if is_main else "",
            )
            detail = subject or summary
            if not subject and len(detail) > 160:
                detail = detail[:157] + "…"
            role = "third" if is_third else "admin"
            if is_third:
                label = f"R{rn} 第三方／甲方跟進" + ("" if is_main else "")
                kind = "third_party"
            else:
                label = f"R{rn} 行政回覆" + ("" if is_main else "（追加）")
                kind = "admin_reply"
            if summary and is_third:
                # Prefer the concrete event text as label suffix for clarity
                label = summary
            if is_third:
                node_detail = subject or ("" if label == detail else detail)
            else:
                node_detail = detail
            nodes.append(
                {
                    "t": rd,
                    "ts": rdt.timestamp() if rdt else None,
                    "kind": kind,
                    "role": role,
                    "label": label,
                    "detail": node_detail,
                    "who": display_name(r.get("replier") or ("第三方" if is_third else "行政部")),
                    "round": rn,
                    "secondary": False,
                }
            )

        if resub_raw:
            # resub often equals next round submission; still record if distinct
            rdt = parse_dt(resub_raw)
            nodes.append(
                {
                    "t": resub_raw,
                    "ts": rdt.timestamp() if rdt else None,
                    "kind": "resubmission",
                    "role": "edu",
                    "label": f"R{rn} 重交",
                    "detail": "",
                    "who": round_submitter_who(r, doc),
                    "round": rn,
                    "secondary": False,
                }
            )

        # 其他通知：YYYY-MM-DD HH:MM …（例如報價邀請、呈交秘書長）
        sched_raw = (doc.get("schedule_date") or "").strip()
        for note in r.get("notes") or []:
            m = re.search(
                r"其他通知：\s*(20\d{2}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)\s*(.*)",
                str(note),
            )
            if not m:
                continue
            raw, text = m.group(1).strip(), (m.group(2) or "").strip()
            if not raw or raw in seen or raw == (reply_raw or "") or raw == sched_raw:
                continue
            seen.add(raw)
            ndt = parse_dt(raw)
            if len(text) > 160:
                text = text[:157] + "…"
            nodes.append(
                {
                    "t": raw,
                    "ts": ndt.timestamp() if ndt else None,
                    "kind": "notice",
                    "role": "admin",
                    "label": f"R{rn} 通知",
                    "detail": text,
                    "who": display_name(r.get("replier") or "行政部"),
                    "round": rn,
                    "secondary": False,
                }
            )

    def _append_event(raw, *, kind, role, label, detail="", who=""):
        if not raw:
            return
        edt = parse_dt(raw)
        nodes.append(
            {
                "t": raw,
                "ts": edt.timestamp() if edt else None,
                "kind": kind,
                "role": role,
                "label": label,
                "detail": detail or "",
                "who": who or "",
                "round": None,
                "secondary": False,
            }
        )

    meeting = (doc.get("schedule_meeting") or "").strip()
    sched = (doc.get("schedule_date") or "").strip()
    if sched:
        if meeting == "執委會":
            slabel = "排期執委會"
        elif meeting == "董事會":
            slabel = "排期董事會"
        elif meeting:
            slabel = f"排期{meeting}"
        else:
            slabel = "排期會議"
        sdays = doc.get("schedule_days")
        sdetail = f"已過 {sdays} 天" if sdays not in (None, "") else ""
        _append_event(sched, kind="schedule", role="third", label=slabel, detail=sdetail)

    approved = (doc.get("approved_date") or "").strip()
    if approved:
        _append_event(
            approved,
            kind="committee_approval",
            role="third",
            label="執委會／董事會批准",
        )

    resub_ap = (doc.get("resubmit_after_approval") or "").strip()
    if resub_ap:
        rdays = doc.get("approval_resub_days")
        rdetail = f"耗時 {rdays} 天" if rdays not in (None, "") else ""
        _append_event(
            resub_ap,
            kind="resubmit_after_approval",
            role="edu",
            label="批准後再遞交",
            detail=rdetail,
            who=display_name(doc.get("submitter")),
        )

    # Progress inquiry markers (secondary)
    for p in progress:
        if not p.get("linked"):
            continue
        if p.get("pa") != doc.get("key"):
            continue
        raw = p.get("inquiry_date") or p.get("date") or ""
        pdt = parse_dt(raw)
        nodes.append(
            {
                "t": raw,
                "ts": pdt.timestamp() if pdt else None,
                "kind": "progress_inquiry",
                "role": "edu",
                "label": "進度查詢",
                "detail": (p.get("subject") or p.get("summary") or "")[:120],
                "who": display_name(p.get("from")),
                "round": None,
                "secondary": True,
                "closed": bool(p.get("closed")),
            }
        )

    # Completed docs: append a terminal 「完成」 node if we have an end time
    # that is not already the last primary-ish event.
    if closed:
        end_raw = (
            (doc.get("last_resubmit") or "").strip()
            or (doc.get("last_reply") or "").strip()
            or ""
        )
        # Prefer latest among last_reply / last_resubmit / latest round dates
        end_candidates: list[tuple[float, str]] = []
        for raw in (
            doc.get("last_reply"),
            doc.get("last_resubmit"),
            end_raw,
        ):
            if not raw:
                continue
            edt = parse_dt(raw)
            if edt:
                end_candidates.append((edt.timestamp(), raw))
        for r in doc.get("rounds") or []:
            for key in ("resub_date", "reply_date", "submission_date"):
                raw = r.get(key) or ""
                if not raw:
                    continue
                edt = parse_dt(raw)
                if edt:
                    end_candidates.append((edt.timestamp(), raw))
            for rd in r.get("reply_dates") or []:
                if not rd:
                    continue
                edt = parse_dt(rd)
                if edt:
                    end_candidates.append((edt.timestamp(), rd))
        if end_candidates:
            end_candidates.sort(key=lambda x: x[0])
            end_ts, end_t = end_candidates[-1]
            # Only add explicit 完成 marker if no existing node at that instant
            # with a substantive kind (submission/admin_reply/third/resub)
            has_at_end = any(
                n.get("ts") is not None
                and abs(n["ts"] - end_ts) < 1
                and n.get("kind")
                in ("submission", "resubmission", "admin_reply", "third_party", "completed")
                for n in nodes
            )
            if not has_at_end:
                nodes.append(
                    {
                        "t": end_t,
                        "ts": end_ts,
                        "kind": "completed",
                        "role": "edu",
                        "label": "完成",
                        "detail": "",
                        "who": "",
                        "round": None,
                        "secondary": False,
                    }
                )
            else:
                # Tag an existing end node? Prefer adding label only when last
                # node isn't already clearly terminal — leave as-is; closed
                # gaps handle the rest.
                pass

    # Deduplicate nodes: same ts+kind+label keep one; prefer non-first_submit over duplicate submission
    def dedupe(nodes_in: list[dict]) -> list[dict]:
        kind_rank = {
            "first_submit": 0,
            "submission": 1,
            "resubmission": 2,
            "admin_reply": 3,
            "third_party": 3,
            "completed": 5,
            "notice": 3,
            "schedule": 3,
            "committee_approval": 3,
            "resubmit_after_approval": 2,
            "progress_inquiry": 4,
        }
        # Sort first
        def sk(n):
            kr = kind_rank.get(n.get("kind") or "", 9)
            if n.get("ts") is not None:
                return (0, n["ts"], 0 if not n.get("secondary") else 1, kr, n.get("label") or "")
            return (1, 0, 1, kr, n.get("t") or "")

        nodes_in = sorted(nodes_in, key=sk)
        out = []
        seen_keys = set()
        for n in nodes_in:
            key = (n.get("ts"), n.get("t"), n.get("kind"), n.get("label"))
            # Also collapse first_submit that matches a later submission with same t
            if n.get("kind") == "first_submit":
                # keep for now; remove if identical t submission exists
                pass
            if key in seen_keys:
                continue
            seen_keys.add(key)
            out.append(n)
        # Remove first_submit if any submission/resub with same t exists
        times_sub = {
            (n.get("ts"), n.get("t"))
            for n in out
            if n.get("kind") in ("submission", "resubmission")
        }
        cleaned = []
        for n in out:
            if n.get("kind") == "first_submit" and (n.get("ts"), n.get("t")) in times_sub:
                continue
            cleaned.append(n)
        # Collapse identical t+role consecutive resubmission+submission
        final = []
        for n in cleaned:
            if final:
                prev = final[-1]
                if (
                    prev.get("ts") == n.get("ts")
                    and prev.get("t") == n.get("t")
                    and prev.get("role") == n.get("role")
                    and {prev.get("kind"), n.get("kind")} <= {"submission", "resubmission"}
                ):
                    # keep submission label if available
                    if n.get("kind") == "submission":
                        final[-1] = n
                    continue
            final.append(n)
        return final

    nodes = dedupe(nodes)

    # Build gaps between primary (non-secondary) nodes; progress stays as markers only
    primary = [n for n in nodes if not n.get("secondary")]
    gaps: list[dict] = []
    today_str = today_dt.strftime("%Y-%m-%d %H:%M")

    for i, cur in enumerate(primary):
        nxt = primary[i + 1] if i + 1 < len(primary) else None
        start_dt = parse_dt(cur.get("t"))
        if nxt is None:
            if closed:
                # Completed: no open-to-today gap; timeline ends at last event
                continue
            # open gap to today for incomplete docs
            end_dt = today_dt
            end_t = today_str
            open_end = True
            role = gap_role_between(cur, None, status, True)
            # Oscar 2026-12-01 t131u: optional clock_from (date-only ok) moves
            # the open-gap start without adding a timeline node. The interval
            # from the last event to clock_from is attributed to admin
            # (quote-end / bid handover). Only applies when clock_from is set.
            clock_raw = (doc.get("clock_from") or "").strip()
            clock_dt = parse_dt(clock_raw) if clock_raw else None
            if (
                status == "行政部已回覆待同事重交"
                and clock_dt
                and start_dt
                and clock_dt > start_dt
                and clock_dt < end_dt
            ):
                mid_days = days_between(start_dt, clock_dt)
                gaps.append(
                    {
                        "from_t": cur.get("t"),
                        "to_t": clock_raw,
                        "from_ts": cur.get("ts"),
                        "to_ts": clock_dt.timestamp(),
                        "days": mid_days,
                        "role": "admin",
                        "open": False,
                        "label": f"{mid_days if mid_days is not None else '—'} 天",
                    }
                )
                days = days_between(clock_dt, end_dt)
                gaps.append(
                    {
                        "from_t": clock_raw,
                        "to_t": end_t,
                        "from_ts": clock_dt.timestamp(),
                        "to_ts": end_dt.timestamp(),
                        "days": days,
                        "role": role,  # admin | edu | third
                        "open": True,
                        "label": f"至今 {days if days is not None else '—'} 天",
                    }
                )
            else:
                days = days_between(start_dt, end_dt)
                gaps.append(
                    {
                        "from_t": cur.get("t"),
                        "to_t": end_t,
                        "from_ts": cur.get("ts"),
                        "to_ts": end_dt.timestamp(),
                        "days": days,
                        "role": role,  # admin | edu | third
                        "open": True,
                        "label": f"至今 {days if days is not None else '—'} 天",
                    }
                )
        else:
            end_dt = parse_dt(nxt.get("t"))
            role = gap_role_between(cur, nxt, status, False)
            days = days_between(start_dt, end_dt)
            # Skip zero-length gaps (same instant)
            same_ts = (
                cur.get("ts") is not None
                and nxt.get("ts") is not None
                and abs(cur["ts"] - nxt["ts"]) < 1
            )
            if same_ts or (cur.get("t") and cur.get("t") == nxt.get("t") and (days or 0) == 0):
                continue
            gaps.append(
                {
                    "from_t": cur.get("t"),
                    "to_t": nxt.get("t"),
                    "from_ts": cur.get("ts"),
                    "to_ts": nxt.get("ts"),
                    "days": days,
                    "role": role,
                    "open": False,
                    "label": f"{days if days is not None else '—'} 天",
                }
            )

    times = [n["ts"] for n in nodes if n.get("ts") is not None]
    for g in gaps:
        if g.get("from_ts") is not None:
            times.append(g["from_ts"])
        if g.get("to_ts") is not None:
            times.append(g["to_ts"])
    span = {"min_ts": min(times), "max_ts": max(times)} if times else None

    return {"nodes": nodes, "gaps": gaps, "span": span}



def compute_time_share(gaps: list[dict] | None) -> dict:
    """Sum gap days by role (admin/edu/third); pcts sum to 100 when total > 0."""
    admin_days = 0.0
    edu_days = 0.0
    third_days = 0.0
    for g in gaps or []:
        raw = g.get("days")
        if raw is None or raw == "":
            continue
        try:
            d = float(raw)
        except (TypeError, ValueError):
            continue
        if d < 0:
            d = 0.0
        role = g.get("role") or ""
        if role == "admin":
            admin_days += d
        elif role == "edu":
            edu_days += d
        elif role == "third":
            third_days += d
    total = admin_days + edu_days + third_days

    def pct(part: float) -> float:
        if total <= 0:
            return 0.0
        return round(100.0 * part / total, 1)

    ap, ep, tp = pct(admin_days), pct(edu_days), pct(third_days)
    if total > 0:
        diff = round(100.0 - (ap + ep + tp), 1)
        if abs(diff) >= 0.05:
            # Nudge the largest share so percentages total 100
            parts = [("admin", ap), ("edu", ep), ("third", tp)]
            parts.sort(key=lambda x: -x[1])
            key = parts[0][0]
            if key == "admin":
                ap = round(ap + diff, 1)
            elif key == "edu":
                ep = round(ep + diff, 1)
            else:
                tp = round(tp + diff, 1)

    return {
        "admin_days": round(admin_days, 1),
        "edu_days": round(edu_days, 1),
        "third_days": round(third_days, 1),
        "total_days": round(total, 1),
        "admin_pct": ap if total > 0 else 0.0,
        "edu_pct": ep if total > 0 else 0.0,
        "third_pct": tp if total > 0 else 0.0,
    }


def pa_sort_key(doc_id: str | None):
    """Sort PA ids numerically; missing ids last."""
    s = (doc_id or "").strip()
    if not s:
        return (2, 0, 0, 0, "")
    m = re.match(r"^PA-(\d+)-(\d+)(?:\((\d+)\))?", s, re.I)
    if m:
        return (0, int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), s.upper())
    return (1, 0, 0, 0, s.upper())


def half_hour_bucket(dt: datetime) -> int:
    """0..47 index for 00:00, 00:30, ..."""
    return dt.hour * 2 + (1 if dt.minute >= 30 else 0)


def bucket_label(i: int) -> str:
    h = i // 2
    m = 30 if i % 2 else 0
    return f"{h:02d}:{m:02d}"


def analyze_admin_bursts(email_events: list[dict], near_sec: int = 60) -> str:
    """List chains of ≥2 emails with adjacent gaps ≤ near_sec (1 minute). No analysis prose."""
    rows = [e for e in email_events if e.get("ts") is not None]
    rows.sort(key=lambda e: e["ts"])
    lines = ["【連續寄出情況】"]
    # clusters: adjacent gaps ≤ near_sec, group size ≥ 2
    clusters = []
    i = 0
    while i < len(rows):
        j = i + 1
        while j < len(rows) and rows[j]["ts"] - rows[j - 1]["ts"] <= near_sec:
            j += 1
        if j - i >= 2:
            clusters.append(rows[i:j])
            i = j
        else:
            i += 1
    if not clusters:
        lines.append("無。")
    else:
        for c in clusters:
            span = c[-1]["ts"] - c[0]["ts"]
            lines.append(
                f"· {c[0].get('t')}–{c[-1].get('t')}（{len(c)} 封，跨 {span:.0f}s）："
                + "；".join(
                    f"{(e.get('pa') or '—')}「{(e.get('subject') or '')[:28]}」" for e in c[:4]
                )
                + ("…" if len(c) > 4 else "")
            )
    return "\n".join(lines)


def build_email_stats(email_events: list[dict]) -> dict:
    total = len(email_events)
    on_n = sum(1 for e in email_events if e.get("off_hours") is False)
    off_n = sum(1 for e in email_events if e.get("off_hours") is True)
    unk = total - on_n - off_n

    admin = [e for e in email_events if e.get("role") == "admin"]
    edu = [e for e in email_events if e.get("role") == "edu"]

    def on_off(rows):
        on = sum(1 for e in rows if e.get("off_hours") is False)
        off = sum(1 for e in rows if e.get("off_hours") is True)
        return {"on": on, "off": off, "total": len(rows)}

    by_stage = {}
    for e in admin:
        st = STAGE_LABEL_ZH.get(e.get("stage") or "", e.get("stage") or "未分類")
        if e.get("stage") == "不適用（無編號）":
            st = "無編號"
        elif not e.get("stage"):
            st = "未分類"
        else:
            st = e.get("stage")
        by_stage.setdefault(st, {"on": 0, "off": 0, "total": 0})
        by_stage[st]["total"] += 1
        if e.get("off_hours") is True:
            by_stage[st]["off"] += 1
        elif e.get("off_hours") is False:
            by_stage[st]["on"] += 1

    by_kind = {}
    for e in admin:
        k = e.get("kind") or "other"
        label = KIND_LABEL_ZH.get(k, k)
        by_kind.setdefault(label, {"on": 0, "off": 0, "total": 0, "kind": k})
        by_kind[label]["total"] += 1
        if e.get("off_hours") is True:
            by_kind[label]["off"] += 1
        elif e.get("off_hours") is False:
            by_kind[label]["on"] += 1

    # Half-hour buckets for ALL emails, stacked by stage (or kind if no stage)
    buckets = []
    for i in range(48):
        buckets.append({"i": i, "label": bucket_label(i), "total": 0, "by_type": {}})

    type_keys = set()
    for e in email_events:
        ts = e.get("ts")
        if ts is None:
            continue
        dt = datetime.fromtimestamp(ts, TZ)
        bi = half_hour_bucket(dt)
        st = e.get("stage") or ""
        if st == "不適用（無編號）":
            typ = "無編號"
        elif st:
            typ = st
        else:
            typ = KIND_LABEL_ZH.get(e.get("kind") or "", e.get("kind") or "其他")
        type_keys.add(typ)
        buckets[bi]["total"] += 1
        buckets[bi]["by_type"][typ] = buckets[bi]["by_type"].get(typ, 0) + 1

    # Peak half-hour
    peak = max(buckets, key=lambda b: b["total"]) if buckets else None

    # Analysis text (繁中, no 快/慢)
    def pct(n, d):
        return round(100.0 * n / d, 1) if d else 0.0

    # Weekday distribution (0=Mon … 6=Sun); pct vs all admin emails
    WEEKDAY_ZH = [
        "星期一",
        "星期二",
        "星期三",
        "星期四",
        "星期五",
        "星期六",
        "星期日",
    ]
    WEEKDAY_CODE = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    by_weekday = {}
    for i, label in enumerate(WEEKDAY_ZH):
        by_weekday[label] = {
            "code": WEEKDAY_CODE[i],
            "weekday": i,
            "count": 0,
            "pct": 0.0,
            "on": 0,
            "off": 0,
        }
    unk_wd = 0
    for e in email_events:
        wd = e.get("weekday")
        if wd is None or not isinstance(wd, int) or wd < 0 or wd > 6:
            unk_wd += 1
            continue
        label = WEEKDAY_ZH[wd]
        by_weekday[label]["count"] += 1
        if e.get("off_hours") is True:
            by_weekday[label]["off"] += 1
        elif e.get("off_hours") is False:
            by_weekday[label]["on"] += 1
    for label, v in by_weekday.items():
        v["pct"] = pct(v["count"], total)

    weekday_labels = WEEKDAY_ZH[:5]
    weekday_count = sum(by_weekday[l]["count"] for l in weekday_labels)
    weekend_count = by_weekday["星期六"]["count"] + by_weekday["星期日"]["count"]
    weekday_weekdays = {
        "count": weekday_count,
        "pct": pct(weekday_count, total),
        "weekend_count": weekend_count,
        "weekend_pct": pct(weekend_count, total),
        "by_day": [
            {
                "label": l,
                "code": by_weekday[l]["code"],
                "count": by_weekday[l]["count"],
                "pct": by_weekday[l]["pct"],
                "on": by_weekday[l]["on"],
                "off": by_weekday[l]["off"],
            }
            for l in weekday_labels
        ],
        "summary": (
            f"平日合計 {weekday_count} 封（{pct(weekday_count, total)}%）；"
            f"週末合計 {weekend_count} 封（{pct(weekend_count, total)}%）。"
            if total
            else "平日合計 0 封；週末合計 0 封。"
        ),
    }

    lines = []
    lines.append(
        f"共收錄 {total} 封相關電郵。"
        f"辦公時間定義為平日 09:00–18:30（Asia/Macau）；平日此時段以外及週末計入非辦公時間。"
    )
    if total:
        lines.append(
            f"整體：辦公時間 {on_n} 封（{pct(on_n, total)}%）、"
            f"非辦公時間 {off_n} 封（{pct(off_n, total)}%）"
            + (f"、未能判定 {unk} 封。" if unk else "。")
        )
    # 星期一至星期五比率（相對全部電郵）
    wd_parts = [
        f"{l} {by_weekday[l]['count']} 封（{by_weekday[l]['pct']}%）"
        for l in weekday_labels
    ]
    lines.append(
        "按星期："
        + "；".join(wd_parts)
        + f"；週末合計 {weekend_count} 封（{pct(weekend_count, total)}%）。"
        f"平日合計 {weekday_count} 封（{pct(weekday_count, total)}%）。"
    )
    if by_stage:
        parts = []
        for st, v in sorted(by_stage.items(), key=lambda x: -x[1]["total"]):
            parts.append(
                f"{st} {v['total']} 封（辦公時間 {pct(v['on'], v['total'])}%／非辦公時間 {pct(v['off'], v['total'])}%）"
            )
        if parts:
            lines.append("按文件類型：" + "；".join(parts) + "。")
    if peak and peak["total"]:
        lines.append(
            f"半小時時段高峰：{peak['label']} 起共 {peak['total']} 封。"
        )

    return {
        "total": total,
        "on_hours": on_n,
        "off_hours": off_n,
        "unknown": unk,
        "admin": on_off(admin),
        "edu": on_off(edu),
        "by_stage": by_stage,
        "by_kind": by_kind,
        "by_weekday": by_weekday,
        "weekday_weekdays": weekday_weekdays,
        "half_hour": buckets,
        "type_keys": sorted(type_keys),
        "peak": {"label": peak["label"], "total": peak["total"]} if peak else None,
        "analysis": "\n".join(lines),
        "work_hours": "09:00–18:30",
        "off_hours_def": "18:31–08:59（平日）及週末",
    }


def main() -> None:
    ds = json.loads((PROCURE / "dataset.json").read_text(encoding="utf-8"))
    generated_at = ds.get("generated_at") or ""
    # Display-layer today for JS countdown / page calendar: real Asia/Macau date.
    # Do not keep leftover dataset["today"] after midnight (dataset itself is unchanged).
    today_dt = datetime.now(TZ)
    today_d = today_dt.date()
    today = today_d.strftime("%Y-%m-%d")

    docs_all = ds.get("documents") or []
    incomplete = [d for d in docs_all if (d.get("status") or "") != "完成"]
    completed = [d for d in docs_all if (d.get("status") or "") == "完成"]
    progress = ds.get("progress_inquiries") or []
    emails = ds.get("emails") or []
    email_index = build_email_index(emails)
    sheet_by_id = load_sheet_row_map()
    quote_deadline_map = build_quote_deadline_map(docs_all, emails)

    # Keep every incomplete local status visible. Official 6 columns stay first;
    # unmapped leftover statuses (e.g. 行政部與甲方跟進中) are appended after them.
    present = {((d.get("status") or "").strip()) for d in incomplete if (d.get("status") or "").strip()}
    extra_cols = []
    for s in sorted(present):
        col = board_column_of(s)
        if col and col not in STATUS_ORDER and col not in extra_cols:
            extra_cols.append(col)
    if extra_cols:
        for col in extra_cols:
            STATUS_ORDER.append(col)
            print(f"WARNING: unexpected status column {col!r} kept on board (appended after official 6)")

    def doc_sort(d):
        col = board_column_of(d.get("status") or "")
        try:
            si = STATUS_ORDER.index(col)
        except ValueError:
            si = 99
        return (si, d.get("key") or "")

    incomplete_sorted = sorted(incomplete, key=doc_sort)

    def build_doc_viz(d: dict, *, closed: bool = False) -> dict:
        fu = d.get("follow_up") or []
        first, _est = resolve_first_submit(d)
        anchor = status_anchor_date(d)
        completed_at = resolve_completed_at(d) if closed else ""
        dis = days_since(anchor, today_d)
        dsfs = days_since(first, today_d)
        # Process span for completed: first_submit → completed_at
        process_days = None
        if closed and first and completed_at:
            process_days = days_between(parse_dt(first), parse_dt(completed_at))
            if process_days is not None:
                process_days = int(process_days) if float(process_days).is_integer() else process_days
        timeline = build_timeline(
            d, progress, today_dt, closed=closed, email_index=email_index
        )
        time_share = compute_time_share(timeline.get("gaps") or [])
        # Completed: prefer first→completed_at; else gaps total / timeline span
        if closed and process_days is None:
            if time_share.get("total_days"):
                process_days = time_share["total_days"]
            else:
                span = timeline.get("span") or {}
                if span.get("min_ts") is not None and span.get("max_ts") is not None:
                    process_days = round(
                        max(0.0, (span["max_ts"] - span["min_ts"]) / 86400.0), 1
                    )
            if process_days is not None and float(process_days).is_integer():
                process_days = int(process_days)
        pid = d.get("key") or d.get("doc_id") or ""
        award = extract_award_fields(
            d,
            sheet_by_id.get(str(pid)) or sheet_by_id.get(display_doc_id(str(pid))),
        )
        # Sort helper: explicit award_date, else completed_at for closed docs
        award_sort = award.get("award_date") or (completed_at if closed else "") or ""
        title = TITLE_DISPLAY_OVERRIDES.get(str(pid)) or d.get("title") or ""
        reply_headline = last_reply_subject(d, email_index)
        return {
            "id": pid,
            "stage": d.get("stage") or "",
            "title": title,
            "status": d.get("status") or "",
            "board_column": "" if closed else board_column_of(d.get("status") or ""),
            "status_group": (
                "completed" if closed else STATUS_GROUP.get(d.get("status") or "", "other")
            ),
            "attr_label": attr_label(d),
            "submitter": display_name(d.get("submitter")),
            "follow_up": [display_name(x) for x in fu]
            if isinstance(fu, list)
            else [display_name(fu)],
            "first_submit": first,
            "status_since": anchor,
            "completed_at": completed_at if closed else "",
            "days_in_status": dis,
            "days_since_first_submit": dsfs,
            "process_days": process_days,
            "current_round": d.get("current_round"),
            "last_reply": d.get("last_reply") or "",
            "last_reply_summary": reply_headline[:500] if reply_headline else "",
            "notes": [str(n).strip() for n in (d.get("notes") or []) if str(n).strip()],
            # Display-layer: 開支許可 means the quoting period has ended; hide countdown.
            "quote_deadline": (
                ""
                if (d.get("stage") or "") == "開支許可"
                else (quote_deadline_map.get(str(pid) or "") or "")
            ),
            "last_resubmit": d.get("last_resubmit") or "",
            "admin_clock_from": d.get("admin_clock_from") or "",
            "days_since_reply": d.get("days_since_reply"),
            "n_rounds": d.get("n_rounds"),
            "admin_total": d.get("admin_total"),
            "colleague_total": d.get("colleague_total"),
            "time_share": time_share,
            "timeline": timeline,
            # Award / budget (Sheet columns optional; null → UI shows 待補)
            "awarded_supplier": award.get("awarded_supplier"),
            "budget_amount": award.get("budget_amount"),
            "award_amount": award.get("award_amount"),
            "award_date": award.get("award_date"),
            "award_sort_date": award_sort or None,
            "schedule_meeting": d.get("schedule_meeting") or "",
            "schedule_date": d.get("schedule_date") or "",
            "schedule_days": d.get("schedule_days"),
            "approved_date": d.get("approved_date") or "",
            "resubmit_after_approval": d.get("resubmit_after_approval") or "",
            "approval_resub_days": d.get("approval_resub_days"),
        }

    viz_docs = [build_doc_viz(d, closed=False) for d in incomplete_sorted]

    # Re-sort within each status by days_in_status desc
    viz_docs.sort(
        key=lambda d: (
            STATUS_ORDER.index(d.get("board_column") or "")
            if (d.get("board_column") or "") in STATUS_ORDER
            else 99,
            -(d.get("days_in_status") if d.get("days_in_status") is not None else -1),
            d.get("id") or "",
        )
    )

    # Completed: newest completion first; then longer process span
    viz_completed = [build_doc_viz(d, closed=True) for d in completed]

    def completed_sort_key(d):
        ca = parse_dt(d.get("completed_at") or "")
        return (
            -(ca.timestamp() if ca else 0),
            -(d.get("process_days") if d.get("process_days") is not None else -1),
            d.get("id") or "",
        )

    viz_completed.sort(key=completed_sort_key)

    # Display-only: if a Form 2 /(2) item exists, hide the still-open Form 1
    # counterpart from the incomplete board. Do not mark Form 1 as 完成.
    # Already-completed Form 1 items (e.g. 168, 194) stay on the completed tab.
    form2_bases = {
        d["id"][:-3]
        for d in (viz_docs + viz_completed)
        if (d.get("id") or "").endswith("(2)")
    }
    hidden_form1 = []
    kept_docs = []
    for d in viz_docs:
        did = d.get("id") or ""
        if did and not did.endswith("(2)") and did in form2_bases:
            d["hidden_on_board"] = True
            d["superseded_by"] = did + "(2)"
            hidden_form1.append(d)
        else:
            d["hidden_on_board"] = False
            kept_docs.append(d)
    viz_docs = kept_docs

    hidden_by_id = {d["id"]: d for d in hidden_form1}

    def attach_form1_predecessor(d: dict) -> None:
        did = d.get("id") or ""
        if not did.endswith("(2)"):
            return
        pred = hidden_by_id.get(did[:-3])
        if not pred:
            return
        d["form1_predecessor"] = {
            "id": pred.get("id"),
            "stage": pred.get("stage"),
            "status": pred.get("status"),
            "attr_label": pred.get("attr_label"),
            "submitter": pred.get("submitter"),
            "follow_up": pred.get("follow_up") or [],
            "title": pred.get("title"),
            "first_submit": pred.get("first_submit"),
            "status_since": pred.get("status_since"),
            "last_reply": pred.get("last_reply"),
            "last_resubmit": pred.get("last_resubmit"),
            "days_in_status": pred.get("days_in_status"),
            "current_round": pred.get("current_round"),
            "collapsed": True,
        }

    for d in viz_docs + viz_completed:
        attach_form1_predecessor(d)

    if hidden_form1:
        print(
            "hidden_form1_on_board="
            + ", ".join(
                f"{d['id']}->{d.get('superseded_by')} (status={d.get('status')})"
                for d in hidden_form1
            )
        )

    email_events = []
    for e in emails:
        raw = e.get("date") or ""
        dt = parse_dt(e.get("date_iso") or raw)
        off = is_off_hours(dt)
        role = role_of_email(e)
        # Display time to the second when available
        if dt:
            t_disp = dt.strftime("%Y-%m-%d %H:%M:%S")
        else:
            t_disp = raw
        email_events.append(
            {
                "t": t_disp,
                "ts": dt.timestamp() if dt else None,
                "iso": e.get("date_iso") or "",
                "role": role,
                "folder": e.get("folder") or "",
                "kind": e.get("kind") or "",
                "kind_label": KIND_LABEL_ZH.get(e.get("kind") or "", e.get("kind") or ""),
                "pa": e.get("pa") or "",
                "stage": e.get("stage") or "",
                "subject": (e.get("subject") or "")[:160],
                "from": display_name(e.get("from_name") or e.get("from_addr")),
                "from_addr": e.get("from_addr") or "",
                "off_hours": off,
                "weekday": dt.weekday() if dt else None,
            }
        )
    email_events.sort(key=lambda x: (x["ts"] is None, -(x["ts"] or 0)))

    # Oscar 2026-10-27: email tab / stats = 行政部 only (no EDU)
    email_events = [e for e in email_events if e.get("role") == "admin"]

    email_stats = build_email_stats(email_events)
    # Attach burst / near-simultaneous send notes
    email_stats["analysis"] = (
        email_stats.get("analysis") or ""
    ).rstrip() + "\n" + analyze_admin_bursts(email_events)

    progress_slim = []
    inc_keys = {d["id"] for d in viz_docs}
    for p in progress:
        if not p.get("linked") or p.get("pa") not in inc_keys:
            continue
        progress_slim.append(
            {
                "pa": p.get("pa"),
                "t": p.get("inquiry_date") or p.get("date"),
                "from": display_name(p.get("from")),
                "subject": (p.get("subject") or "")[:120],
                "closed": bool(p.get("closed")),
                "days": p.get("days"),
            }
        )

    status_counts = {s: 0 for s in STATUS_ORDER}
    for d in viz_docs:
        col = d.get("board_column") or d.get("status") or ""
        if not col:
            continue
        if col in status_counts:
            status_counts[col] += 1
        else:
            status_counts[col] = status_counts.get(col, 0) + 1

    submitters = sorted(
        {
            (d.get("submitter") or "").strip()
            for d in (viz_docs + viz_completed)
            if (d.get("submitter") or "").strip()
        },
        key=lambda s: s.casefold(),
    )

    def apply_display_ids(items: list[dict]) -> None:
        for item in items:
            item["display_id"] = display_doc_id(item.get("id"))
            pred = item.get("form1_predecessor")
            if isinstance(pred, dict):
                pred["display_id"] = display_doc_id(pred.get("id"))
            if item.get("superseded_by"):
                item["superseded_by_display"] = display_doc_id(item.get("superseded_by"))

    apply_display_ids(viz_docs)
    apply_display_ids(viz_completed)
    apply_display_ids(hidden_form1)
    for e in email_events:
        e["display_pa"] = display_doc_id(e.get("pa"))
    for p in progress_slim:
        p["display_pa"] = display_doc_id(p.get("pa"))

    viz = {
        "meta": {
            "title": "教育部工作文件進程（不包括HR）",
            "subtitle": "",
            "generated_at": today_dt.strftime("%Y-%m-%d %H:%M"),
            "source_generated_at": generated_at,
            "today": today,
            "timezone": "Asia/Macau",
            "work_hours": "09:00–18:30",
            "incomplete_count": len(viz_docs),
            "completed_count": len(viz_completed),
            "overview_count": len(viz_docs) + len(viz_completed),
            "email_count": len(email_events),
            "email_on_hours": email_stats["on_hours"],
            "email_off_hours": email_stats["off_hours"],
            "progress_linked_count": len(progress_slim),
            "status_order": STATUS_ORDER,
            "status_counts": status_counts,
            "submitters": submitters,
            "notes": [
                "未完成＝目前狀態唔係「完成」；已完成只見「已完成」分頁及總覽列表，不在看板室狀態列",
                "總覽看板六欄由左至右：待同事重交、待對方補充、報價進行中、已提交待回覆、排期執委會／董事會、已獲執委會／董事會通過待同事提交；第 4 欄為「已提交待回覆」",
                "「排期執委會中」與「排期董事會中」合成「排期執委會／董事會」；卡片可顯示是執委會還是董事會",
                "時間線由首次提交／紀錄起點起；節點之間色塊＝間隔天數（紅＝行政部、綠＝EDU、藍＝第三方）",
                "時間比例＝各角色間隔天數佔比（行政部／EDU／第三方；未完成含至今 open gap）",
                "已完成案時間線喺最後事件收束，唔再延伸至今日；文件總天數＝首次／起點→完成",
                "辦公時間＝平日 09:00–18:30 Asia/Macau；其餘平日時段及週末＝非辦公時間",
                "獲判給的供應商／預算金額／最終判給金額：Sheet 欄位就緒後自動帶入；未補顯示「待補」",
                "排期會議／排期日期／排期已過天數、批准日期與批准後再遞交：有資料才顯示",
                "報價結束日取自電郵／備註所載結束日期（不是信件寄出日），按 Asia/Macau 曆日倒計時；當天顯示「報價今天結束」，之後顯示「已過報價結束期 N 日」，之前顯示「距報價結束還有 N 日」。只改顯示，不因報價期結束改狀態或時鐘。開支許可階段不再顯示截標／報價結束倒計時",
                "已有對應 (2)／Form 2 的未完成 Form 1，不在未完成看板單獨展示，狀態不改為完成；可在 Form 2 詳情展開查看 Form 1 紀錄。已完成分頁的 Form 1 維持原樣",
            ],
        },
        "documents": viz_docs,
        "completed_documents": viz_completed,
        "hidden_form1": hidden_form1,
        "emails": email_events,
        "email_stats": email_stats,
        "progress": progress_slim,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = DATA_DIR / "viz.json"
    out.write_text(json.dumps(viz, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size} bytes)")
    print(
        f"incomplete={len(viz_docs)} completed={len(viz_completed)} "
        f"hidden_form1={len(hidden_form1)} "
        f"emails={len(email_events)} off={email_stats['off_hours']} status={status_counts}"
    )
    qd_n = sum(1 for d in (viz_docs + viz_completed) if d.get("quote_deadline"))
    qd_preview = ", ".join(
        f"{d['id']}={d['quote_deadline']}"
        for d in (viz_docs + viz_completed)
        if d.get("quote_deadline")
    )
    print(f"quote_deadlines={qd_n} {qd_preview}")


if __name__ == "__main__":
    main()
