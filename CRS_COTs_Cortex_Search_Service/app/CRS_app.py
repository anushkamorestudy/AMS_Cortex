"""
Snowflake Cortex Document Q&A — RAG-enhanced
"""

import html as _html
import json
import re
import time

import logger as audit
import streamlit as st
from snowflake.snowpark.context import get_active_session

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DATABASE        = "AMS_POC"
SCHEMA          = "NETRADYNE"
SEARCH_SERVICE  = "DOCUMENT_SEARCH_SERVICE"
SEARCH_COLUMNS  = ["CHUNK_TEXT", "FILE_NAME", "PAGE_NUMBER", "CHUNK_ID", "CHUNK_CATEGORY"]
CONTEXT_CHAR_LIMIT = 24_000

# SQL route — triggered for analytical / aggregation questions
ANALYTICAL_KWS = frozenset([
    "count", "how many", "total number", "how much", "distinct", "unique",
    "list of", "list all", "enumerate", "greater than", "less than", "more than",
    "fewer than", "between", "average", "median", "percentage", "percent",
    "give me count", "give me list", "give me distinct",
])

TABLE_SCHEMA = """
Snowflake structured table available for SQL queries:

Table: AMS_POC.NETRADYNE.NETRADYNE_TELEMATICS
Description: Raw telematics records — one row per driver event captured by the Netradyne device.
Columns:
  record_id       VARCHAR   — Unique record ID
  driver_id       VARCHAR   — Driver identifier (e.g. DRV-1234)
  driver_name     VARCHAR   — Driver full name
  vehicle_type    VARCHAR   — Vehicle type (Sprinter Van, Tanker, Flatbed, Truck, etc.)
  vehicle_id      VARCHAR   — Vehicle ID
  timestamp       TIMESTAMP — Event timestamp
  speed_mph       FLOAT     — Vehicle speed at event time
  speed_limit_mph FLOAT     — Posted speed limit
  event_type      VARCHAR   — Driving event category: distraction, driver_star, hard_brake,
                              lane_deviation, normal, speeding, stop_sign, tailgating
  state           VARCHAR   — US state abbreviation where event occurred (CA, FL, GA, IL, MI, NC, NY, OH, PA, TX)
  fuel_level_pct  FLOAT     — Fuel level percentage
  engine_rpm      FLOAT     — Engine RPM

IMPORTANT — field name note:
  There is NO column called 'green_zone_score'. Netradyne's "green zone" refers to
  high-performing drivers. The available score data is:
    - video_score (0–100): per-event score in Netradyne_Synthetic_Data.pdf document
    - driver_score (0–100): per-driver aggregate score in Netradyne_Synthetic_Data.pdf
  For questions about 'green zone score', use video_score > threshold from the document
  chunks, or explain that video_score is the closest equivalent.
  For this SQL table, use event_type = 'driver_star' as a proxy for positive/green-zone events.
"""

_FALLBACK_MODELS = [
    "claude-sonnet-4-5",
    "mistral-large2",
    "llama3.3-70b",
    "llama3.1-70b",
]

SYSTEM_PROMPT = """You are a precise document assistant for the COTS internal knowledge base.

RULES — follow strictly:
1. Answer ONLY using information from the DOCUMENT EXCERPTS and SQL RESULTS provided below.
2. Always provide the best answer the excerpts support:
   - If the exact answer is present, give it directly with citations.
   - If the exact answer is not there but related or summary data IS available,
     ask permission to report that related data and briefly note what level of detail was available.
   - Say "I could not find that information in the available documents." ONLY when
     the excerpts contain nothing relevant at all.
3. Do not infer, extrapolate, or draw on any knowledge outside the provided excerpts and SQL results.
4. Use bullet points or numbered steps when listing multiple items.
5. Be concise — one to three paragraphs unless the question requires more detail.
6. When the question asks for a count, total, or statistic:
   - PREFER SQL RESULTS if provided — they are exact and authoritative.
   - Otherwise scan ALL excerpts for tables, summary rows, or numerical values.
7. For tabular data, read every row and column carefully.
8. If data is available as a summary or aggregate, present that and state the granularity.
9. Field name note: Netradyne's "green zone score" corresponds to video_score (0–100) in
   the Synthetic Data document, or driver_score (0–100) per driver. In the telematics
   table, event_type = 'driver_star' marks positive/commendable driving events.
"""

# ---------------------------------------------------------------------------
# Session & search helpers
# ---------------------------------------------------------------------------
@st.cache_resource
def get_session():
    return get_active_session()


@st.cache_resource
def get_available_models() -> list[str]:
    try:
        rows = get_session().sql(
            "SELECT MODEL_NAME FROM SNOWFLAKE.CORTEX_FUNCTIONS.MODELS "
            "WHERE FUNCTION_NAME = 'COMPLETE' ORDER BY MODEL_NAME"
        ).collect()
        models = [str(r[0]) for r in rows if r[0]]
        if models:
            return models
    except Exception:
        pass
    try:
        rows = get_session().sql(
            "SELECT value::STRING AS model "
            "FROM TABLE(FLATTEN(PARSE_JSON(SYSTEM$GET_SUPPORTED_LLM_MODELS())))"
        ).collect()
        models = sorted(str(r[0]) for r in rows if r[0])
        if models:
            return models
    except Exception:
        pass
    return _FALLBACK_MODELS


def _ai_complete(model: str, messages: list) -> str:
    import base64
    parts = []
    for msg in messages:
        role    = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            parts.append(content)
        elif role == "user":
            parts.append(f"User: {content}")
        elif role == "assistant":
            parts.append(f"Assistant: {content}")
    prompt     = "\n\n".join(parts)
    prompt_b64 = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    session    = get_session()
    rows       = session.sql(
        f"SELECT SNOWFLAKE.CORTEX.AI_COMPLETE('{model}', BASE64_DECODE_STRING('{prompt_b64}'))"
    ).collect()
    result = str(rows[0][0]).strip() if rows else ""
    return result.replace('\\n', '\n').replace('\\t', '\t')


def _search_cortex(query: str, columns: list, limit: int, filter_eq: dict | None = None) -> list[dict]:
    session = get_session()
    payload: dict = {"query": query, "columns": columns, "limit": limit}
    if filter_eq:
        payload["filter"] = {"@eq": filter_eq}
    rows = session.sql(
        f"SELECT SNOWFLAKE.CORTEX.SEARCH_PREVIEW("
        f"'{DATABASE}.{SCHEMA}.{SEARCH_SERVICE}', $${json.dumps(payload)}$$)"
    ).collect()
    if not rows:
        return []
    return json.loads(rows[0][0]).get("results", [])


def _is_analytical(query: str) -> bool:
    ql = query.lower()
    return any(kw in ql for kw in ANALYTICAL_KWS)


def _generate_and_run_sql(query: str, model: str) -> str:
    """Ask the LLM to write SQL, execute it, return a formatted result block."""
    prompt = (
        "You are a Snowflake SQL expert. Write a single valid SELECT statement to answer the question.\n\n"
        f"{TABLE_SCHEMA}\n"
        f"Question: {query}\n\n"
        "Output ONLY the raw SQL — no markdown fences, no explanation.\n"
        "Rules:\n"
        "- Use only AMS_POC.NETRADYNE.NETRADYNE_TELEMATICS\n"
        "- For counts: SELECT COUNT(*) AS count FROM ...\n"
        "- For distinct lists: SELECT DISTINCT <col> FROM ... ORDER BY 1\n"
        "- Add LIMIT 200 unless aggregating\n"
        "- If the question cannot be answered with this table, output: SKIP\n"
    )
    try:
        sql = _ai_complete(model, [{"role": "user", "content": prompt}]).strip().rstrip(";")
    except Exception:
        return ""

    if not sql or sql.upper() == "SKIP" or not sql.upper().lstrip().startswith("SELECT"):
        return ""
    if ";" in sql:                          # reject multi-statement
        return ""

    try:
        session  = get_session()
        rows     = session.sql(sql).collect()
        if not rows:
            return f"[SQL] Query returned 0 rows.\nQuery: {sql}"
        cols  = rows[0].__fields__
        lines = [" | ".join(str(r[c]) for c in cols) for r in rows[:200]]
        header = " | ".join(cols)
        return (
            f"[SQL RESULT — exact data from NETRADYNE_TELEMATICS]\n"
            f"Query: {sql}\n\n"
            f"{header}\n{'-' * max(len(header), 10)}\n"
            + "\n".join(lines)
        )
    except Exception as exc:
        return f"[SQL query failed: {exc}]"


def _extract_pdf_filename(text: str) -> str | None:
    match = re.search(r'\b[\w][\w\-\.]*\.pdf\b', text, re.IGNORECASE)
    return match.group(0) if match else None


def reformulate_query(query: str, history: list[dict], model: str) -> str:
    if len(history) < 2:
        return query
    messages = [{"role": "system", "content": (
        "You are a query reformulation assistant. "
        "Rewrite the follow-up as a complete, self-contained question. "
        "Output ONLY the rewritten question."
    )}]
    for msg in history[-4:]:
        messages.append({"role": msg["role"], "content": msg["content"]})
    messages.append({"role": "user", "content": f"Follow-up: {query}"})
    try:
        return _ai_complete(model, messages).strip() or query
    except Exception:
        return query


def retrieve_chunks(query: str, reformulated_query: str, limit: int, file_name: str | None = None) -> list[dict]:
    seen:    set[str]   = set()
    results: list[dict] = []
    filter_eq = {"FILE_NAME": file_name} if file_name else None

    for q in dict.fromkeys([reformulated_query, query]):
        for chunk in _search_cortex(q, SEARCH_COLUMNS, limit, filter_eq) or []:
            key = chunk.get("CHUNK_ID") or chunk.get("CHUNK_TEXT", "")[:80]
            if key not in seen:
                seen.add(key)
                results.append(chunk)

    if file_name and not results:
        for q in dict.fromkeys([reformulated_query, query]):
            for chunk in _search_cortex(q, SEARCH_COLUMNS, limit, None) or []:
                key = chunk.get("CHUNK_ID") or chunk.get("CHUNK_TEXT", "")[:80]
                if key not in seen:
                    seen.add(key)
                    results.append(chunk)
    return results


def build_context_block(results: list[dict]) -> str:
    ordered = sorted(results, key=lambda r: (r.get("FILE_NAME", ""), r.get("PAGE_NUMBER") or 0))
    blocks: list[str] = []
    total = 0
    for i, r in enumerate(ordered, 1):
        source = f"{r.get('FILE_NAME', 'Unknown')} — p.{r.get('PAGE_NUMBER', '?')}"
        text   = (r.get("CHUNK_TEXT") or "").strip()
        block  = f"[{i}] {source}\n{text}"
        if total + len(block) > CONTEXT_CHAR_LIMIT:
            remaining = CONTEXT_CHAR_LIMIT - total
            if remaining > 300:
                blocks.append(block[:remaining] + " … [truncated]")
            break
        blocks.append(block)
        total += len(block) + 8
    return "\n\n---\n\n".join(blocks)


def generate_answer(query: str, context: str, model: str, history: list[dict],
                    sql_result: str = "") -> str:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for msg in history[-6:]:
        messages.append({"role": msg["role"], "content": msg["content"]})
    body = ""
    if sql_result:
        body += f"SQL RESULTS:\n---\n{sql_result}\n---\n\n"
    body += f"DOCUMENT EXCERPTS:\n---\n{context}\n---\n\nQUESTION: {query}"
    messages.append({"role": "user", "content": body})
    return _ai_complete(model, messages)


def _render_user_bubble(text: str) -> None:
    safe = _html.escape(text)
    st.markdown(f'<div class="msg-user"><span>{safe}</span></div>', unsafe_allow_html=True)

def _render_assistant_label() -> None:
    st.markdown('<span class="msg-label">Assistant</span>', unsafe_allow_html=True)

def _render_separator() -> None:
    st.markdown('<hr class="msg-sep">', unsafe_allow_html=True)

_CATEGORY_BADGE: dict[str, str] = {
    "safety_alert": "🔴", "driver_score": "📊", "policy_document": "📋",
    "event_log": "📝", "technical_spec": "⚙️", "coaching_feedback": "💬", "general": "📄",
}

def _render_sources(srcs: list[dict]) -> None:
    with st.expander(f"📎 {len(srcs)} source{'s' if len(srcs) != 1 else ''}"):
        for s in srcs:
            cat   = (s.get("CHUNK_CATEGORY") or "").strip()
            icon  = _CATEGORY_BADGE.get(cat, "📄")
            label = f"{icon} `{cat}`" if cat else ""
            st.markdown(f"**{s.get('FILE_NAME', 'Unknown')}**" + (f"  {label}" if label else ""))
            st.divider()


# ---------------------------------------------------------------------------
# Page config
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Commercial Off-the-Shelf (COTS) Q&A",
    page_icon="📄",
    layout="wide",
)

AVAILABLE_MODELS = get_available_models()

# ---------------------------------------------------------------------------
# CSS — targets anchor elements directly, not stVerticalBlock nesting
# ---------------------------------------------------------------------------
st.markdown("""
<style>
/* ── Color tokens ── */
:root {
    --accent    : #cf6627;
    --border    : #e5e5e5;
    --text-main : #1a1a1a;
    --text-muted: #6b7280;
    --user-bg   : #f2ede6;
    --user-bdr  : #e4ddd4;
    --page-bg   : #f0efed;
}

/* ── Chrome ── */
#MainMenu, footer                { visibility: hidden; }
[data-testid="stSidebar"]        { display: none !important; }
[data-testid="collapsedControl"] { display: none !important; }

/* ── Chat messages ── */
.msg-user { display: flex; justify-content: flex-end; margin: 0.6rem 0 1rem 3.5rem; }
.msg-user span {
    background: var(--user-bg); border: 1px solid var(--user-bdr);
    border-radius: 1.2rem 1.2rem 0.25rem 1.2rem;
    padding: 0.62rem 1.05rem;
    font-size: clamp(0.82rem, 1.4vw, 0.93rem);
    color: var(--text-main);
    max-width: 75%; white-space: pre-wrap; word-break: break-word; line-height: 1.55;
}
.msg-label {
    font-size: 0.67rem; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.09em; color: var(--accent); margin-bottom: 0.25rem; display: block;
}
.msg-sep { border: none; border-top: 1px solid #eee; margin: 0.65rem 0; }

/* ── Wide content in chat (tables, code) ── */
[data-testid="stMarkdownContainer"] pre,
[data-testid="stMarkdownContainer"] table { max-width: none; }

/* ── Dropdowns above all panels ── */
[data-baseweb="popover"], [data-baseweb="menu"] { z-index: 9999 !important; }

/* ── Form chrome ── */
[data-testid="stForm"] {
    border: none !important; background: transparent !important;
    padding: 0 !important; margin: 0 !important;
}

/* ── Input card ── */
[data-testid="stVerticalBlock"]:has(#_input-card) {
    background:    #ffffff                     !important;
    border-radius: 18px                        !important;
    border:        1px solid #e0e0e0           !important;
    padding:       0.55rem 1.3rem 0.45rem      !important;
    box-shadow:    0 2px 14px rgba(0,0,0,0.06) !important;
    display:       flex                        !important;
    flex-direction: column                     !important;
    gap:           0.3rem                      !important;
}

/* Text input inside card */
[data-testid="stVerticalBlock"]:has(#_input-card) [data-testid="stTextInput"] > div > div {
    border: none !important; box-shadow: none !important; background: transparent !important;
}
[data-testid="stVerticalBlock"]:has(#_input-card) [data-testid="stTextInput"] > div > div > input {
    border: none !important; box-shadow: none !important; background: transparent !important;
    padding: 0.2rem 0 !important; font-size: 0.95rem !important;
    color: var(--text-main) !important; height: 2rem !important;
}
[data-testid="stVerticalBlock"]:has(#_input-card) [data-testid="stTextInput"] > div > div > input:focus {
    border: none !important; box-shadow: none !important; outline: none !important;
}
[data-testid="stVerticalBlock"]:has(#_input-card) [data-testid="stTextInput"] > div {
    border: none !important;
}

/* Submit button — invisible but in DOM so Enter key works */
[data-testid="stVerticalBlock"]:has(#_input-card) .stFormSubmitButton {
    position: absolute !important; opacity: 0 !important;
    pointer-events: none !important; width: 1px !important; height: 1px !important;
    overflow: hidden !important; clip: rect(0,0,0,0) !important;
    margin: 0 !important; padding: 0 !important;
}

/* Model selector */
[data-testid="stVerticalBlock"]:has(#_input-card) .stSelectbox {
    margin: 0 !important; padding: 0 !important;
    display: flex !important; justify-content: flex-end !important;
    align-items: center !important; position: relative !important; z-index: 400 !important;
}
[data-testid="stVerticalBlock"]:has(#_input-card) .stSelectbox label { display: none !important; }
[data-testid="stVerticalBlock"]:has(#_input-card) .stSelectbox > div {
    width: auto !important; min-width: 12rem !important;
}
[data-testid="stVerticalBlock"]:has(#_input-card) [data-baseweb="select"] > div:first-child {
    border: 1px solid #d4d4d4 !important; background: #f9f9f9 !important;
    border-radius: 8px !important; font-size: 0.82rem !important;
    color: var(--text-muted) !important; min-height: 1.9rem !important; height: 1.9rem !important;
    padding: 0 0.6rem !important; cursor: pointer !important;
    display: flex !important; align-items: center !important; min-width: 11rem !important;
}
[data-testid="stVerticalBlock"]:has(#_input-card) [data-baseweb="select"] > div:first-child:hover {
    border-color: var(--accent) !important; background: #fff !important;
    color: var(--text-main) !important;
}
</style>
""", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# JavaScript-driven layout
# ---------------------------------------------------------------------------
st.markdown("""
<script>
(function applyLayout() {
    /* ── Constants ─────────────────────────────────────────────────────── */
    var TOOLBAR_H = 56;   /* Snowflake / Streamlit top bar (px) */
    var MAX_W     = 900;  /* Max content column width (px)       */
    var PAGE_BG   = '#f0efed';
    var BORDER    = '#e5e5e5';
    var WHITE     = '#ffffff';

    /* ── Chat scroll state (survives re-renders) ────────────────────────── */
    var _chatEl         = null;
    var _chatScrollH    = 0;
    var _userScrolledUp = false;

    /* ── Responsive metrics ─────────────────────────────────────────────── */
    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    function measure() {
        var vh = window.innerHeight;
        var vw = window.innerWidth;
        /* Panel 1 height: 7% of vh, clamped 52–70 px */
        var hH = clamp(Math.round(vh * 0.075), 52, 70);
        /* Panel 3 height: 14.5% of vh, clamped 128–160 px */
        var iH = clamp(Math.round(vh * 0.145), 128, 160);
        /* Horizontal margin centres content at MAX_W on wide screens */
        var mg = Math.max(0, Math.floor((vw - MAX_W) / 2));
        return {
            vh: vh, vw: vw, mg: mg,
            hH: hH, iH: iH,
            chatTop : TOOLBAR_H + hH,
            chatH   : Math.max(80, vh - TOOLBAR_H - hH - iH)
        };
    }

    /* ── DOM helper ─────────────────────────────────────────────────────── */
    function findPanel(id) {
        var a = document.getElementById(id);
        return a ? a.closest('[data-testid="stVerticalBlock"]') : null;
    }

    /* ── Panel 1 — Header (fixed, no scroll) ────────────────────────────── */
    function styleHeader(el, m) {
        if (!el) return;
        el.style.position     = 'fixed';
        el.style.top          = TOOLBAR_H + 'px';
        el.style.zIndex = '300';    
        el.style.left         = '0';
        el.style.right        = '0';
        el.style.height       = m.hH + 'px';
        el.style.overflow     = 'hidden';
        el.style.zIndex       = '300';
        el.style.padding      = '0 ' + (m.mg + 24) + 'px';
        el.style.background   = WHITE;
        el.style.borderBottom = '1px solid ' + BORDER;
        el.style.display      = 'flex';
        el.style.alignItems   = 'center';
        el.style.boxSizing    = 'border-box';
    }

    /* ── Panel 2 — Chat (fixed, vertical + horizontal scroll) ───────────── */
    function styleChat(el, m) {
        if (!el) return;
        el.style.position           = 'fixed';
        el.style.top                = m.chatTop + 'px';
        el.style.bottom             = m.iH + 'px';
        el.style.height             = '';
        el.style.left               = m.mg + 'px';
        el.style.right              = m.mg + 'px';
        el.style.width              = 'auto';
        el.style.overflowY          = 'auto';
        el.style.overflowX          = 'auto';
        el.style.overscrollBehavior = 'contain';
        el.style.zIndex             = '100';
        el.style.padding            = '1.5rem 2.5rem';
        el.style.background         = PAGE_BG;
        el.style.boxSizing          = 'border-box';
        el.style.touchAction        = 'pan-y pan-x';
        el.style.pointerEvents      = 'all';
        el.style.webkitOverflowScrolling = 'touch';  /* iOS momentum scroll */

        /* Force all CHILDREN to not clip or block scroll bubbling */
        el.querySelectorAll('[data-testid="stVerticalBlock"]').forEach(function(child) {
            child.style.overflow   = 'visible';
            child.style.height     = 'auto';
            child.style.minHeight  = '0';
            child.style.maxHeight  = 'none';
            child.style.position   = 'relative';
        });

        /* Scroll tracking */
        if (_chatEl !== el) {
            _chatEl = el; _chatScrollH = 0; _userScrolledUp = false;
            el.addEventListener('scroll', function () {
                _userScrolledUp = (el.scrollTop + el.clientHeight < el.scrollHeight - 40);
            }, { passive: true });
        }
        var sh = el.scrollHeight;
        if (sh > _chatScrollH) {
            _chatScrollH = sh;
            if (!_userScrolledUp) el.scrollTop = sh;
        }
    }

    /* ── Panel 3 — Input (fixed, no scroll) ────────────────────────────── */
    function styleInput(el, m) {
        if (!el) return;        el.style.position   = 'fixed';
        el.style.bottom     = '0';
        el.style.left       = m.mg + 'px';
        el.style.right      = m.mg + 'px';
        el.style.width      = 'auto';
        el.style.height     = m.iH + 'px';
        el.style.overflow   = 'visible';   /* allows dropdown to float above */
        el.style.zIndex     = '300';
        el.style.padding    = '0.75rem 1.25rem 0.5rem';
        el.style.background = PAGE_BG;
        el.style.borderTop  = '1px solid ' + BORDER;
        el.style.boxSizing  = 'border-box';
    }

    /* ── Full layout pass ───────────────────────────────────────────────── */
    function run() {
        var m = measure();
        styleHeader(findPanel('_panel-h'), m);
        styleChat(findPanel('_panel-c'), m);
        styleInput(findPanel('_panel-i'), m);

        /* Send button */
        document.querySelectorAll('[data-testid="stButton"] button').forEach(function(btn) {
            if (btn.textContent.trim().startsWith('Send')) {
                btn.style.cssText = 'background:#cf6627;color:#fff;border:none;border-radius:8px;height:2.2rem;width:100%;font-size:1.05rem;padding:0;cursor:pointer;transition:background 0.18s;';
            }
        });

        /* Input card chrome */
        var card = document.getElementById('_input-card');
        if (card) {
            var cw = card.closest('[data-testid="stVerticalBlock"]');
            if (cw) cw.style.cssText = 'background:#fff;border-radius:18px;border:1px solid #e0e0e0;padding:0.45rem 1.1rem 0.4rem;box-shadow:0 2px 14px rgba(0,0,0,0.06);box-sizing:border-box;';
        }

        /* Text input field + Enter-key submit */
        document.querySelectorAll('[data-testid="stTextInput"] input').forEach(function(inp) {
            inp.style.cssText = 'border:none!important;box-shadow:none!important;background:transparent!important;font-size:0.95rem;';
            if (!inp._enterBound) {
                inp._enterBound = true;
                inp.addEventListener('keydown', function(e) {
                    if (e.key === 'Enter' && !e.shiftKey) {
                        var btn = Array.from(document.querySelectorAll('[data-testid="stButton"] button'))
                                      .find(function(b) { return b.textContent.trim().startsWith('Send'); });
                        if (btn) { e.preventDefault(); btn.click(); }
                    }
                });
            }
        });
        document.querySelectorAll('[data-testid="stTextInput"] > div, [data-testid="stTextInput"] > div > div').forEach(function(d) {
            d.style.cssText = 'border:none!important;box-shadow:none!important;background:transparent!important;';
        });

        /* Model selectbox */
        document.querySelectorAll('[data-testid="stSelectbox"]').forEach(function(sel) {
            sel.style.cssText = 'margin:0;padding:0;';
            var inner = sel.querySelector('[data-baseweb="select"] > div');
            if (inner) inner.style.cssText = 'border:1px solid #d4d4d4;background:#f9f9f9;border-radius:8px;font-size:0.82rem;min-height:2rem;height:2rem;padding:0 0.6rem;cursor:pointer;';
        });
    }

    /* ── Boot + reactive updates ────────────────────────────────────────── */
    run();
    [300, 800, 1500].forEach(function(t) { setTimeout(run, t); });

    window.addEventListener('resize', function() { run(); });

    var _debounce =  setTimeout(run, 20);  /* was 60 */
    new MutationObserver(function() {
        clearTimeout(_debounce);
        _debounce = setTimeout(run, 60);
    }).observe(document.body, { childList: true, subtree: true });
})();
</script>
""", unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
num_results       = 12
show_sources      = True
show_reformulated = False

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
if "messages" not in st.session_state:
    st.session_state.messages = []
if "sources" not in st.session_state:
    st.session_state.sources = {}

def _on_send():
    """Callback fires before re-render: capture query, then clear the text input."""
    st.session_state["pending_query"] = st.session_state.get("user_text_input", "").strip()
    st.session_state["user_text_input"] = ""

def _on_clear():
    """Callback fires before re-render: reset conversation and model selection."""
    st.session_state.messages = []
    st.session_state.sources  = {}
    st.session_state.selected_model = AVAILABLE_MODELS[0]
    st.session_state.pop("pending_query", None)

if "selected_model" not in st.session_state or st.session_state.selected_model not in AVAILABLE_MODELS:
    st.session_state.selected_model = AVAILABLE_MODELS[0]

# ---------------------------------------------------------------------------
# Panel containers
# ---------------------------------------------------------------------------
heading_area = st.container()
chat_area    = st.container()
input_area   = st.container()

# ---------------------------------------------------------------------------
# Panel 3 — fill first so widget values are captured before chat renders
# ---------------------------------------------------------------------------
with input_area:
    st.markdown('<span id="_panel-i" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

    _, c_card, c_trash = st.columns([0.3, 10.0, 1.7])

    with c_card:
        st.markdown('<span id="_input-card" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

        # Flat 3-column row — no form, so no column-nesting constraint.
        # key= bindings handle persistence; text is cleared via session_state after submit.
        c_model, c_text, c_send = st.columns([2.5, 8.0, 1.5])
        with c_model:
            selected_model = st.selectbox(
                "model",
                AVAILABLE_MODELS,
                key="selected_model",
                help="Model for reformulation and answer generation.",
                label_visibility="collapsed",
            )
        with c_text:
            user_text = st.text_input(
                "question",
                key="user_text_input",
                placeholder="How can I help you today?",
                label_visibility="collapsed",
            )
        with c_send:
            send_clicked = st.button("Send ➤", on_click=_on_send, use_container_width=True)

    with c_trash:       
        st.write("")  # spacer
        clear_clicked = st.button("Clear 🗑", on_click=_on_clear, help="Clear conversation", use_container_width=True)

# pending_query is set by _on_send callback before this script run renders widgets
user_query = st.session_state.pop("pending_query", "") if send_clicked else ""
submitted  = bool(user_query)

# ---------------------------------------------------------------------------
# Panel 1 — Heading
# ---------------------------------------------------------------------------
with heading_area:
    st.markdown(
        '<span id="_panel-h" style="display:none;line-height:0"></span>'
        '<div style="display:flex;align-items:center;gap:0.55rem;height:100%">'
        '<span style="font-size:clamp(1.2rem,3vw,1.6rem);line-height:1">📄</span>'
        '<span style="font-size:clamp(1.05rem,2.5vw,1.45rem);font-weight:700;'
        'color:#1a1a1a;letter-spacing:-0.02em;white-space:nowrap;overflow:hidden;'
        'text-overflow:ellipsis">'
        'Commercial Off-the-Shelf (COTS) Q&amp;A'
        '</span></div>',
        unsafe_allow_html=True,
    )

# ---------------------------------------------------------------------------
# Panel 2 — Chat
# ---------------------------------------------------------------------------
with chat_area:
    st.markdown('<span id="_panel-c" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

    if not st.session_state.messages and not submitted:
        st.markdown(
            '<div style="display:flex;flex-direction:column;align-items:center;'
            'justify-content:center;height:100%;min-height:300px;text-align:center;">'
            '<div style="font-size:2.6rem;margin-bottom:1.1rem;line-height:1">📄</div>'
            '<div style="font-size:1.45rem;font-weight:700;color:#1a1a1a;'
            'letter-spacing:-0.02em;margin-bottom:0.55rem">What can I help you find?</div>'
            '<div style="font-size:0.92rem;color:#6b7280;line-height:1.65;max-width:420px">'
            'Ask any question about your COTS documents — I will search, '
            'summarise, and cite the most relevant content.</div></div>',
            unsafe_allow_html=True
        )

    for idx, msg in enumerate(st.session_state.messages):
        if msg["role"] == "user":
            _render_user_bubble(msg["content"])
        else:
            _render_assistant_label()
            st.markdown(msg["content"])
            if show_reformulated and msg.get("reformulated"):
                st.caption(f"Searched as: *{msg['reformulated']}*")
            if show_sources:
                srcs = st.session_state.sources.get(idx, [])
                if srcs:
                    _render_sources(srcs)
        _render_separator()

    if submitted:
        prior_history = list(st.session_state.messages)
        _t0 = time.time()

        _render_user_bubble(user_query)
        _render_separator()
        _render_assistant_label()

        with st.spinner("Reformulating query…"):
            reformulated = reformulate_query(user_query, prior_history, selected_model)

        detected_file = _extract_pdf_filename(user_query) or _extract_pdf_filename(reformulated)

        if show_reformulated and reformulated != user_query:
            st.caption(f"Searched as: *{reformulated}*")
        if show_reformulated and detected_file:
            st.caption(f"File filter: `{detected_file}`")

        sql_result = ""
        if _is_analytical(user_query):
            with st.spinner("Running data query…"):
                sql_result = _generate_and_run_sql(user_query, selected_model)

        try:
            with st.spinner("Searching documents…"):
                results = retrieve_chunks(user_query, reformulated, num_results, file_name=detected_file)
        except Exception as e:
            err = str(e)
            if "390404" in err or "does not exist" in err.lower():
                st.error(
                    "**Cortex Search Service not found.**\n\n"
                    f"The service `{DATABASE}.{SCHEMA}.{SEARCH_SERVICE}` has not been created yet. "
                    "Please run the following SQL in Snowsight, then refresh:\n\n"
                    "```sql\n"
                    f"CREATE OR REPLACE CORTEX SEARCH SERVICE {DATABASE}.{SCHEMA}.{SEARCH_SERVICE}\n"
                    "    ON CHUNK_TEXT\n"
                    "    ATTRIBUTES FILE_NAME, FILE_URL, PAGE_NUMBER, CHUNK_ID\n"
                    "    WAREHOUSE = COMPUTE_WH\n"
                    "    TARGET_LAG = '1 hour'\n"
                    "AS (\n"
                    f"    SELECT CHUNK_ID, CHUNK_TEXT, FILE_NAME, FILE_URL, PAGE_NUMBER\n"
                    f"    FROM {DATABASE}.{SCHEMA}.DOCUMENT_CHUNKS\n"
                    "    WHERE CHUNK_TEXT IS NOT NULL AND LENGTH(TRIM(CHUNK_TEXT)) > 10\n"
                    ");\n```"
                )
            else:
                st.error(f"Search failed: {err}")
            audit.log_query(get_session(), user_query=user_query, model=selected_model,
                response_time_ms=int((time.time() - _t0) * 1000), is_error=True, error_message=err)
            st.stop()

        context_block = ""
        if not results:
            answer = "I could not find any relevant information in the available documents to answer your question."
            st.markdown(answer)
        else:
            context_block = build_context_block(results)
            try:
                with st.spinner("Generating answer…"):
                    answer = generate_answer(query=user_query, context=context_block,
                                             model=selected_model, history=prior_history,
                                             sql_result=sql_result)
            except Exception as _gen_err:
                st.error(f"Answer generation failed with model `{selected_model}`: {_gen_err}")
                audit.log_query(get_session(), user_query=user_query, model=selected_model,
                    response_time_ms=int((time.time() - _t0) * 1000), is_error=True,
                    error_message=str(_gen_err))
                st.stop()
            st.markdown(answer)
            if show_sources:
                _render_sources(results)

        audit.log_query(get_session(), user_query=user_query, reformulated_query=reformulated,
            model=selected_model, chunks_retrieved=len(results), context_chars=len(context_block),
            response_time_ms=int((time.time() - _t0) * 1000), answer_length=len(answer))

        user_idx      = len(st.session_state.messages)
        assistant_idx = user_idx + 1
        st.session_state.messages.append({"role": "user", "content": user_query})
        st.session_state.messages.append({"role": "assistant", "content": answer, "reformulated": reformulated})
        st.session_state.sources[assistant_idx] = results if results else []
