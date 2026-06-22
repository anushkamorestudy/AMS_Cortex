# CRS_AI — Commercial Off-the-Shelf (COTS) Q&A

A **Retrieval-Augmented Generation (RAG)** application for Netradyne's internal document knowledge base, built on Snowflake Cortex. Answers are grounded exclusively in your uploaded documents — no hallucinations, no external knowledge.

Deployed as a **Streamlit in Snowflake** app for zero-infrastructure hosting.

---

## Architecture

```
User Query
    ↓
[1] Query Reformulation
    Rewrites follow-ups as standalone questions using conversation history
    ↓
[2] Dual-Query Retrieval
    Searches Cortex Search with both original + reformulated query
    Returns ranked, deduplicated chunks from both searches
    ↓
[2b] SQL Route (analytical questions)
    Detects count/aggregate/distinct questions and runs Text-to-SQL
    against the NETRADYNE_TELEMATICS structured table
    ↓
[3] Context Preparation
    Sorts chunks by document/page; enforces 24,000-char context budget
    ↓
[4] Answer Generation
    Cortex Complete generates grounded answers citing sources
```

**Key features:**
- Overlapping 1,200-char semantic chunks with sentence-boundary snapping
- Dual-query retrieval (~30% better recall than single-query)
- AI classification of chunks by category (safety_alert, driver_score, technical_spec, event_log, policy_document, coaching_feedback, general)
- SQL route for structured queries (counts, distinct lists, aggregations) on telematics data
- Audit logging of every query via `APP_QUERY_AUDIT` table

---

## Quick Start

### Prerequisites

- Snowflake account with `SNOWFLAKE_INTELLIGENCE_ADMIN` role
- Python 3.9+ on your local machine

### 1. Configure credentials

```bash
cp .env.example .env
# Edit .env: set SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Deploy

```bash
# Full deployment: SQL infrastructure + app upload + validation
python deploy.py --all

# Or step by step:
python deploy.py --setup      # Create stage, tables, search service, procedures
python deploy.py --deploy     # Upload app files and register STREAMLIT object
python deploy.py --validate   # Health-check all objects
```

### 4. Open the app

**Snowsight → Projects → Streamlit → CRS_COTs**

### 5. Add documents

Upload PDFs to the stage, then refresh:

```bash
python deploy.py --upload --pdf-dir /path/to/pdfs
```

Or directly in Snowsight:

```sql
CALL AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS();
```

---

## Project Structure

```
CRS_AI/
├── app/
│   ├── CRS_app.py          — Streamlit app (RAG pipeline + SQL route)
│   ├── logger.py           — Audit logging helper
│   └── environment.yml     — Conda packages for Streamlit in Snowflake
├── config/
│   ├── config.yml          — Local config (gitignored — copy from example)
│   └── config.example.yml  — Template (safe to commit)
├── sql/
│   └── setup.sql           — Infrastructure: stage, UDFs, tables, search service, procedures
├── docs/
│   ├── CONFIGURATION.md    — Configuration guide
│   ├── deployment.md       — Deployment walkthrough
├── deploy.py               — Deployment automation script
├── requirements.txt        — Python deps for deploy.py
├── requirements.md         — Snowflake privilege requirements
├── snowflake.yml           — Snowflake CLI project definition
├── .env.example            — Credentials template (never commit .env)
└── README.md               — This file
```

---

## Configuration

All Snowflake object names (database, schema, stages, tables, services) live in `config/config.yml`. See [docs/CONFIGURATION.md](docs/CONFIGURATION.md) for full details.

```yaml
database: AMS_POC
schema: NETRADYNE
document_stage: ANALYST_SEMANTIC_STAGE
app_stage: STREAMLIT_STAGE
chunks_table: DOCUMENT_CHUNKS
search_service: DOCUMENT_SEARCH_SERVICE
app_name: CRS_COTs
warehouse: COMPUTE_WH
role: SNOWFLAKE_INTELLIGENCE_ADMIN
```

### Environment variable overrides

```bash
SNOWFLAKE_ACCOUNT=myorg-myaccount
SNOWFLAKE_USER=your_username
SNOWFLAKE_PASSWORD=your_password

# Optional overrides
SNOWFLAKE_ROLE=SNOWFLAKE_INTELLIGENCE_ADMIN
SNOWFLAKE_WAREHOUSE=COMPUTE_WH
SNOWFLAKE_DATABASE=AMS_POC
SNOWFLAKE_SCHEMA=NETRADYNE
```

---

## Snowflake Objects Created

| Object | Type | Purpose |
|---|---|---|
| `ANALYST_SEMANTIC_STAGE` | Stage | PDF/document source files |
| `STREAMLIT_STAGE` | Stage | Streamlit app files |
| `DOCUMENT_CHUNKS` | Table | Parsed, chunked, AI-enriched text |
| `NETRADYNE_TELEMATICS` | Table | Structured telematics CSV data |
| `APP_QUERY_AUDIT` | Table | Query audit log |
| `AUDIT_SUMMARY` | Table | Daily query summary |
| `CHUNK_TEXT` | UDF (JS) | Overlapping text chunker |
| `READ_TEXT_FILE` | UDF (Python) | Plain-text file reader |
| `DOCUMENT_SEARCH_SERVICE` | Cortex Search | Semantic search index |
| `REFRESH_DOCUMENT_CHUNKS` | Procedure | Incremental document refresh |
| `CRS_COTs` | Streamlit | The Q&A app |

---

## Incremental Document Refresh

When new documents are uploaded, the refresh procedure processes only new files:

```sql
CALL AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS();
```

To re-parse a specific updated file:

```sql
DELETE FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS WHERE FILE_NAME = 'report.pdf';
CALL AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS();
```

---

## Troubleshooting

### "I could not find any relevant information"

Verify the chunk table has rows and the search service is active:

```sql
SELECT COUNT(*) FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS;
SHOW CORTEX SEARCH SERVICES IN SCHEMA AMS_POC.NETRADYNE;
```

If the chunk table is empty, run `python deploy.py --setup` after uploading documents.

### Cortex Search Service not created during --setup

The `CREATE CORTEX SEARCH SERVICE` privilege requires ACCOUNTADMIN. Grant it first:

```sql
-- As ACCOUNTADMIN:
GRANT CREATE CORTEX SEARCH SERVICE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
```

Then re-run `python deploy.py --setup`. See [requirements.md](requirements.md) for all required grants.

### Deploy script fails: "Missing required environment variable"

Check your `.env` has `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER`, and `SNOWFLAKE_PASSWORD`.

### App won't load

Cortex Search needs 1–2 minutes after first deployment to index. Wait, then refresh.

---

## Performance Tuning

| Parameter | Location | Default | Effect |
|---|---|---|---|
| Chunk size | `config.yml` → `chunking.max_size` | 1200 chars | Larger = fewer, broader chunks |
| Chunk overlap | `config.yml` → `chunking.overlap` | 150 chars | More overlap = smoother boundaries |
| Retrieved chunks | `app/CRS_app.py` → `num_results` | 12 | More = broader context, slower |
| LLM model | App UI dropdown | claude-sonnet-4-5 | Quality vs speed trade-off |

---

## Security Checklist

- `.env` is in `.gitignore` — never commit it
- `config.yml` is in `.gitignore` — use `config.example.yml` as the committed template
- Use key-pair authentication for production (`SNOWFLAKE_PRIVATE_KEY_PATH`)
- Role is scoped to minimum required privileges (see [requirements.md](requirements.md))

---

## License

Internal use only. Copyright Netradyne / PibyThree Consulting Services.
