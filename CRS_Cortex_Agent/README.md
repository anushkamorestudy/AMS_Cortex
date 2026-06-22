# CRS Cortex Agent

**Unified Driver Risk Intelligence** — a single AI agent that orchestrates Snowflake's Cortex Analyst and Cortex Search to answer any question about CRS driver data, policies, and telematics documents.

---

## What it does

The CRS Cortex Agent combines two specialised intelligence tools into one conversational interface:

| Tool | Type | Used for |
|---|---|---|
| **CRS_DRIVER_RISK_ANALYST** | Cortex Analyst (NL→SQL) | Risk scores, branch performance, driver tiers, incident counts, claim distributions |
| **CRS_DOCUMENT_SEARCH** | Cortex Search (RAG) | Policy documents, telematics manuals, scoring methodology, compliance guidelines |

The underlying LLM (`claude-3-5-sonnet`) reads the user's question, decides which tool to call (or both), executes the query or search on Snowflake infrastructure, and synthesises a grounded, cited answer.

---

## Architecture

```
User question
      │
      ▼
CRS Cortex Agent (Streamlit-in-Snowflake)
      │
      ├── POST /api/v2/cortex/agent:run
      │         │
      │         ├── Tool: CRS_DRIVER_RISK_ANALYST
      │         │     └── Semantic model: AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW
      │         │           → Translates NL → SQL → executes → returns results
      │         │
      │         └── Tool: CRS_DOCUMENT_SEARCH
      │               └── Search service: AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE
      │                     → Semantic chunk retrieval → returns source excerpts
      │
      └── Synthesised answer with citations
```

### Upstream dependencies

The agent reuses existing infrastructure — **nothing new is created at the data layer**:

| Resource | Location | Created by |
|---|---|---|
| Cortex Analyst semantic model | `AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW` stage | `CRS_Cortex_Analyst/deploy.py` |
| Cortex Search service | `AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE` | `CRS_COTs_Cortex_Search_Service/deploy.py` |

Both must be deployed before the agent can be used.

---

## Quick start

### Prerequisites

- Python 3.9+
- `snowflake-connector-python` (`pip install snowflake-connector-python`)
- Snowflake role with `CREATE STREAMLIT` and `CREATE STAGE` privileges (e.g. `SNOWFLAKE_INTELLIGENCE_ADMIN`)
- Both upstream services already deployed (see above)

### Deploy

```bash
cd CRS_Cortex_Agent

# Set credentials (or supply them interactively)
export SNOWFLAKE_ACCOUNT=<account-id>
export SNOWFLAKE_USER=<username>
export SNOWFLAKE_PASSWORD=<password>

python deploy.py
```

The script will:
1. Verify the upstream Cortex Analyst stage and Search service exist
2. Create `AMS_POC.CRS_GOLD.STREAMLIT_STAGE` if needed
3. Upload app files to the stage
4. Create the Streamlit app `AMS_POC.CRS_GOLD.CRS_CORTEX_AGENT`

### Or deploy with Snowflake CLI

```bash
snow streamlit deploy
```

### Open the app

Snowsight → **Streamlit** → `CRS_CORTEX_AGENT`

---

## File structure

```
CRS_Cortex_Agent/
├── CRS_CORTEX_AGENT_APP.py   # Streamlit app — agent UI + API integration
├── environment.yml            # Conda packages for Streamlit in Snowflake
├── snowflake.yml              # Snowflake CLI project definition
├── deploy.py                  # Python deployment script
├── README.md                  # This file
└── docs/
    └── deployment.md          # Detailed deployment walkthrough
```

---

## Suggested questions

The welcome screen shows eight built-in suggestions. You can also ask freely:

**Structured data (Cortex Analyst)**
- "What is the average composite risk score by branch?"
- "Which drivers are in the RED risk tier?"
- "Show me the distribution of drivers across risk tiers"
- "How many incidents occurred per month?"

**Document search (Cortex Search)**
- "How does the Netradyne driver scoring algorithm work?"
- "What telematics events trigger a safety alert?"
- "What is the policy for handling speeding violations?"
- "What are the green zone score thresholds?"

**Multi-tool (both)**
- "Which RED-tier drivers had the most speeding events, and what is the policy for that?"
- "Give me the average risk score by branch and explain how the score is calculated"

---

## Configuration

All configuration lives in constants at the top of `CRS_CORTEX_AGENT_APP.py`:

| Constant | Default | Description |
|---|---|---|
| `DATABASE` | `AMS_POC` | Snowflake database |
| `ANALYST_SCHEMA` | `CRS_GOLD` | Schema for Cortex Analyst resources |
| `SEARCH_SCHEMA` | `NETRADYNE` | Schema for Cortex Search service |
| `AGENT_MODEL` | `claude-3-5-sonnet` | LLM model for the agent |
| `SEMANTIC_MODEL_FILE` | (derived) | Stage path to the semantic YAML |
| `SEARCH_SERVICE_NAME` | (derived) | Fully-qualified search service name |
| `SYSTEM_PROMPT` | (inline) | Agent behaviour instructions |

To change the model, update `AGENT_MODEL`. Supported values: `claude-3-5-sonnet`, `mistral-large2`, `llama3.3-70b`.

---

## How the agent routes questions

The system prompt instructs the LLM with explicit routing rules:

1. **Quantitative / trend** → `CRS_DRIVER_RISK_ANALYST` (executes SQL)
2. **Policy / methodology / document** → `CRS_DOCUMENT_SEARCH` (retrieves chunks)
3. **Broad / ambiguous** → both tools used in sequence
4. **Uncertain** → tries Analyst first, then falls back to Search

The routing is LLM-driven — the agent may use both tools in one turn for complex questions.

---

## SSE response parsing

The Cortex Agent API returns a Server-Sent Events (SSE) stream. The app parses:

- `content_block_delta / text_delta` → accumulates the final answer text
- `content_block_start / tool_use` → records which tool(s) were invoked
- `tool_results` / `content_block_start / tool_result` → extracts SQL (from Analyst) and source documents (from Search)

The UI then shows:
- Tool badges (📊 Data warehouse query / 🔍 Document search)
- The natural-language answer
- An expandable SQL panel (if Analyst was used)
- An expandable sources panel (if Search was used)

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `Agent API error (HTTP 400)` | Invalid model name or missing tool resource | Check `AGENT_MODEL` and that both upstream services exist |
| `Agent API error (HTTP 401/403)` | Insufficient privileges | Grant `USAGE` on the Cortex Analyst stage and Search service to the app role |
| No answer, empty text | SSE parsing mismatch | Inspect `resp["content"]` in the Snowflake query history; report the raw SSE format |
| "Analyst stage not found" during deploy | CRS_Cortex_Analyst not deployed | Run `CRS_Cortex_Analyst/deploy.py` first |
| "Search service not found" during deploy | CRS_COTs not deployed | Run `CRS_COTs_Cortex_Search_Service/deploy.py` first |

---

## Required Snowflake privileges

The role used by the Streamlit app (`SNOWFLAKE_INTELLIGENCE_ADMIN`) must have:

```sql
GRANT USAGE ON DATABASE AMS_POC TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT USAGE ON SCHEMA AMS_POC.CRS_GOLD TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT USAGE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT READ ON STAGE AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT USAGE ON CORTEX SEARCH SERVICE AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT USAGE ON WAREHOUSE COMPUTE_WH TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
```

---

## Related apps

| App | Folder | Purpose |
|---|---|---|
| CRS Cortex Analyst | `CRS_Cortex_Analyst/` | Standalone NL→SQL over driver risk data |
| CRS COTs Q&A | `CRS_COTs_Cortex_Search_Service/` | Standalone RAG over telematics documents |
| **CRS Cortex Agent** | `CRS_Cortex_Agent/` | **Unified agent combining both** |
