"""
CRS Cortex Agent — Unified Driver Risk Intelligence
Orchestrates Cortex Analyst (structured SQL) + Cortex Search (document RAG)
to answer any question about CRS driver data, policies, and telematics.
"""

import json
import html as _html
import _snowflake
import streamlit as st
import pandas as pd
from snowflake.snowpark.context import get_active_session

# ── Configuration ─────────────────────────────────────────────────────────────
DATABASE        = "AMS_POC"
ANALYST_SCHEMA  = "CRS_GOLD"
SEARCH_SCHEMA   = "NETRADYNE"

# Model used by the agent — must be supported in Snowflake Cortex Agents
AGENT_MODEL = "claude-3-5-sonnet"

# Cortex Analyst: semantic model stored in a named stage
SEMANTIC_MODEL_FILE = (
    f"@{DATABASE}.{ANALYST_SCHEMA}.CRS_CORTEX_ANALYST_SEMANTIC_VIEW"
    f"/CRS_CORTEX_ANALYST_SEMANTIC_VIEW.yml"
)

# Cortex Search: fully qualified service name
SEARCH_SERVICE_NAME = f"{DATABASE}.{SEARCH_SCHEMA}.DOCUMENT_SEARCH_SERVICE"

# Tool names referenced in the system prompt and used for routing logic
TOOL_ANALYST = "CRS_DRIVER_RISK_ANALYST"
TOOL_SEARCH  = "CRS_DOCUMENT_SEARCH"

SYSTEM_PROMPT = """You are the CRS AI Agent — a unified intelligence platform for Commercial Risk Solutions.

You have two specialist tools:

1. CRS_DRIVER_RISK_ANALYST — Queries the structured CRS data warehouse via natural language.
   Use this for: composite risk scores, branch performance, driver risk tiers (RED / YELLOW / GREEN),
   incident counts, claim distributions, telematics event aggregations, and any quantitative trend.

2. CRS_DOCUMENT_SEARCH — Searches policy documents, telematics manuals, and the COTS knowledge base.
   Use this for: driver scoring methodology, Netradyne device policies, compliance guidelines,
   safety alert thresholds, how-to questions, and any question that references a document or procedure.

Routing rules:
- Quantitative / trend question → prefer CRS_DRIVER_RISK_ANALYST
- Policy / methodology / documentation question → prefer CRS_DOCUMENT_SEARCH
- Broad questions spanning both data and documents → use both tools
- If uncertain which tool to use, try CRS_DRIVER_RISK_ANALYST first

Response rules:
- Answer only from tool results; do not hallucinate facts
- Be concise; use bullet points or tables where helpful
- At the end of every answer, cite which tool(s) provided the data
- If a tool returns no results, say so clearly and suggest a rephrasing
"""

SUGGESTED_QUESTIONS = [
    "What is the average composite risk score by branch?",
    "Which drivers are in the RED risk tier?",
    "How does the Netradyne driver scoring algorithm work?",
    "What telematics events trigger a safety alert?",
    "Show me the distribution of drivers across risk tiers",
    "What is the policy for handling speeding violations?",
    "How many incidents occurred per month?",
    "What are the green zone score thresholds for drivers?",
]


# ── Snowflake helpers ──────────────────────────────────────────────────────────
@st.cache_resource
def get_session():
    return get_active_session()


def _agent_tools() -> list:
    """Tool specs for the Cortex Agent API — resources are supplied separately at top level."""
    return [
        {
            "tool_spec": {
                "type": "cortex_analyst_text_to_sql",
                "name": TOOL_ANALYST,
            },
        },
        {
            "tool_spec": {
                "type": "cortex_search",
                "name": TOOL_SEARCH,
            },
        },
    ]


def _agent_tool_resources() -> dict:
    """Top-level tool_resources dict, keyed by the tool name from tool_spec."""
    return {
        TOOL_ANALYST: {
            "semantic_model_file": SEMANTIC_MODEL_FILE,
        },
        TOOL_SEARCH: {
            "search_service": SEARCH_SERVICE_NAME,
            "max_results": 10,
        },
    }


def _build_messages(turns: list) -> list:
    """Convert session_state turns into the API messages array."""
    messages = []
    for turn in turns:
        if turn["role"] == "user":
            messages.append({
                "role": "user",
                "content": [{"type": "text", "text": turn["text"]}],
            })
        elif turn["role"] == "assistant" and turn.get("text"):
            messages.append({
                "role": "assistant",
                "content": [{"type": "text", "text": turn["text"]}],
            })
    return messages


def call_agent(messages: list) -> dict:
    """POST to the Cortex Agent API and return parsed results."""
    body = {
        "model": AGENT_MODEL,
        "system_prompt": SYSTEM_PROMPT,
        "tools": _agent_tools(),
        "tool_resources": _agent_tool_resources(),
        "messages": messages,
    }
    resp = _snowflake.send_snow_api_request(
        "POST",
        "/api/v2/cortex/agent:run",
        {},          # query params
        {},          # headers
        body,
        {},          # extra
        120_000,     # timeout ms
    )
    if resp["status"] >= 400:
        raise Exception(
            f"Cortex Agent API error (HTTP {resp['status']}): {resp.get('content', '')}"
        )
    return _parse_sse(resp["content"])


def _parse_sse(raw: str) -> dict:
    """
    Parse the SSE stream from the Snowflake Cortex Agent API.

    Snowflake may send events in two formats:

    Format A — named events (event: header + data: payload):
      response.text.delta       — streaming text token
      response.text             — complete text block with optional annotations
      response.text.annotation  — search citation
      response.tool_use         — tool invoked
      response.tool_result      — tool completed
      response.table            — SQL result table
      response                  — final aggregated object (fallback)
      error                     — fatal error

    Format B — unnamed events (data: only, type field inside JSON):
      {"type": "content_block_delta",  "delta": {"type": "text_delta", "text": "..."}}
      {"type": "content_block_start",  "content_block": {"type": "tool_use", "name": "..."}}
      {"type": "message_delta", ...}
      {"type": "message_stop"}
    """
    result: dict = {
        "text": "",
        "tools_used": [],
        "sql": None,
        "sources": [],
        "error": None,
    }

    delta_parts: list[str] = []
    text_blocks: dict[int, str] = {}
    current_event: str = ""

    # Normalise input type
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    elif not isinstance(raw, str):
        raw = str(raw) if raw else ""

    for raw_line in raw.split("\n"):
        line = raw_line.strip()

        if not line:
            current_event = ""
            continue

        if line.startswith("event:"):
            current_event = line[6:].strip()
            continue

        if not line.startswith("data:"):
            continue

        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue

        try:
            ev = json.loads(payload)
        except json.JSONDecodeError:
            continue

        # ── Format A: dispatch on named SSE event ───────────────────────────
        if current_event == "response.text.delta":
            # Flat {"text": "..."} OR nested {"delta": {"type": "text_delta", "text": "..."}}
            text = ev.get("text") or (ev.get("delta") or {}).get("text", "")
            delta_parts.append(text)

        elif current_event == "response.text":
            idx  = ev.get("content_index", len(text_blocks))
            text = ev.get("text", "")
            if text:
                text_blocks[idx] = text
            for ann in ev.get("annotations", []):
                _handle_annotation(ann, result)

        elif current_event == "response.text.annotation":
            _handle_annotation(ev.get("annotation", ev), result)

        elif current_event == "response.tool_use":
            tool_name = ev.get("name", "")
            if tool_name and tool_name not in result["tools_used"]:
                result["tools_used"].append(tool_name)

        elif current_event == "response.tool_result":
            for item in ev.get("content", []):
                _extract_tool_artifacts(item, result)

        elif current_event == "response.table":
            if "sql" in ev and not result["sql"]:
                result["sql"] = ev["sql"]

        elif current_event == "error":
            result["error"] = (
                ev.get("message")
                or ev.get("error", {}).get("message")
                or str(ev)
            )

        elif current_event == "response":
            if not any(delta_parts) and not text_blocks:
                top_text = ev.get("text", "")
                if top_text:
                    delta_parts.append(top_text)
                for choice in ev.get("choices", []):
                    msg = choice.get("message", {})
                    for block in (msg.get("content") or []):
                        if isinstance(block, dict) and block.get("type") == "text":
                            delta_parts.append(block.get("text", ""))

        # ── Snowflake Cortex Agent actual streaming format ───────────────────
        # event: message.delta
        # data: {"delta": {"content": [{"index":0,"type":"text","text":"..."}]}}
        elif current_event == "message.delta":
            for block in (ev.get("delta", {}).get("content") or []):
                if isinstance(block, dict) and block.get("type") == "text":
                    delta_parts.append(block.get("text", ""))

        # ── Format B: no event: header — dispatch on "type" inside JSON ─────
        else:
            ev_type = ev.get("type", "")

            if ev_type == "content_block_delta":
                delta = ev.get("delta", {})
                if delta.get("type") == "text_delta":
                    delta_parts.append(delta.get("text", ""))

            elif ev_type == "content_block_start":
                block = ev.get("content_block", {})
                if block.get("type") == "tool_use":
                    tool_name = block.get("name", "")
                    if tool_name and tool_name not in result["tools_used"]:
                        result["tools_used"].append(tool_name)
                elif block.get("type") == "text" and block.get("text"):
                    delta_parts.append(block["text"])

            elif ev_type == "message_start":
                pass  # no content to extract

            elif ev_type == "message.delta":
                for block in (ev.get("delta", {}).get("content") or []):
                    if isinstance(block, dict) and block.get("type") == "text":
                        delta_parts.append(block.get("text", ""))

            elif ev_type in ("message_stop", "message_delta", "message.stop"):
                pass  # end signals, no content to extract

            # Unnamed event with no recognised type — try as a plain response
            elif not ev_type and not any(delta_parts) and not text_blocks:
                top_text = ev.get("text", "")
                if top_text:
                    delta_parts.append(top_text)
                for choice in ev.get("choices", []):
                    msg = choice.get("message", {})
                    for block in (msg.get("content") or []):
                        if isinstance(block, dict) and block.get("type") == "text":
                            delta_parts.append(block.get("text", ""))

    # Resolve final text: indexed text_blocks take precedence over deltas
    if text_blocks:
        result["text"] = "\n\n".join(text_blocks[k] for k in sorted(text_blocks))
    else:
        result["text"] = "".join(delta_parts)

    return result


def _handle_annotation(ann: dict, result: dict) -> None:
    """Process a search citation annotation into result sources."""
    if not isinstance(ann, dict):
        return
    ann_type = ann.get("type", "")
    if "search" in ann_type or "citation" in ann_type:
        result["sources"].append({
            "FILE_NAME": ann.get("doc_title") or ann.get("title") or "",
            "CHUNK_TEXT": ann.get("text") or ann.get("excerpt") or "",
            "PAGE_NUMBER": ann.get("page_number") or ann.get("page") or "",
        })


def _extract_tool_artifacts(item: dict, result: dict) -> None:
    """Pull SQL / search results out of a tool result content item."""
    if not isinstance(item, dict):
        return

    # Direct top-level fields
    if "sql" in item and not result["sql"]:
        result["sql"] = item["sql"]
    if "results" in item:
        result["sources"].extend(item["results"])
    if "searchResults" in item:
        result["sources"].extend(item["searchResults"])

    # Nested JSON payload
    if item.get("type") == "json" and isinstance(item.get("json"), dict):
        payload = item["json"]
        if "sql" in payload and not result["sql"]:
            result["sql"] = payload["sql"]
        if "results" in payload:
            result["sources"].extend(payload["results"])
        if "searchResults" in payload:
            result["sources"].extend(payload["searchResults"])


def run_sql(sql: str) -> pd.DataFrame:
    return get_session().sql(sql).to_pandas()


# ── Page config ────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="CRS AI Agent",
    page_icon="🤖",
    layout="wide",
)

# ── CSS ────────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
/* ── Colour tokens ── */
:root {
    --accent    : #cf6627;
    --accent2   : #1a6bb5;
    --border    : #e5e5e5;
    --text-main : #1a1a1a;
    --text-muted: #6b7280;
    --user-bg   : #f2ede6;
    --user-bdr  : #e4ddd4;
    --page-bg   : #f0efed;
    --tool-bg   : #f0f7ff;
    --tool-bdr  : #bfdbfe;
}

/* ── Chrome ── */
#MainMenu, footer                { visibility: hidden; }
[data-testid="stSidebar"]        { display: none !important; }
[data-testid="collapsedControl"] { display: none !important; }

/* ── User message bubble ── */
.msg-user { display: flex; justify-content: flex-end; margin: 0.6rem 0 1rem 3.5rem; }
.msg-user span {
    background: var(--user-bg); border: 1px solid var(--user-bdr);
    border-radius: 1.2rem 1.2rem 0.25rem 1.2rem;
    padding: 0.62rem 1.05rem;
    font-size: clamp(0.82rem, 1.4vw, 0.93rem);
    color: var(--text-main);
    max-width: 78%; white-space: pre-wrap; word-break: break-word; line-height: 1.55;
}

/* ── Agent label ── */
.msg-label {
    font-size: 0.67rem; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.09em; color: var(--accent); margin-bottom: 0.25rem; display: block;
}

/* ── Tool-use badge row ── */
.tool-row { display: flex; gap: 0.5rem; flex-wrap: wrap; margin: 0.3rem 0 0.5rem; }
.tool-badge {
    display: inline-flex; align-items: center; gap: 0.3rem;
    font-size: 0.73rem; font-weight: 600;
    background: var(--tool-bg); border: 1px solid var(--tool-bdr);
    color: var(--accent2); border-radius: 0.9rem;
    padding: 0.18rem 0.65rem;
}

/* ── Separator ── */
.msg-sep { border: none; border-top: 1px solid #eee; margin: 0.65rem 0; }

/* ── Suggestion chip button ── */
.chip-row { display: flex; flex-wrap: wrap; gap: 0.45rem; justify-content: center; margin: 1rem 0; }

/* ── Form chrome ── */
[data-testid="stForm"] { border: none !important; background: transparent !important; padding: 0 !important; margin: 0 !important; }
[data-baseweb="popover"], [data-baseweb="menu"] { z-index: 9999 !important; }

/* ── Send (form submit) button ── */
[data-testid="stFormSubmitButton"] button,
[data-testid="stFormSubmitButton"] button:hover {
    background: #cf6627 !important; color: #fff !important;
    border: none !important; border-radius: 8px !important;
    height: 2.2rem !important; width: 100% !important;
    font-size: 1.05rem !important; cursor: pointer !important;
}
</style>
""", unsafe_allow_html=True)

# ── JavaScript layout engine ───────────────────────────────────────────────────
st.markdown("""
<script>
(function layout() {
    var TOOLBAR_H = 56;
    var MAX_W     = 980;
    var BORDER    = '#e5e5e5';
    var PAGE_BG   = '#f0efed';

    var _chatEl = null, _chatScrollH = 0, _scrolledUp = false;

    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    function measure() {
        var vh = window.innerHeight, vw = window.innerWidth;
        var hH = clamp(Math.round(vh * 0.075), 52, 72);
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

        /* Style text inputs inside the input panel */
        document.querySelectorAll('[data-testid="stTextInput"] input').forEach(function(inp) {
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


# ── Session state ──────────────────────────────────────────────────────────────
if "turns" not in st.session_state:
    st.session_state.turns = []


# ── Panel containers (declared in DOM order) ───────────────────────────────────
header_area = st.container()
chat_area   = st.container()
input_area  = st.container()


# ── Panel 3 — Input ────────────────────────────────────────────────────────────
with input_area:
    st.markdown('<span id="_panel-i" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

    # Two levels of columns max (Streamlit limit is one level of nesting).
    # Outer centering cols removed — JS layout engine positions the panel.
    c_form_col, c_clear_col = st.columns([10.5, 1.3])          # level 1
    with c_form_col:
        with st.form("chat_form", clear_on_submit=True):
            c_text, c_send = st.columns([8.5, 1.5])            # level 2 — OK
            with c_text:
                user_input = st.text_input(
                    "question",
                    placeholder="Ask about driver risk scores, policies, incidents, telematics…",
                    label_visibility="collapsed",
                )
            with c_send:
                submitted = st.form_submit_button("Send ➤", use_container_width=True)
    with c_clear_col:
        clear_clicked = st.button("Clear 🗑", use_container_width=True)

if clear_clicked:
    st.session_state.turns = []
    st.experimental_rerun()

chip_q   = st.session_state.pop("_chip_q", None)
typed_q  = user_input.strip() if submitted and user_input else ""
question = chip_q or typed_q


# ── Panel 1 — Header ──────────────────────────────────────────────────────────
with header_area:
    st.markdown(
        '<span id="_panel-h" style="display:none;line-height:0"></span>'
        '<div style="display:flex;align-items:center;gap:0.6rem;height:100%">'
        '<span style="font-size:clamp(1.2rem,3vw,1.55rem)">🤖</span>'
        '<span style="font-size:clamp(1.0rem,2.4vw,1.4rem);font-weight:700;'
        'color:#1a1a1a;letter-spacing:-0.02em;white-space:nowrap;">'
        'CRS AI Agent'
        '</span>'
        '<span style="font-size:0.72rem;color:#6b7280;background:#fff;'
        'border:1px solid #e0e0e0;border-radius:0.45rem;padding:0.1rem 0.55rem;margin-left:0.3rem">'
        '📊 Cortex Analyst'
        '</span>'
        '<span style="font-size:0.72rem;color:#6b7280;background:#fff;'
        'border:1px solid #e0e0e0;border-radius:0.45rem;padding:0.1rem 0.55rem">'
        '🔍 Cortex Search'
        '</span>'
        '</div>',
        unsafe_allow_html=True,
    )


# ── Render helper — tool badges ────────────────────────────────────────────────
def _render_tool_badges(tools_used: list) -> None:
    if not tools_used:
        return
    badges = []
    for t in tools_used:
        if t == TOOL_ANALYST:
            badges.append('<span class="tool-badge">📊 Data warehouse query</span>')
        elif t == TOOL_SEARCH:
            badges.append('<span class="tool-badge">🔍 Document search</span>')
        else:
            badges.append(f'<span class="tool-badge">🔧 {t}</span>')
    st.markdown(
        '<div class="tool-row">' + "".join(badges) + "</div>",
        unsafe_allow_html=True,
    )


def _render_sources(sources: list) -> None:
    if not sources:
        return
    seen: set[str] = set()
    rows: list[str] = []
    for s in sources:
        fname = s.get("FILE_NAME", s.get("file_name", ""))
        page  = s.get("PAGE_NUMBER", s.get("page_number", ""))
        key   = f"{fname}:{page}"
        if key not in seen:
            seen.add(key)
            label = fname or "Unknown"
            if page:
                label += f" — p. {page}"
            rows.append(f"- {label}")
    if rows:
        with st.expander("📄 Document sources", expanded=False):
            st.markdown("\n".join(rows))


# ── Panel 2 — Chat ────────────────────────────────────────────────────────────
with chat_area:
    st.markdown('<span id="_panel-c" style="display:none;line-height:0"></span>', unsafe_allow_html=True)

    if not st.session_state.turns and not question:
        # ── Welcome screen ─────────────────────────────────────────────────
        st.markdown(
            '<div style="display:flex;flex-direction:column;align-items:center;'
            'justify-content:center;min-height:260px;text-align:center;padding:2rem 0">'
            '<div style="font-size:2.8rem;margin-bottom:0.8rem;line-height:1">🤖</div>'
            '<div style="font-size:1.38rem;font-weight:700;color:#1a1a1a;'
            'letter-spacing:-0.02em;margin-bottom:0.4rem">CRS AI Agent</div>'
            '<div style="font-size:0.91rem;color:#6b7280;line-height:1.65;max-width:500px;">'
            'One agent. Two intelligence tools. Ask anything about driver risk data '
            'or COTS policies — the agent routes to the right source automatically.'
            '</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        # Suggestion chips
        st.markdown(
            '<div style="text-align:center;font-size:0.8rem;color:#9ca3af;margin-bottom:0.4rem">'
            'Try asking…</div>',
            unsafe_allow_html=True,
        )
        col_pairs = st.columns(2)
        for i, q in enumerate(SUGGESTED_QUESTIONS):
            if col_pairs[i % 2].button(q, key=f"_chip_{i}", use_container_width=True):
                st.session_state["_chip_q"] = q
                st.experimental_rerun()

    else:
        # ── Render conversation ────────────────────────────────────────────
        for turn in st.session_state.turns:
            if turn["role"] == "user":
                safe = _html.escape(turn["text"])
                st.markdown(
                    f'<div class="msg-user"><span>{safe}</span></div>',
                    unsafe_allow_html=True,
                )
            else:
                st.markdown('<span class="msg-label">Agent</span>', unsafe_allow_html=True)

                _render_tool_badges(turn.get("tools_used", []))

                if turn.get("text"):
                    st.markdown(turn["text"])
                elif not turn.get("error") and not turn.get("sql"):
                    st.markdown(
                        "_No response received. The agent may still be starting up — "
                        "please try again or rephrase your question._"
                    )

                if turn.get("sql"):
                    with st.expander("📋 Generated SQL", expanded=False):
                        st.code(turn["sql"], language="sql")

                        # Offer to re-run SQL and show dataframe
                        if st.button("▶ Run query", key=f"_run_sql_{id(turn)}"):
                            try:
                                df = run_sql(turn["sql"])
                                st.dataframe(df, use_container_width=True)
                            except Exception as exc:
                                st.error(f"SQL error: {exc}")

                # Show the dataframe that was auto-executed after the agent responded
                _turn_df = turn.get("df")
                if _turn_df is not None and not _turn_df.empty:
                    st.dataframe(_turn_df, use_container_width=True)

                _render_sources(turn.get("sources", []))

                if turn.get("error"):
                    st.error(turn["error"])

            st.markdown('<hr class="msg-sep">', unsafe_allow_html=True)


# ── Process submitted question ─────────────────────────────────────────────────
if question:
    st.session_state.turns.append({"role": "user", "text": question})

    messages = _build_messages(st.session_state.turns)

    with st.spinner("Agent is thinking…"):
        try:
            result = call_agent(messages)
        except Exception as exc:
            st.session_state.turns.append({
                "role"      : "assistant",
                "text"      : "",
                "tools_used": [],
                "sql"       : None,
                "sources"   : [],
                "error"     : f"Agent error: {exc}",
            })
            st.experimental_rerun()

    # If SQL was returned but no dataframe yet, auto-run for inline display
    df    = None
    error = result.get("error")
    if result.get("sql") and not error:
        try:
            df = run_sql(result["sql"])
        except Exception as exc:
            error = f"SQL execution error: {exc}"

    st.session_state.turns.append({
        "role"      : "assistant",
        "text"      : result.get("text", ""),
        "tools_used": result.get("tools_used", []),
        "sql"       : result.get("sql"),
        "sources"   : result.get("sources", []),
        "df"        : df,
        "error"     : error,
    })
    st.experimental_rerun()
