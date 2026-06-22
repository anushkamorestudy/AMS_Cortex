"""
Snowflake audit logger for the COTS Q&A Streamlit app.

Writes one record to APP_QUERY_AUDIT per user query — success or failure.
Errors are stored in st.session_state["_audit_error"] but never raised.
"""

import base64
import uuid

import streamlit as st

# Keep in sync with constants in CRS_app.py
_DATABASE    = "AMS_POC"
_SCHEMA      = "NETRADYNE"
_AUDIT_TABLE = "APP_QUERY_AUDIT"


def _sql_str(value) -> str:
    """SQL expression for a text column.
    Non-empty → BASE64_DECODE_STRING('<b64>') to avoid all escaping issues.
    Empty / None → NULL  (BASE64_DECODE_STRING('') is rejected by Snowflake).
    """
    s = "" if value is None else str(value)
    if not s:
        return "NULL"
    b64 = base64.b64encode(s.encode("utf-8")).decode("ascii")
    return f"BASE64_DECODE_STRING('{b64}')"


def get_session_id() -> str:
    """Return a stable UUID for the current browser session."""
    if "audit_session_id" not in st.session_state:
        st.session_state["audit_session_id"] = str(uuid.uuid4())
    return st.session_state["audit_session_id"]


def log_query(
    session,
    *,
    user_query: str,
    reformulated_query: str = "",
    model: str = "",
    chunks_retrieved: int = 0,
    context_chars: int = 0,
    response_time_ms: int = 0,
    answer_length: int = 0,
    is_error: bool = False,
    error_message: str = "",
) -> None:
    """Insert one audit record. Errors are captured in session_state, never raised."""
    try:
        sid = get_session_id()
        session.sql(f"""
            INSERT INTO {_DATABASE}.{_SCHEMA}.{_AUDIT_TABLE}
                (SESSION_ID, USER_QUERY, REFORMULATED_QUERY, MODEL_USED,
                 CHUNKS_RETRIEVED, CONTEXT_CHARS, RESPONSE_TIME_MS,
                 ANSWER_LENGTH, IS_ERROR, ERROR_MESSAGE)
            SELECT
                '{sid}',
                {_sql_str(user_query)},
                {_sql_str(reformulated_query)},
                {_sql_str(model)},
                {int(chunks_retrieved)},
                {int(context_chars)},
                {int(response_time_ms)},
                {int(answer_length)},
                {str(is_error).upper()},
                {_sql_str(error_message)}
        """).collect()
        session.sql("COMMIT").collect()
        st.session_state.pop("_audit_error", None)
    except Exception as exc:
        st.session_state["_audit_error"] = str(exc)
