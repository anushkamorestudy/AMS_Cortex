"""
CRS Cortex Analyst — Driver Risk Intelligence
Natural language questions translated to SQL via the Snowflake Cortex Analyst API.
"""

import json
import html as _html
import _snowflake
import streamlit as st
import pandas as pd
from snowflake.snowpark.context import get_active_session

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DATABASE       = "AMS_GOLD"
SCHEMA         = "GOLD"
SEMANTIC_VIEW  = "CRS_CORTEX_ANALYST_SEMANTIC_VIEW"
SEMANTIC_MODEL = f"@{DATABASE}.{SCHEMA}.{SEMANTIC_VIEW}/CRS_CORTEX_ANALYST_SEMANTIC_VIEW.yml"

SUGGESTED_QUESTIONS = [
    "What is the average composite risk score by branch?",
    "Which drivers are in the RED risk tier?",
    "How many incidents occurred by month?",
    "Show me the distribution of drivers across risk tiers",
]

# ---------------------------------------------------------------------------
# Snowflake helpers
# ---------------------------------------------------------------------------
@st.cache_resource
def get_session():
    return get_active_session()


def send_analyst_message(messages: list) -> dict:
    """POST to the Cortex Analyst REST endpoint and return the parsed response."""
    request_body = {
        "messages": messages,
        "semantic_model_file": SEMANTIC_MODEL,
    }
    resp = _snowflake.send_snow_api_request(
        "POST",
        "/api/v2/cortex/analyst/message",
        {},
        {},
        request_body,
        {},
        30_000,
    )
    if resp["status"] < 400:
        return json.loads(resp["content"])
    raise Exception(
        f"Cortex Analyst API error (HTTP {resp['status']}): {resp.get('content', '')}"
    )


def run_sql(sql: str) -> pd.DataFrame:
    return get_session().sql(sql).to_pandas()


def parse_analyst_response(response: dict) -> tuple[str, str | None]:
    """Extract (narrative_text, sql_statement | None) from an analyst response."""
    content   = response.get("message", {}).get("content", [])
    text_parts: list[str] = []
    sql_statement: str | None = None
    for item in content:
        if item.get("type") == "text":
            text_parts.append(item.get("text", "").strip())
        elif item.get("type") == "sql":
            sql_statement = item.get("statement", "").strip()
    return "\n\n".join(filter(None, text_parts)), sql_statement


def build_api_messages(turns: list) -> list:
    """Convert session_state turns into the message array the API expects."""
    api_msgs = []
    for turn in turns:
        if turn["role"] == "user":
            api_msgs.append({
                "role": "user",
                "content": [{"type": "text", "text": turn["text"]}],
            })
        else:
            content = []
            if turn.get("text"):
                content.append({"type": "text", "text": turn["text"]})
            if turn.get("sql"):
                content.append({"type": "sql", "statement": turn["sql"]})
            if content:
                api_msgs.append({"role": "analyst", "content": content})
    return api_msgs


# ---------------------------------------------------------------------------
# Page config
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="CRS Driver Risk Intelligence",
    page_icon="🚛",
    layout="wide",
)

# ---------------------------------------------------------------------------
# CSS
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

/* ── User bubble ── */
.msg-user { display: flex; justify-content: flex-end; margin: 0.6rem 0 1rem 3.5rem; }
.msg-user span {
    background: var(--user-bg); border: 1px solid var(--user-bdr);
    border-radius: 1.2rem 1.2rem 0.25rem 1.2rem;
    padding: 0.62rem 1.05rem;
    font-size: clamp(0.82rem, 1.4vw, 0.93rem);
    color: var(--text-main);
    max-width: 78%; white-space: pre-wrap; word-break: break-word; line-height: 1.55;
}

/* ── Analyst label ── */
.msg-label {
    font-size: 0.67rem; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.09em; color: var(--accent); margin-bottom: 0.25rem; display: block;
}

/* ── Separator ── */
.msg-sep { border: none; border-top: 1px solid #eee; margin: 0.65rem 0; }

/* ── Suggestion chip ── */
.chip-row { display: flex; flex-wrap: wrap; gap: 0.45rem; justify-content: center; margin: 1rem 0; }

/* ── Tier badges ── */
.badge-red    { background:#fdecea; color:#c0392b; border:1px solid #f5c2c0; border-radius:4px; padding:1px 6px; font-size:0.78rem; font-weight:700; }
.badge-yellow { background:#fef9e7; color:#b7770d; border:1px solid #f5e4a3; border-radius:4px; padding:1px 6px; font-size:0.78rem; font-weight:700; }
.badge-green  { background:#eafaf1; color:#1a7f40; border:1px solid #a9dfbf; border-radius:4px; padding:1px 6px; font-size:0.78rem; font-weight:700; }

/* ── Form chrome ── */
[data-testid="stForm"] { border: none !important; background: transparent !important; padding: 0 !important; margin: 0 !important; }
[data-baseweb="popover"], [data-baseweb="menu"] { z-index: 9999 !important; }
</style>
""", unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# JavaScript layout engine
# ---------------------------------------------------------------------------
st.markdown("""
<script>
(function layout() {
    var TOOLBAR_H = 56;
    var MAX_W     = 960;
    var BORDER    = '#e5e5e5';
    var PAGE_BG   = '#f0efed';

    var _chatEl = null, _chatScrollH = 0, _scrolledUp = false;

    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    function measure() {
        var vh = window.innerHeight, vw = window.innerWidth;
        var hH = clamp(Math.round(vh * 0.075), 52, 70);
        var iH = clamp(Math.round(vh * 0.115), 110, 140);
        var mg = Math.max(0, Math.floor((vw - MAX_W) / 2));
        return { vh:vh, vw:vw, mg:mg, hH:hH, iH:iH,
                 chatTop: TOOLBAR_H + hH,
                 chatH: Math.max(80, vh - TOOLBAR_H - hH - iH) };
    }

    function panel(id) {
        var a = document.getElementById(id);
        return a ? a.closest('[data-testid="stVerticalBlock"]') : null;
    }

    function styleHeader(el, m) {
        if (!el) return;
        Object.assign(el.style, {
            position:'fixed', top:TOOLBAR_H+'px', left:'0', right:'0',
            height:m.hH+'px', overflow:'hidden', zIndex:'300',
            padding:'0 '+(m.mg+24)+'px', background:'#ffffff',
            borderBottom:'1px solid '+BORDER, display:'flex',
            alignItems:'center', boxSizing:'border-box'
        });
    }

    function styleChat(el, m) {
        if (!el) return;
        Object.assign(el.style, {
            position:'fixed', top:m.chatTop+'px', bottom:m.iH+'px',
            left:m.mg+'px', right:m.mg+'px', width:'auto',
            overflowY:'auto', overflowX:'auto', overscrollBehavior:'contain',
            zIndex:'100', padding:'1.5rem 2.5rem', background:PAGE_BG,
            boxSizing:'border-box', webkitOverflowScrolling:'touch'
        });
        el.querySelectorAll('[data-testid="stVerticalBlock"]').forEach(function(c) {
            c.style.overflow = 'visible'; c.style.height = 'auto';
            c.style.minHeight = '0'; c.style.maxHeight = 'none';
        });
        if (_chatEl !== el) {
            _chatEl = el; _chatScrollH = 0; _scrolledUp = false;
            el.addEventListener('scroll', function() {
                _scrolledUp = (el.scrollTop + el.clientHeight < el.scrollHeight - 40);
            }, { passive: true });
        }
        var sh = el.scrollHeight;
        if (sh > _chatScrollH) { _chatScrollH = sh; if (!_scrolledUp) el.scrollTop = sh; }
    }

    function styleInput(el, m) {
        if (!el) return;
        Object.assign(el.style, {
            position:'fixed', bottom:'0', left:m.mg+'px', right:m.mg+'px',
            width:'auto', height:m.iH+'px', overflow:'visible',
            zIndex:'300', padding:'0.65rem 1.5rem 0.5rem',
            background:PAGE_BG, borderTop:'1px solid '+BORDER, boxSizing:'border-box'
        });
    }

    function run() {
        var m = measure();
        styleHeader(panel('_panel-h'), m);
        styleChat  (panel('_panel-c'), m);
        styleInput (panel('_panel-i'), m);

        /* Send button */
        document.querySelectorAll('[data-testid="stButton"] button').forEach(function(b) {
            if (b.textContent.trim().startsWith('Send'))
                b.style.cssText = 'background:#cf6627;color:#fff;border:none;border-radius:8px;height:2.2rem;width:100%;font-size:1.05rem;cursor:pointer;';
        });

        /* Enter-key submit */
        document.querySelectorAll('[data-testid="stTextInput"] input').forEach(function(inp) {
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
            inp.style.cssText = 'border:none!important;box-shadow:none!important;background:transparent!important;font-size:0.95rem;';
        });
    }

    run();
    [300, 800, 1500].forEach(function(t) { setTimeout(run, t); });
    window.addEventListener('resize', run);
    var _d = setTimeout(run, 20);
    new MutationObserver(function() { clearTimeout(_d); _d = setTimeout(run, 60); })
        .observe(document.body, { childList: true, subtree: true });
})();
</script>
""", unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
if "turns" not in st.session_state:
    st.session_state.turns = []   # list[dict] — role, text, sql, df

# ---------------------------------------------------------------------------
# Panel containers (declare in DOM order)
# ---------------------------------------------------------------------------
header_area = st.container()
chat_area   = st.container()
input_area  = st.container()

# ---------------------------------------------------------------------------
# Panel 3 — Input (fill first for widget key capture)
# ---------------------------------------------------------------------------
with input_area:
    st.markdown('<span id="_panel-i" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

    def _on_send():
        st.session_state["_pending"] = st.session_state.get("_q_input", "").strip()
        st.session_state["_q_input"] = ""

    _, c_inp, _ = st.columns([0.5, 11, 0.5])
    with c_inp:
        c_text, c_send, c_clear = st.columns([8.5, 1.5, 1.3])
        with c_text:
            st.text_input(
                "question",
                key="_q_input",
                placeholder="Ask about driver risk, scores, incidents, claims…",
                label_visibility="collapsed",
            )
        with c_send:
            send_clicked = st.button("Send ➤", on_click=_on_send, use_container_width=True)
        with c_clear:
            clear_clicked = st.button("Clear 🗑", use_container_width=True)

if clear_clicked:
    st.session_state.turns = []
    st.session_state.pop("_pending", None)
    st.experimental_rerun()

# Resolve question: from chip click or send button
chip_q   = st.session_state.pop("_chip_q", None)
pending  = st.session_state.pop("_pending", None) if send_clicked else None
question = chip_q or pending or ""

# ---------------------------------------------------------------------------
# Panel 1 — Header
# ---------------------------------------------------------------------------
with header_area:
    st.markdown(
        '<span id="_panel-h" style="display:none;line-height:0"></span>'
        '<div style="display:flex;align-items:center;gap:0.6rem;height:100%">'
        '<span style="font-size:clamp(1.2rem,3vw,1.55rem)">🚛</span>'
        '<span style="font-size:clamp(1.0rem,2.4vw,1.4rem);font-weight:700;'
        'color:#1a1a1a;letter-spacing:-0.02em;white-space:nowrap;">'
        'CRS Driver Risk Intelligence'
        '</span>'
        '<span style="font-size:0.72rem;color:#6b7280;background:#fff;'
        'border:1px solid #e0e0e0;border-radius:0.45rem;padding:0.1rem 0.55rem;margin-left:0.3rem">'
        'Powered by Cortex Analyst'
        '</span>'
        '</div>',
        unsafe_allow_html=True,
    )

# ---------------------------------------------------------------------------
# Panel 2 — Chat
# ---------------------------------------------------------------------------
with chat_area:
    st.markdown('<span id="_panel-c" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

    if not st.session_state.turns and not question:
        # ── Welcome screen ───────────────────────────────────────────────
        st.markdown(
            '<div style="display:flex;flex-direction:column;align-items:center;'
            'justify-content:center;min-height:260px;text-align:center;padding:2rem 0">'
            '<div style="font-size:2.8rem;margin-bottom:0.8rem;line-height:1">🚛</div>'
            '<div style="font-size:1.38rem;font-weight:700;color:#1a1a1a;'
            'letter-spacing:-0.02em;margin-bottom:0.4rem">Ask about driver safety &amp; risk</div>'
            '<div style="font-size:0.91rem;color:#6b7280;line-height:1.65;max-width:460px;">'
            'Cortex Analyst reads the CRS semantic model and returns live SQL results '
            'straight from your Snowflake data warehouse.</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        # Suggestion chips
        st.markdown('<div style="text-align:center;font-size:0.8rem;color:#9ca3af;margin-bottom:0.4rem">Try asking…</div>', unsafe_allow_html=True)
        col_pairs = st.columns(2)
        for i, q in enumerate(SUGGESTED_QUESTIONS):
            if col_pairs[i % 2].button(q, key=f"_chip_{i}", use_container_width=True):
                st.session_state["_chip_q"] = q
                st.experimental_rerun()

    else:
        # ── Render conversation ──────────────────────────────────────────
        for turn in st.session_state.turns:
            if turn["role"] == "user":
                safe = _html.escape(turn["text"])
                st.markdown(f'<div class="msg-user"><span>{safe}</span></div>', unsafe_allow_html=True)

            else:
                st.markdown('<span class="msg-label">Analyst</span>', unsafe_allow_html=True)

                if turn.get("text"):
                    st.markdown(turn["text"])

                if turn.get("sql"):
                    with st.expander("📋 View generated SQL", expanded=False):
                        st.code(turn["sql"], language="sql")

                df: pd.DataFrame | None = turn.get("df")
                if df is not None:
                    if df.empty:
                        st.info("The query returned no rows.")
                    else:
                        st.dataframe(df, use_container_width=True)

                        # Auto-chart: one categorical + one or more numeric columns
                        num_cols = df.select_dtypes(include="number").columns.tolist()
                        cat_cols = df.select_dtypes(exclude="number").columns.tolist()
                        if num_cols and cat_cols and len(df) > 1:
                            try:
                                chart_df = df.set_index(cat_cols[0])[num_cols[:2]]
                                st.bar_chart(chart_df, use_container_width=True)
                            except Exception:
                                pass

                if turn.get("error"):
                    st.error(turn["error"])

            st.markdown('<hr class="msg-sep">', unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Process submitted question
# ---------------------------------------------------------------------------
if question:
    st.session_state.turns.append({"role": "user", "text": question})

    api_messages = build_api_messages(st.session_state.turns)

    with st.spinner("Consulting Cortex Analyst…"):
        try:
            response      = send_analyst_message(api_messages)
            text_response, sql_statement = parse_analyst_response(response)
        except Exception as exc:
            st.session_state.turns.append({
                "role"  : "analyst",
                "text"  : "",
                "sql"   : None,
                "df"    : None,
                "error" : f"Cortex Analyst error: {exc}",
            })
            st.experimental_rerun()

    df     = None
    error  = None
    if sql_statement:
        try:
            df = run_sql(sql_statement)
        except Exception as exc:
            error = f"SQL execution error: {exc}"

    st.session_state.turns.append({
        "role" : "analyst",
        "text" : text_response,
        "sql"  : sql_statement,
        "df"   : df,
        "error": error,
    })
    st.experimental_rerun()
