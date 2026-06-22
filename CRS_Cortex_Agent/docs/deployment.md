# CRS Cortex Agent — Deployment Guide

This guide covers every step required to deploy the CRS Cortex Agent from scratch, including prerequisite verification, credential setup, and post-deployment validation.

---

## 1. Prerequisites

### 1.1 Upstream services

The agent is a thin orchestration layer — it does **not** own any data infrastructure. Both of the following must already be deployed and healthy before you proceed:

| Service | Deployed by | Verify with |
|---|---|---|
| Cortex Analyst semantic model | `CRS_Cortex_Analyst/deploy.py` | `SHOW STAGES LIKE 'CRS_CORTEX_ANALYST_SEMANTIC_VIEW' IN SCHEMA AMS_POC.CRS_GOLD;` |
| Cortex Search service | `CRS_COTs_Cortex_Search_Service/deploy.py` | `SHOW CORTEX SEARCH SERVICES IN SCHEMA AMS_POC.NETRADYNE;` |

If either is missing, deploy it first and return here.

### 1.2 Python environment

```bash
# Python 3.9 or later
python --version

# Install deployment dependency
pip install snowflake-connector-python
```

### 1.3 Snowflake role

The deploying role needs:

```sql
PRIVILEGE                         OBJECT
--------------------------------- -----------------------------------------------
CREATE STAGE                      AMS_POC.CRS_GOLD  (schema)
CREATE STREAMLIT                  AMS_POC.CRS_GOLD  (schema)
USAGE ON STAGE                    AMS_POC.CRS_GOLD.STREAMLIT_STAGE
READ ON STAGE                     AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW
USAGE ON CORTEX SEARCH SERVICE    AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE
USAGE ON WAREHOUSE                COMPUTE_WH
```

The default role `SNOWFLAKE_INTELLIGENCE_ADMIN` already holds these if the other two apps were deployed successfully.

---

## 2. Deployment methods

### Method A — Python script (recommended)

```bash
cd CRS_Cortex_Agent

# Supply credentials via environment variables (preferred for CI/CD)
export SNOWFLAKE_ACCOUNT=<account-id>        # e.g. xy12345.us-east-1
export SNOWFLAKE_USER=<username>
export SNOWFLAKE_PASSWORD=<password>
export SNOWFLAKE_ROLE=SNOWFLAKE_INTELLIGENCE_ADMIN     # optional, this is the default
export SNOWFLAKE_WAREHOUSE=COMPUTE_WH                  # optional, this is the default

python deploy.py
```

The script will prompt interactively for any missing values.

**Expected output:**

```
===  CRS Cortex Agent — Deployment  ===

Snowflake connection details:
Connecting to xy12345.us-east-1 as <user>... connected

Step 1 — Verifying upstream services
  [OK] Analyst stage found: AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW
  [OK] Cortex Search service found: AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE

Step 2 — Streamlit app stage
  >>  Creating stage STREAMLIT_STAGE... done
  >>  Uploading CRS_CORTEX_AGENT_APP.py → @AMS_POC.CRS_GOLD.STREAMLIT_STAGE... done
  >>  Uploading environment.yml → @AMS_POC.CRS_GOLD.STREAMLIT_STAGE... done

Step 3 — Streamlit application
  >>  Creating Streamlit app CRS_CORTEX_AGENT... done

[OK]  Deployment complete!

   App URL   : https://<account>.snowflakecomputing.com/...
   App name  : AMS_POC.CRS_GOLD.CRS_CORTEX_AGENT
   Stage     : @AMS_POC.CRS_GOLD.STREAMLIT_STAGE
```

### Method B — Snowflake CLI

Install the Snowflake CLI (`snow`) if not already installed:

```bash
pip install snowflake-cli-labs
```

Configure your connection:

```bash
snow connection add
```

Then deploy from the `CRS_Cortex_Agent/` directory:

```bash
cd CRS_Cortex_Agent
snow streamlit deploy --connection <connection-name>
```

### Method C — Manual SQL

If the automated scripts fail, deploy manually in Snowsight or SnowSQL:

**Step 1 — Upload files to stage**

```sql
USE ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
USE WAREHOUSE COMPUTE_WH;
USE DATABASE AMS_POC;
USE SCHEMA CRS_GOLD;

CREATE STAGE IF NOT EXISTS STREAMLIT_STAGE
    DIRECTORY = (ENABLE = TRUE)
    COMMENT = 'Streamlit application files';

-- Upload via Snowsight: Data → Stages → STREAMLIT_STAGE → + Files
-- Or via SnowSQL:
PUT 'file:///path/to/CRS_Cortex_Agent/CRS_CORTEX_AGENT_APP.py'
    @AMS_POC.CRS_GOLD.STREAMLIT_STAGE OVERWRITE = TRUE AUTO_COMPRESS = FALSE;

PUT 'file:///path/to/CRS_Cortex_Agent/environment.yml'
    @AMS_POC.CRS_GOLD.STREAMLIT_STAGE OVERWRITE = TRUE AUTO_COMPRESS = FALSE;
```

**Step 2 — Create the Streamlit app**

```sql
CREATE OR REPLACE STREAMLIT AMS_POC.CRS_GOLD.CRS_CORTEX_AGENT
    ROOT_LOCATION = '@AMS_POC.CRS_GOLD.STREAMLIT_STAGE'
    MAIN_FILE     = 'CRS_CORTEX_AGENT_APP.py'
    QUERY_WAREHOUSE = COMPUTE_WH
    TITLE         = 'CRS AI Agent — Unified Driver Risk Intelligence';
```

---

## 3. Post-deployment validation

### 3.1 Open the app

Snowsight → left nav → **Streamlit** → `CRS_CORTEX_AGENT`

### 3.2 Smoke test

Run these questions in order to validate both tools:

| Question | Expected tool | Expected result |
|---|---|---|
| "What is the average composite risk score by branch?" | CRS_DRIVER_RISK_ANALYST | Table with branch names and scores |
| "How does the Netradyne driver scoring algorithm work?" | CRS_DOCUMENT_SEARCH | Explanation from policy docs |
| "Which RED-tier drivers had the most incidents this year?" | CRS_DRIVER_RISK_ANALYST | Driver list with incident counts |
| "What is the policy for speeding violations?" | CRS_DOCUMENT_SEARCH | Policy excerpt with source citation |

### 3.3 Verify tool badges

Each response should show one or more coloured badges:
- **📊 Data warehouse query** — Cortex Analyst was invoked
- **🔍 Document search** — Cortex Search was invoked

If no badges appear but an answer is returned, the SSE parsing still collected text. If the app returns an error, see Section 5.

---

## 4. Re-deployment / updates

When you update `CRS_CORTEX_AGENT_APP.py`, re-run:

```bash
python deploy.py
```

The `CREATE OR REPLACE STREAMLIT` statement in Step 3 replaces the existing app without downtime. File uploads use `OVERWRITE = TRUE`, so the stage is always in sync.

---

## 5. Troubleshooting

### API error 400 — Bad request

The most common causes:

1. **Invalid model name** — Check `AGENT_MODEL` in the app. Valid values: `claude-3-5-sonnet`, `mistral-large2`, `llama3.3-70b`. The exact list depends on your Snowflake region.

2. **Stage path wrong** — Verify the semantic model path:
   ```sql
   LIST @AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW;
   -- Should return: CRS_CORTEX_ANALYST_SEMANTIC_VIEW.yml
   ```

3. **Search service name wrong** — Verify:
   ```sql
   SHOW CORTEX SEARCH SERVICES IN SCHEMA AMS_POC.NETRADYNE;
   -- Should return: DOCUMENT_SEARCH_SERVICE
   ```

### API error 401 / 403 — Permissions

The app's query warehouse role needs access to both services:

```sql
GRANT USAGE ON STAGE AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW
    TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;

GRANT USAGE ON CORTEX SEARCH SERVICE AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE
    TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
```

### Empty answer / no text

The agent ran but the response text was empty. Steps to diagnose:

1. Check Snowflake query history for the Streamlit session — look for calls to `/api/v2/cortex/agent:run`
2. Inspect the raw SSE content in the response body
3. If the SSE format has changed, update `_parse_sse()` in `CRS_CORTEX_AGENT_APP.py`

### "Analyst stage not found" during deploy

The `CRS_Cortex_Analyst` app has not been deployed. Deploy it first:

```bash
cd ../CRS_Cortex_Analyst
python deploy.py
```

### "Search service not found" during deploy

The `CRS_COTs_Cortex_Search_Service` app has not been deployed. Deploy it first:

```bash
cd ../CRS_COTs_Cortex_Search_Service
python deploy.py
```

### Timeout errors

The default agent timeout is 60 seconds. For complex multi-tool questions the agent may need more time. Increase the timeout in `call_agent()`:

```python
resp = _snowflake.send_snow_api_request(
    "POST",
    "/api/v2/cortex/agent:run",
    {}, {}, body, {},
    120_000,   # increase to 120 s
)
```

---

## 6. Environment variables reference

| Variable | Default | Required | Description |
|---|---|---|---|
| `SNOWFLAKE_ACCOUNT` | — | Yes | Account identifier (e.g. `xy12345.us-east-1`) |
| `SNOWFLAKE_USER` | — | Yes | Snowflake username |
| `SNOWFLAKE_PASSWORD` | — | Yes* | Password (*or use key-pair) |
| `SNOWFLAKE_ROLE` | `SNOWFLAKE_INTELLIGENCE_ADMIN` | No | Role for deployment |
| `SNOWFLAKE_WAREHOUSE` | `COMPUTE_WH` | No | Warehouse for deployment |
| `SNOWFLAKE_DATABASE` | `AMS_POC` | No | Target database |
| `SNOWFLAKE_SCHEMA` | `CRS_GOLD` | No | Target schema |

---

## 7. Deployment checklist

- [ ] `CRS_Cortex_Analyst` semantic model deployed and stage verified
- [ ] `CRS_COTs_Cortex_Search_Service` search service deployed and indexed
- [ ] `snowflake-connector-python` installed in local Python environment
- [ ] Snowflake credentials available (env vars or interactive)
- [ ] Role has `CREATE STAGE`, `CREATE STREAMLIT`, and access to both upstream services
- [ ] `python deploy.py` completed with `[OK] Deployment complete!`
- [ ] App opens in Snowsight without error
- [ ] Smoke test passed for both tool types (see Section 3.2)
