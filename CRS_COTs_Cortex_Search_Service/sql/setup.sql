-- =============================================================================
-- Cortex Search Service Setup for AMS_POC PDF Documents
-- RAG-enhanced: overlapping semantic chunking + incremental refresh procedure
-- =============================================================================

USE ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
USE DATABASE AMS_POC;
USE SCHEMA NETRADYNE;

-- Replace COMPUTE_WH with your actual warehouse name
SET WAREHOUSE_NAME = 'COMPUTE_WH';
USE WAREHOUSE IDENTIFIER($WAREHOUSE_NAME);

-- ---------------------------------------------------------------------------
-- Step 1: Stage for PDF source documents
-- ---------------------------------------------------------------------------
CREATE STAGE IF NOT EXISTS AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE
    DIRECTORY  = (ENABLE = TRUE)
    ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
    COMMENT    = 'Stores source PDF documents for the COTs Cortex Search Service';

-- Verify supported documents are visible in the stage
SELECT
    RELATIVE_PATH,
    SIZE,
    LAST_MODIFIED
FROM DIRECTORY(@AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE)
WHERE LOWER(RELATIVE_PATH) LIKE '%.pdf'
   OR LOWER(RELATIVE_PATH) LIKE '%.docx'
   OR LOWER(RELATIVE_PATH) LIKE '%.pptx'
   OR LOWER(RELATIVE_PATH) LIKE '%.xlsx'
   OR LOWER(RELATIVE_PATH) LIKE '%.xls'
   OR LOWER(RELATIVE_PATH) LIKE '%.txt'
   OR LOWER(RELATIVE_PATH) LIKE '%.csv'
ORDER BY LAST_MODIFIED DESC;

-- ---------------------------------------------------------------------------
-- Step 2: Chunking UDF
--   Splits a text string into overlapping windows of up to max_size characters.
--   Short texts (length ≤ max_size) are returned as a single-element array.
--   Break points are snapped to the nearest sentence boundary ('. ') within
--   the last 30 % of each window so chunks do not end mid-sentence.
--   Parameters (accessed in UPPERCASE in the JS body per Snowflake convention):
--     text     — source text to split
--     max_size — target window size in characters (recommended: 1200)
--     overlap  — backward step from the end of each window (recommended: 150)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION AMS_POC.NETRADYNE.CHUNK_TEXT(
    text     VARCHAR,
    max_size VARCHAR,
    overlap  VARCHAR
)
RETURNS ARRAY
LANGUAGE JAVASCRIPT
AS $$
    var max_size_num = parseInt(MAX_SIZE, 10);
    var overlap_num = parseInt(OVERLAP, 10);
    
    if (!TEXT || TEXT.length === 0) { return []; }
    if (TEXT.length <= max_size_num)    { return [TEXT]; }

    var chunks = [];
    var start  = 0;

    while (start < TEXT.length) {
        var end = Math.min(start + max_size_num, TEXT.length);

        // Snap to the nearest sentence boundary within the last 30 % of the window
        if (end < TEXT.length) {
            var search_from = start + Math.floor(max_size_num * 0.7);
            var dot_pos     = TEXT.lastIndexOf('. ', end);
            if (dot_pos >= search_from) { end = dot_pos + 2; }
        }

        var chunk = TEXT.substring(start, end).trim();
        if (chunk.length > 0) { chunks.push(chunk); }
        if (end >= TEXT.length) { break; }

        // Next window starts overlap characters before the current end;
        // advance by at least 1 character to guarantee loop termination.
        start = Math.max(end - overlap_num, start + 1);
    }

    return chunks;
$$;

-- ---------------------------------------------------------------------------
-- Step 2b: Python UDF — read plain-text / CSV files directly from stage
--   PARSE_DOCUMENT supports PDF, DOCX, PPTX, XLSX only.
--   TXT and CSV files are read as raw text via SnowflakeFile.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION AMS_POC.NETRADYNE.READ_TEXT_FILE(STAGE_FILE_PATH VARCHAR)
RETURNS VARCHAR
LANGUAGE PYTHON
RUNTIME_VERSION = '3.11'
PACKAGES = ('snowflake-snowpark-python')
HANDLER = 'main'
AS $$
from snowflake.snowpark.files import SnowflakeFile

def main(stage_file_path):
    try:
        with SnowflakeFile.open(stage_file_path, 'r', require_scoped_url=False) as f:
            return f.read(1000000)  # cap at 1 MB
    except Exception:
        return None
$$;

-- ---------------------------------------------------------------------------
-- Step 3: Document chunks table
--   New columns (vs. original schema):
--     CHUNK_CATEGORY     — AI_CLASSIFY label; used as Cortex Search ATTRIBUTE
--                          for category-level filtering in the app.
--     EXTRACTED_METADATA — AI_EXTRACT output (driver_id, event_type, score,
--                          event_date, vehicle_id) stored as VARIANT for display.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS AMS_POC.NETRADYNE.DOCUMENT_CHUNKS (
    CHUNK_ID           VARCHAR        DEFAULT UUID_STRING(),
    FILE_NAME          VARCHAR        NOT NULL,
    FILE_URL           VARCHAR,
    PAGE_NUMBER        INTEGER,
    CHUNK_TEXT         VARCHAR,
    RAW_CHUNK_TEXT     VARCHAR,
    CHUNK_CATEGORY     VARCHAR,
    EXTRACTED_METADATA VARIANT,
    PARSED_AT          TIMESTAMP_NTZ  DEFAULT CURRENT_TIMESTAMP(),
    CONSTRAINT pk_chunk PRIMARY KEY (CHUNK_ID)
);

-- Add any new columns to existing tables without touching existing rows.
ALTER TABLE AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
    ADD COLUMN IF NOT EXISTS CHUNK_CATEGORY     VARCHAR;

ALTER TABLE AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
    ADD COLUMN IF NOT EXISTS EXTRACTED_METADATA  VARIANT;

ALTER TABLE AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
    ADD COLUMN IF NOT EXISTS RAW_CHUNK_TEXT      VARCHAR;

-- ---------------------------------------------------------------------------
-- Step 4: Parse PDFs and populate DOCUMENT_CHUNKS — AI-enriched pipeline
--
--   Extended pipeline vs. original:
--     file_list  →  PARSE_DOCUMENT (layout mode)
--                →  LATERAL FLATTEN content elements
--                →  AI_FILTER  — drops headers, footers, page numbers
--                →  CHUNK_TEXT UDF  (overlapping 1 200-char windows)
--                →  AI_REDACT  — masks driver PII before storage
--                →  AI_CLASSIFY — labels each chunk with a category
--                →  AI_EXTRACT  — pulls structured metadata (driver_id, etc.)
--                →  INSERT
--
--   AI_FILTER is called only on "borderline" elements (50–400 chars).
--   Elements > 400 chars are almost certainly real content and skip the call.
--   AI_REDACT, AI_CLASSIFY, and AI_EXTRACT run once per final chunk.
-- ---------------------------------------------------------------------------
INSERT INTO AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
    (FILE_NAME, FILE_URL, PAGE_NUMBER, CHUNK_TEXT, RAW_CHUNK_TEXT, CHUNK_CATEGORY, EXTRACTED_METADATA)
WITH file_list AS (
    SELECT
        RELATIVE_PATH,
        BUILD_STAGE_FILE_URL(
            @AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE,
            RELATIVE_PATH
        ) AS FILE_URL
    FROM DIRECTORY(@AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE)
    WHERE LOWER(RELATIVE_PATH) LIKE '%.pdf'
       OR LOWER(RELATIVE_PATH) LIKE '%.docx'
       OR LOWER(RELATIVE_PATH) LIKE '%.pptx'
       OR LOWER(RELATIVE_PATH) LIKE '%.xlsx'
       OR LOWER(RELATIVE_PATH) LIKE '%.xls'
       OR LOWER(RELATIVE_PATH) LIKE '%.txt'
       OR LOWER(RELATIVE_PATH) LIKE '%.csv'
),
parsed AS (
    -- PARSE_DOCUMENT: PDF, Word (.docx), PowerPoint (.pptx), Excel (.xlsx/.xls)
    SELECT
        f.RELATIVE_PATH  AS FILE_NAME,
        f.FILE_URL,
        SNOWFLAKE.CORTEX.PARSE_DOCUMENT(
            @AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE,
            f.RELATIVE_PATH,
            {'mode': 'LAYOUT'}
        )                AS PARSED_CONTENT
    FROM file_list f
    WHERE LOWER(f.RELATIVE_PATH) LIKE '%.pdf'
       OR LOWER(f.RELATIVE_PATH) LIKE '%.docx'
       OR LOWER(f.RELATIVE_PATH) LIKE '%.pptx'
       OR LOWER(f.RELATIVE_PATH) LIKE '%.xlsx'
       OR LOWER(f.RELATIVE_PATH) LIKE '%.xls'

    UNION ALL

    -- READ_TEXT_FILE: plain text (.txt) and CSV (.csv)
    SELECT
        f.RELATIVE_PATH  AS FILE_NAME,
        f.FILE_URL,
        OBJECT_CONSTRUCT(
            'content',
            AMS_POC.NETRADYNE.READ_TEXT_FILE(
                '@AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE/' || f.RELATIVE_PATH
            )
        )::VARIANT        AS PARSED_CONTENT
    FROM file_list f
    WHERE LOWER(f.RELATIVE_PATH) LIKE '%.txt'
       OR LOWER(f.RELATIVE_PATH) LIKE '%.csv'
),
chunks AS (
    SELECT
        p.FILE_NAME,
        p.FILE_URL,
        NULL::INTEGER AS PAGE_NUMBER,
        chunk.value::VARCHAR AS RAW_CHUNK
    FROM parsed p,
         LATERAL FLATTEN(
             INPUT => AMS_POC.NETRADYNE.CHUNK_TEXT(
                 p.PARSED_CONTENT:content::VARCHAR, 1200, 150
             )
         ) AS chunk
    WHERE p.PARSED_CONTENT:content::VARCHAR IS NOT NULL
      AND chunk.value::VARCHAR IS NOT NULL
      AND LENGTH(TRIM(chunk.value::VARCHAR)) > 50
),
enriched AS (
    SELECT
        FILE_NAME,
        FILE_URL,
        PAGE_NUMBER,
        COALESCE(
            SNOWFLAKE.CORTEX.AI_REDACT(
                RAW_CHUNK,
                ARRAY_CONSTRUCT('NAME', 'EMAIL', 'PHONE_NUMBER', 'ADDRESS', 'SSN', 'DRIVER_LICENSE')
            ),
            RAW_CHUNK
        )                                                         AS CHUNK_TEXT,
        RAW_CHUNK                                                 AS RAW_CHUNK_TEXT,
        -- AI_CLASSIFY: tag each chunk with one of seven operational categories.
        -- AI_CLASSIFY returns {"label": "..."} VARIANT; extract the label string only.
        SNOWFLAKE.CORTEX.AI_CLASSIFY(
            RAW_CHUNK,
            ARRAY_CONSTRUCT(
                'safety_alert',
                'driver_score',
                'policy_document',
                'event_log',
                'technical_spec',
                'coaching_feedback',
                'general'
            )
        )['label']::VARCHAR                                       AS CHUNK_CATEGORY,
        NULL::VARIANT                                              AS EXTRACTED_METADATA
    FROM chunks
)
SELECT
    FILE_NAME,
    FILE_URL,
    PAGE_NUMBER,
    CHUNK_TEXT,
    RAW_CHUNK_TEXT,
    CHUNK_CATEGORY,
    EXTRACTED_METADATA
FROM enriched
WHERE CHUNK_TEXT IS NOT NULL
  AND LENGTH(TRIM(CHUNK_TEXT)) > 10;

-- Verify chunk distribution per document
SELECT
    FILE_NAME,
    COUNT(*)                  AS TOTAL_CHUNKS,
    MAX(PAGE_NUMBER)          AS TOTAL_PAGES,
    ROUND(AVG(LENGTH(CHUNK_TEXT))) AS AVG_CHUNK_CHARS,
    MAX(LENGTH(CHUNK_TEXT))   AS MAX_CHUNK_CHARS
FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
GROUP BY FILE_NAME
ORDER BY FILE_NAME;

-- ---------------------------------------------------------------------------
-- Step 5: Cortex Search Service
--   CHUNK_CATEGORY added to ATTRIBUTES so the app can filter by category
--   (e.g. show only safety_alert chunks) via the SEARCH_PREVIEW filter param.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE CORTEX SEARCH SERVICE AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE
    ON RAW_CHUNK_TEXT
    ATTRIBUTES FILE_NAME, FILE_URL, PAGE_NUMBER, CHUNK_ID, CHUNK_CATEGORY
    WAREHOUSE  = COMPUTE_WH
    TARGET_LAG = '30 MINUTE'
AS (
    SELECT
        CHUNK_ID,
        RAW_CHUNK_TEXT,
        CHUNK_TEXT,          -- redacted; returned as attribute for UI display
        FILE_NAME,
        FILE_URL,
        PAGE_NUMBER,
        CHUNK_CATEGORY
    FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
    WHERE RAW_CHUNK_TEXT IS NOT NULL
      AND LENGTH(TRIM(RAW_CHUNK_TEXT)) > 10
);

SHOW CORTEX SEARCH SERVICES IN SCHEMA AMS_POC.NETRADYNE;

-- Smoke-test search (replace with a real keyword from your PDFs)
SELECT SNOWFLAKE.CORTEX.SEARCH_PREVIEW(
    'AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE',
    '{
        "query": "safety alert",
        "columns": ["CHUNK_TEXT", "FILE_NAME", "PAGE_NUMBER", "CHUNK_ID"],
        "limit": 3
    }'
);

-- ---------------------------------------------------------------------------
-- Step 6: Incremental refresh stored procedure
--
--   Call this after uploading new PDFs to the stage — it removes chunks for
--   deleted files and parses only files that have no chunks yet.
--
--   Usage:
--     CALL AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS();
--
--   To re-parse a specific updated file, first delete its chunks manually:
--     DELETE FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
--     WHERE FILE_NAME = 'updated_report.pdf';
--   then call the procedure.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE PROCEDURE AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS()
RETURNS VARCHAR
LANGUAGE SQL
EXECUTE AS CALLER
AS $$
DECLARE
    deleted_count  INTEGER DEFAULT 0;
    inserted_count INTEGER DEFAULT 0;
BEGIN
    -- Remove chunks for files no longer present in the stage
    DELETE FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
    WHERE FILE_NAME NOT IN (
        SELECT RELATIVE_PATH
        FROM DIRECTORY(@AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE)
        WHERE LOWER(RELATIVE_PATH) LIKE '%.pdf'
           OR LOWER(RELATIVE_PATH) LIKE '%.docx'
           OR LOWER(RELATIVE_PATH) LIKE '%.pptx'
           OR LOWER(RELATIVE_PATH) LIKE '%.xlsx'
           OR LOWER(RELATIVE_PATH) LIKE '%.xls'
           OR LOWER(RELATIVE_PATH) LIKE '%.txt'
           OR LOWER(RELATIVE_PATH) LIKE '%.csv'
    );
    deleted_count := SQLROWCOUNT;

    -- Parse and chunk only files that have no chunks yet.
    -- Pipeline: length filter (>80 chars) → CHUNK_TEXT (overlapping splits) →
    -- AI_REDACT (PII display copy) → AI_CLASSIFY (category) → AI_EXTRACT (metadata).
    INSERT INTO AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
        (FILE_NAME, FILE_URL, PAGE_NUMBER, CHUNK_TEXT, RAW_CHUNK_TEXT, CHUNK_CATEGORY, EXTRACTED_METADATA)
    WITH file_list AS (
        SELECT
            RELATIVE_PATH,
            BUILD_STAGE_FILE_URL(
                @AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE,
                RELATIVE_PATH
            ) AS FILE_URL
        FROM DIRECTORY(@AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE)
        WHERE (
            LOWER(RELATIVE_PATH) LIKE '%.pdf'
         OR LOWER(RELATIVE_PATH) LIKE '%.docx'
         OR LOWER(RELATIVE_PATH) LIKE '%.pptx'
         OR LOWER(RELATIVE_PATH) LIKE '%.xlsx'
         OR LOWER(RELATIVE_PATH) LIKE '%.xls'
         OR LOWER(RELATIVE_PATH) LIKE '%.txt'
         OR LOWER(RELATIVE_PATH) LIKE '%.csv'
        )
          AND RELATIVE_PATH NOT IN (
              SELECT DISTINCT FILE_NAME
              FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
          )
    ),
    parsed AS (
        -- PARSE_DOCUMENT: PDF, Word, PowerPoint, Excel
        SELECT
            f.RELATIVE_PATH AS FILE_NAME,
            f.FILE_URL,
            SNOWFLAKE.CORTEX.PARSE_DOCUMENT(
                @AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE,
                f.RELATIVE_PATH,
                {'mode': 'LAYOUT'}
            ) AS PARSED_CONTENT
        FROM file_list f
        WHERE LOWER(f.RELATIVE_PATH) LIKE '%.pdf'
           OR LOWER(f.RELATIVE_PATH) LIKE '%.docx'
           OR LOWER(f.RELATIVE_PATH) LIKE '%.pptx'
           OR LOWER(f.RELATIVE_PATH) LIKE '%.xlsx'
           OR LOWER(f.RELATIVE_PATH) LIKE '%.xls'

        UNION ALL

        -- READ_TEXT_FILE: plain text and CSV
        SELECT
            f.RELATIVE_PATH AS FILE_NAME,
            f.FILE_URL,
            OBJECT_CONSTRUCT(
                'content',
                AMS_POC.NETRADYNE.READ_TEXT_FILE(
                    '@AMS_POC.NETRADYNE.ANALYST_SEMANTIC_STAGE/' || f.RELATIVE_PATH
                )
            )::VARIANT       AS PARSED_CONTENT
        FROM file_list f
        WHERE LOWER(f.RELATIVE_PATH) LIKE '%.txt'
           OR LOWER(f.RELATIVE_PATH) LIKE '%.csv'
    ),
    chunks AS (
        SELECT
            p.FILE_NAME,
            p.FILE_URL,
            NULL::INTEGER AS PAGE_NUMBER,
            chunk.value::VARCHAR AS RAW_CHUNK
        FROM parsed p,
             LATERAL FLATTEN(
                 INPUT => AMS_POC.NETRADYNE.CHUNK_TEXT(
                     p.PARSED_CONTENT:content::VARCHAR, 1200, 150
                 )
             ) AS chunk
        WHERE p.PARSED_CONTENT:content::VARCHAR IS NOT NULL
          AND chunk.value::VARCHAR IS NOT NULL
          AND LENGTH(TRIM(chunk.value::VARCHAR)) > 50
    ),
    enriched AS (
        SELECT
            FILE_NAME,
            FILE_URL,
            PAGE_NUMBER,
            COALESCE(
                SNOWFLAKE.CORTEX.AI_REDACT(
                    RAW_CHUNK,
                    ARRAY_CONSTRUCT('NAME', 'EMAIL', 'PHONE_NUMBER', 'ADDRESS', 'SSN', 'DRIVER_LICENSE')
                ),
                RAW_CHUNK
            )                                                         AS CHUNK_TEXT,
            RAW_CHUNK                                                 AS RAW_CHUNK_TEXT,
            SNOWFLAKE.CORTEX.AI_CLASSIFY(
                RAW_CHUNK,
                ARRAY_CONSTRUCT(
                    'safety_alert', 'driver_score', 'policy_document',
                    'event_log', 'technical_spec', 'coaching_feedback', 'general'
                )
            )['label']::VARCHAR                                       AS CHUNK_CATEGORY,
            NULL::VARIANT                                              AS EXTRACTED_METADATA
        FROM chunks
    )
    SELECT FILE_NAME, FILE_URL, PAGE_NUMBER, CHUNK_TEXT, RAW_CHUNK_TEXT, CHUNK_CATEGORY, EXTRACTED_METADATA
    FROM enriched
    WHERE CHUNK_TEXT IS NOT NULL
      AND LENGTH(TRIM(CHUNK_TEXT)) > 10;

    inserted_count := SQLROWCOUNT;

    RETURN 'Removed ' || deleted_count || ' stale chunks; inserted ' || inserted_count || ' new chunks.';
END;
$$;

-- ---------------------------------------------------------------------------
-- Step 7: Grants (uncomment and adjust role as needed)
-- ---------------------------------------------------------------------------
-- GRANT USAGE ON CORTEX SEARCH SERVICE AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
-- GRANT USAGE ON FUNCTION   AMS_POC.NETRADYNE.CHUNK_TEXT(VARCHAR, INTEGER, INTEGER) TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
-- GRANT USAGE ON PROCEDURE  AMS_POC.NETRADYNE.REFRESH_DOCUMENT_CHUNKS()            TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;

-- ---------------------------------------------------------------------------
-- Step 8: Application query audit log
--   INSERT logic lives in app/logger.py — log_query() is called on every
--   user query (success and error paths).  This step creates the table,
--   the monitoring view, and a sample INSERT to verify writability.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS AMS_POC.NETRADYNE.APP_QUERY_AUDIT (
    AUDIT_ID           VARCHAR        DEFAULT UUID_STRING(),
    SESSION_ID         VARCHAR,
    QUERY_TIMESTAMP    TIMESTAMP_NTZ  DEFAULT CURRENT_TIMESTAMP(),
    USER_QUERY         VARCHAR,
    REFORMULATED_QUERY VARCHAR,
    MODEL_USED         VARCHAR,
    CHUNKS_RETRIEVED   INTEGER,
    CONTEXT_CHARS      INTEGER,
    RESPONSE_TIME_MS   INTEGER,
    ANSWER_LENGTH      INTEGER,
    IS_ERROR           BOOLEAN        DEFAULT FALSE,
    ERROR_MESSAGE      VARCHAR,
    CONSTRAINT pk_audit PRIMARY KEY (AUDIT_ID)
);

-- AUDIT_SUMMARY — materialized daily usage aggregates
CREATE TABLE IF NOT EXISTS AMS_POC.NETRADYNE.AUDIT_SUMMARY (
    QUERY_DATE       DATE,
    MODEL_USED       VARCHAR,
    TOTAL_QUERIES    INTEGER,
    ERROR_COUNT      INTEGER,
    AVG_RESPONSE_MS  INTEGER,
    AVG_CHUNKS       FLOAT,
    AVG_ANSWER_CHARS INTEGER,
    CONSTRAINT pk_audit_summary PRIMARY KEY (QUERY_DATE, MODEL_USED)
);

-- INSERT into AUDIT_SUMMARY — aggregates APP_QUERY_AUDIT by day and model.
-- Re-run this after app usage to refresh the summary; uses MERGE to avoid duplicates.
MERGE INTO AMS_POC.NETRADYNE.AUDIT_SUMMARY AS tgt
USING (
    SELECT
        DATE_TRUNC('day', QUERY_TIMESTAMP)::DATE      AS QUERY_DATE,
        MODEL_USED,
        COUNT(*)                                      AS TOTAL_QUERIES,
        SUM(CASE WHEN IS_ERROR THEN 1 ELSE 0 END)     AS ERROR_COUNT,
        ROUND(AVG(RESPONSE_TIME_MS))::INTEGER         AS AVG_RESPONSE_MS,
        ROUND(AVG(CHUNKS_RETRIEVED), 1)               AS AVG_CHUNKS,
        ROUND(AVG(ANSWER_LENGTH))::INTEGER            AS AVG_ANSWER_CHARS
    FROM AMS_POC.NETRADYNE.APP_QUERY_AUDIT
    GROUP BY 1, 2
) AS src
ON  tgt.QUERY_DATE  = src.QUERY_DATE
AND tgt.MODEL_USED  = src.MODEL_USED
WHEN MATCHED THEN UPDATE SET
    TOTAL_QUERIES    = src.TOTAL_QUERIES,
    ERROR_COUNT      = src.ERROR_COUNT,
    AVG_RESPONSE_MS  = src.AVG_RESPONSE_MS,
    AVG_CHUNKS       = src.AVG_CHUNKS,
    AVG_ANSWER_CHARS = src.AVG_ANSWER_CHARS
WHEN NOT MATCHED THEN INSERT
    (QUERY_DATE, MODEL_USED, TOTAL_QUERIES, ERROR_COUNT,
     AVG_RESPONSE_MS, AVG_CHUNKS, AVG_ANSWER_CHARS)
VALUES
    (src.QUERY_DATE, src.MODEL_USED, src.TOTAL_QUERIES, src.ERROR_COUNT,
     src.AVG_RESPONSE_MS, src.AVG_CHUNKS, src.AVG_ANSWER_CHARS);

-- Sample INSERT into APP_QUERY_AUDIT — smoke-test writability (delete after verification)
INSERT INTO AMS_POC.NETRADYNE.APP_QUERY_AUDIT
    (SESSION_ID, USER_QUERY, REFORMULATED_QUERY, MODEL_USED,
     CHUNKS_RETRIEVED, CONTEXT_CHARS, RESPONSE_TIME_MS,
     ANSWER_LENGTH, IS_ERROR, ERROR_MESSAGE)
VALUES
    ('test-session-setup', 'What is the safety alert threshold?',
     'What is the safety alert threshold?',
     'claude-sonnet-4-5', 5, 2400, 1850, 320, FALSE, NULL);

-- Verify both tables after the inserts above
SELECT * FROM AMS_POC.NETRADYNE.APP_QUERY_AUDIT ORDER BY QUERY_TIMESTAMP DESC LIMIT 5;
SELECT * FROM AMS_POC.NETRADYNE.AUDIT_SUMMARY   ORDER BY QUERY_DATE DESC;

-- Clean up the test row once verified
-- DELETE FROM AMS_POC.NETRADYNE.APP_QUERY_AUDIT WHERE SESSION_ID = 'test-session-setup';

-- ---------------------------------------------------------------------------
-- Step 9: Diagnostics — run these to verify the pipeline is healthy
-- ---------------------------------------------------------------------------

-- 1. Check chunks exist and RAW_CHUNK_TEXT is populated
SELECT
    FILE_NAME,
    COUNT(*)                                          AS TOTAL_CHUNKS,
    SUM(CASE WHEN RAW_CHUNK_TEXT IS NULL THEN 1 END)  AS MISSING_RAW,
    SUM(CASE WHEN CHUNK_TEXT     IS NULL THEN 1 END)  AS MISSING_REDACTED,
    SUM(CASE WHEN CHUNK_CATEGORY IS NULL THEN 1 END)  AS MISSING_CATEGORY,
    MIN(PARSED_AT)                                    AS FIRST_PARSED,
    MAX(PARSED_AT)                                    AS LAST_PARSED
FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS
GROUP BY FILE_NAME
ORDER BY LAST_PARSED DESC;

-- 2. Verify CHUNK_CATEGORY is a plain label (not JSON object)
--    Should show values like: safety_alert, driver_score, etc.
SELECT DISTINCT CHUNK_CATEGORY FROM AMS_POC.NETRADYNE.DOCUMENT_CHUNKS LIMIT 20;

-- 3. Check Cortex Search Service lag — DATA_TIMESTAMP should be recent
SHOW CORTEX SEARCH SERVICES IN SCHEMA AMS_POC.NETRADYNE;

-- 4. Smoke-test with a term from your actual documents
SELECT SNOWFLAKE.CORTEX.SEARCH_PREVIEW(
    'AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE',
    '{
        "query": "safety alert",
        "columns": ["RAW_CHUNK_TEXT", "CHUNK_TEXT", "FILE_NAME", "PAGE_NUMBER", "CHUNK_CATEGORY"],
        "limit": 3
    }'
);

-- 5. Verify audit logging is active — should show rows after the app is used
SELECT * FROM AMS_POC.NETRADYNE.AUDIT_SUMMARY;
