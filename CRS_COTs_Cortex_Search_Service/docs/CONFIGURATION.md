# Configuration Guide

All Snowflake object names, compute resources, and algorithm parameters are controlled from `config/config.yml`. This file is gitignored — copy the example template and customise it for your environment.

---

## Quick Start

```bash
cp config/config.example.yml config/config.yml
# Edit config/config.yml with your values
python deploy.py --all
```

---

## Configuration File (`config/config.yml`)

```yaml
# Database & schema
database: AMS_POC
schema: NETRADYNE

# Stage names
document_stage: ANALYST_SEMANTIC_STAGE    # PDFs and source documents
app_stage: STREAMLIT_STAGE                # Streamlit app files

# Table names
chunks_table: DOCUMENT_CHUNKS

# Function / service / procedure names
chunking_function: CHUNK_TEXT
search_service: DOCUMENT_SEARCH_SERVICE
refresh_procedure: REFRESH_DOCUMENT_CHUNKS

# Streamlit app
app_name: CRS_COTs
app_title: "Commercial Off-the-Shelf (COTS) Q&A"

# Compute
warehouse: COMPUTE_WH
role: SNOWFLAKE_INTELLIGENCE_ADMIN

# Chunking algorithm
chunking:
  max_size: 1200      # characters per chunk
  overlap: 150        # overlap between adjacent chunks
```

---

## Configuration Priority

Settings are resolved in this order (highest wins):

1. **Environment variables** — `SNOWFLAKE_DATABASE`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_SCHEMA`, etc.
2. **`config/config.yml`** — main configuration file
3. **Hardcoded defaults** in `deploy.py` — fallback if config.yml is absent

---

## Environment Variable Overrides

Override any value without editing config.yml:

```bash
export SNOWFLAKE_DATABASE=MY_DATABASE
export SNOWFLAKE_SCHEMA=MY_SCHEMA
export SNOWFLAKE_WAREHOUSE=COMPUTE_WH_PROD
python deploy.py --all
```

Supported overrides:

| Variable | Overrides |
|---|---|
| `SNOWFLAKE_ACCOUNT` | Snowflake account identifier |
| `SNOWFLAKE_USER` | Login username |
| `SNOWFLAKE_PASSWORD` | Password (or use key-pair) |
| `SNOWFLAKE_ROLE` | `role` in config.yml |
| `SNOWFLAKE_WAREHOUSE` | `warehouse` in config.yml |
| `SNOWFLAKE_DATABASE` | `database` in config.yml |
| `SNOWFLAKE_SCHEMA` | `schema` in config.yml |

---

## Multi-Environment Setup

Create separate config files per environment:

```bash
cp config/config.example.yml config/config.dev.yml
cp config/config.example.yml config/config.prod.yml
# Edit each file for its environment
```

Deploy to each environment:

```bash
# Dev
cp config/config.dev.yml config/config.yml
python deploy.py --env dev --all

# Prod
cp config/config.prod.yml config/config.yml
python deploy.py --env prod --all
```

---

## Deployment Commands Reference

```bash
# Full deployment (recommended)
python deploy.py --all

# Step by step
python deploy.py --setup      # SQL infrastructure (stage, tables, search service, procedures)
python deploy.py --deploy     # Upload app files + create STREAMLIT object
python deploy.py --validate   # Health-check all components

# Production environment
python deploy.py --env prod --all

# Upload new documents and rebuild chunks
python deploy.py --upload --pdf-dir ./my-docs
```

---

## What Each Setting Controls

| Setting | Used by | Effect |
|---|---|---|
| `database` | `deploy.py`, SQL | All objects created in this database |
| `schema` | `deploy.py`, SQL | All objects created in this schema |
| `document_stage` | SQL | Where source PDFs are stored |
| `app_stage` | `deploy.py` | Where Streamlit files are uploaded |
| `chunks_table` | SQL, validation | Table storing parsed text chunks |
| `chunking_function` | SQL | Name of the JS chunking UDF |
| `search_service` | SQL, validation | Cortex Search Service name |
| `refresh_procedure` | SQL | Stored procedure for incremental refresh |
| `app_name` | `deploy.py` | Name of the STREAMLIT object in Snowsight |
| `app_title` | `deploy.py` | Browser tab title |
| `warehouse` | SQL, connection | Compute warehouse for queries |
| `role` | connection | Snowflake role used during deployment |
| `chunking.max_size` | SQL | Characters per text chunk (default 1200) |
| `chunking.overlap` | SQL | Overlap between adjacent chunks (default 150) |

---

## Migrating to a New Database or Schema

1. Update `config/config.yml`:
   ```yaml
   database: NEW_DATABASE
   schema: NEW_SCHEMA
   ```

2. Re-deploy:
   ```bash
   python deploy.py --all
   ```

All objects will be created in the new location. Old objects in the previous database/schema remain and must be dropped manually if no longer needed.

---

## Best Practices

- **Never commit `config/config.yml`** — it is in `.gitignore`
- Use `config/config.example.yml` as the committed template
- Use environment variables for CI/CD pipelines (secrets stay out of files)
- Keep one `config.*.yml` file per environment and swap before deploying

---

## Troubleshooting

| Problem | Solution |
|---|---|
| `config.yml not found` | Run `cp config/config.example.yml config/config.yml` |
| Wrong database used | Check `database` in config.yml; verify no `SNOWFLAKE_DATABASE` env var override |
| Objects in wrong schema | Check `schema` in config.yml |
| SQL names not replaced | Ensure config.yml values exactly match the placeholder strings in setup.sql |
| Old objects not removed | Drop them manually in Snowsight; deploy.py uses `CREATE ... IF NOT EXISTS` |
