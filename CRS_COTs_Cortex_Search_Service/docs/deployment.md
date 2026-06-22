# COTs Deployment Guide

## Overview

This guide covers deploying the Commercial Off-the-Shelf (COTS) Q&A COTs to Snowflake as a Streamlit application.

## Prerequisites

- **Snowflake Account** with `SNOWFLAKE_INTELLIGENCE_ADMIN` role
- **PDF Files** uploaded to a Snowflake stage
- **Python 3.9+** installed locally
- **Credentials** with appropriate permissions

## Snowflake Privileges Setup

The `SNOWFLAKE_INTELLIGENCE_ADMIN` role must have the following privileges to deploy successfully. As a Snowflake account admin, run:

```sql
-- Grant required privileges to the role
GRANT CREATE STAGE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT CREATE TABLE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT CREATE FUNCTION ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT CREATE PROCEDURE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT CREATE CORTEX SEARCH SERVICE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;  -- must be run as ACCOUNTADMIN
GRANT CREATE STREAMLIT ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;

-- Grant usage permissions
GRANT USAGE ON DATABASE AMS_POC TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT USAGE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
GRANT USAGE ON WAREHOUSE COMPUTE_WH TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
```

Run `SHOW GRANTS TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;` to verify privileges were granted.

## Deployment Methods

### Method 1: Python Script (Recommended)

#### Setup

1. Clone/download this repository:
   ```bash
   cd CRS_AI
   ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. Configure credentials:
   ```bash
   cp .env.example .env
   # Edit .env with your Snowflake credentials:
   # SNOWFLAKE_ACCOUNT=<your-account>
   # SNOWFLAKE_USER=<your-username>
   # SNOWFLAKE_PASSWORD=<your-password>
   ```

#### Deploy

Run the deployment script with one of these options:

```bash
# Full deployment (infrastructure + app + validation)
python deploy.py --all

# Or in stages:
python deploy.py --setup      # Create stage, parse PDFs, build search service
python deploy.py --deploy     # Upload app to Snowflake
python deploy.py --validate   # Health-check infrastructure

# Deploy to production environment
python deploy.py --env prod --all
```

### Method 2: Snowflake CLI

```bash
# Requires 'snow' CLI installed and configured
snow streamlit deploy
```

Uses the `snowflake.yml` project definition.

### Method 3: Manual (Snowsight)

1. Run `cortex_search_service_setup.sql` line-by-line in Snowsight SQL editor
2. In Snowsight: **Projects** → **Streamlit** → **+ Streamlit App**
3. Copy-paste `CRS_app.py` into the editor and click **Run**

## Post-Deployment

### Access the Application

1. Navigate to Snowsight
2. Go to **Projects** → **Streamlit**
3. Click the **COTs** app

**Note:** First-time access may take 1-2 minutes as Cortex Search indexes your documents.

### Add New Documents

After uploading new PDFs to the stage:

```sql
CALL AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS();
```

This incrementally refreshes only new files without re-parsing existing documents.

### Update Existing Documents

```sql
-- Delete chunks for the file to re-parse
DELETE FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS 
WHERE FILE_NAME = 'updated_report.pdf';

-- Refresh to re-parse
CALL AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS();
```

## Environment Profiles

Edit the `ENVIRONMENTS` dictionary in `deploy.py` to manage separate dev/prod configurations:

```python
ENVIRONMENTS: dict[str, dict] = {
    "dev": {
        "database":  "AMS_POC",
        "schema":    "NETRADYNE",
        "warehouse": "COMPUTE_WH",
        "role":      "SNOWFLAKE_INTELLIGENCE_ADMIN",
        "app_name":  "COTs",
        "app_stage": "STREAMLIT_STAGE",
    },
    "prod": {
        "database":  "AMS_POC_PROD",
        "schema":    "NETRADYNE",
        "warehouse": "COMPUTE_WH_PROD",
        "role":      "SNOWFLAKE_INTELLIGENCE_ADMIN",
        "app_name":  "COTs-Prod",
        "app_stage": "STREAMLIT_STAGE",
    },
}
```

## Validation

The `--validate` step checks:
- ✓ DOCUMENT_CHUNKS table is populated
- ✓ Cortex Search service is active
- ✓ Streamlit app is registered

```bash
python deploy.py --validate
```

## Authentication Options

### Password Authentication (Default)

```bash
SNOWFLAKE_ACCOUNT=your_account
SNOWFLAKE_USER=your_user
SNOWFLAKE_PASSWORD=your_password
```

### Key-Pair Authentication (Recommended for Production)

```bash
SNOWFLAKE_PRIVATE_KEY_PATH=/path/to/rsa_key.p8
SNOWFLAKE_PRIVATE_KEY_PASSPHRASE=optional_passphrase
```

Generate a key:
```bash
openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out rsa_key.p8 -v2 des3
```

## Troubleshooting

### Cortex Search Service Not Created

**Symptom:** `--setup` prints `[WARN] CREATE OR REPLACE CORTEX SEARCH SERVICE` and validation reports `[MISS] CORTEX SEARCH SERVICE DOCUMENT_SEARCH_SERVICE`.

**Cause:** The `SNOWFLAKE_INTELLIGENCE_ADMIN` role lacks the `CREATE CORTEX SEARCH SERVICE` privilege, which must be granted by an **ACCOUNTADMIN**.

**Fix:** Run the following as ACCOUNTADMIN, then re-run `python deploy.py --setup`:

```sql
-- Step 1: Grant the privilege (as ACCOUNTADMIN)
GRANT CREATE CORTEX SEARCH SERVICE ON SCHEMA AMS_POC.NETRADYNE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;

-- Step 2: Create the service (as SNOWFLAKE_INTELLIGENCE_ADMIN)
CREATE OR REPLACE CORTEX SEARCH SERVICE AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE
  ON CHUNK_TEXT
  ATTRIBUTES FILE_NAME, PAGE_NUMBER, CHUNK_ID, CHUNK_CATEGORY
  WAREHOUSE = COMPUTE_WH
  TARGET_LAG = '1 hour'
  AS (SELECT CHUNK_TEXT, FILE_NAME, PAGE_NUMBER, CHUNK_ID, CHUNK_CATEGORY
      FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS);
```

### Deployment Script Fails

**Error:** `Missing required environment variable`

**Fix:** Verify `.env` has all required variables:
```bash
cat .env
```

### App Won't Load

**Cause:** Cortex Search service not yet active (first-time setup takes 1-2 minutes)

**Fix:** Wait 2-3 minutes after deployment. Check Snowsight logs if it persists.

### No Chunks Found

**Error:** "I could not find any relevant information…"

**Fix:** Verify PDFs were parsed:
```sql
SELECT COUNT(*) FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS;
```

Should return > 0. If empty, re-run `python deploy.py --setup`.

### Validation Fails

Check each component:
```sql
-- Verify chunk table
SELECT COUNT(*) FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS;

-- Verify search service
SHOW CORTEX SEARCH SERVICES IN SCHEMA AMS_POC.NETRADYNE;

-- Verify app
SHOW STREAMLITS LIKE 'COTs' IN SCHEMA AMS_POC.NETRADYNE;
```

## Performance Tuning

### Chunk Size

In `cortex_search_service_setup.sql`, adjust the `CHUNK_TEXT` parameters:

```sql
AMS_POC.NETRADYNE.CHUNK_TEXT(e.ELEMENT_TEXT, 1200, 150)
                                                     ^^^^  ^^^
                                                   size  overlap
```

- **Increase** (1500+) for large tables that should stay together
- **Decrease** (800-) for more granular retrieval

### Retrieval Count

In the app sidebar, adjust "Chunks to retrieve":
- **Default:** 5 per query (dual-query may return up to 10)
- **Increase to 8-10** for broader document sets
- **Decrease to 3** for focused, tightly-scoped retrieval

### Model Selection

- **Fast & cheap:** `snowflake-arctic`
- **Balanced:** `mistral-large2`
- **Best quality:** `claude-3-5-sonnet`

## Security Checklist

- [ ] `.env` is in `.gitignore` and never committed
- [ ] Using key-pair authentication for production
- [ ] Snowflake role has minimum required permissions
- [ ] PDF documents contain no sensitive unencrypted data
- [ ] Access logs are monitored

## Support

For issues or questions, refer to:
- [Snowflake Cortex Documentation](https://docs.snowflake.com/en/user-guide/ml-functions)
- [Streamlit Documentation](https://docs.streamlit.io)
- [Cortex Search Overview](https://docs.snowflake.com/en/user-guide/cortex-search-overview)
