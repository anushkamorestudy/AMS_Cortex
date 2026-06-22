#!/usr/bin/env python3
"""
COTS Q&A Deployment Script
-------------------------------
Automates Snowflake infrastructure setup and Streamlit-in-Snowflake app deployment.

Usage:
  python deploy.py --setup               # Run sql/setup.sql (stage, table, search service, audit table)
  python deploy.py --deploy              # Upload app files and create STREAMLIT object
  python deploy.py --validate            # Smoke-test infrastructure health
  python deploy.py --all                 # Run all three steps in sequence
  python deploy.py --env prod --all      # Deploy to the prod environment profile
  python deploy.py --upload --pdf-dir /path/to/pdfs  # Upload PDFs and refresh chunks

Connection credentials are read from .env (copy .env.example -> .env):
  SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD
  Optional overrides: SNOWFLAKE_ROLE, SNOWFLAKE_WAREHOUSE, SNOWFLAKE_DATABASE, SNOWFLAKE_SCHEMA

Logs are written to logs/deploy.log (rotating, 5 MB x 5 files).
"""

import argparse
import logging
import os
import sys
import textwrap
from logging.handlers import RotatingFileHandler
from pathlib import Path

import snowflake.connector
import yaml
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
HERE = Path(__file__).parent
CONFIG_FILE = HERE / "config" / "config.yml"


def load_yaml_config() -> dict:
    if not CONFIG_FILE.exists():
        # _die not yet defined — print directly and exit
        print(f"ERROR: config.yml not found at {CONFIG_FILE}", file=sys.stderr)
        sys.exit(1)
    with open(CONFIG_FILE, "r") as f:
        return yaml.safe_load(f) or {}


YAML_CONFIG = load_yaml_config()

ENVIRONMENTS: dict[str, dict] = {
    "dev": {
        "database":  YAML_CONFIG.get("database",  "AMS_POC"),
        "schema":    YAML_CONFIG.get("schema",    "NETRADYNE"),
        "warehouse": YAML_CONFIG.get("warehouse", "COMPUTE_WH"),
        "role":      YAML_CONFIG.get("role",      "SNOWFLAKE_INTELLIGENCE_ADMIN"),
        "app_name":  YAML_CONFIG.get("app_name",  "COTs"),
        "app_stage": YAML_CONFIG.get("app_stage", "STREAMLIT_STAGE"),
    },
    "prod": {
        "database":  YAML_CONFIG.get("database",  "AMS_POC"),
        "schema":    YAML_CONFIG.get("schema",    "NETRDYNE"),
        "warehouse": YAML_CONFIG.get("warehouse", "COMPUTE_WH_PROD"),
        "role":      YAML_CONFIG.get("role",      "SNOWFLAKE_INTELLIGENCE_ADMIN"),
        "app_name":  YAML_CONFIG.get("app_name",  "COTs-Prod"),
        "app_stage": YAML_CONFIG.get("app_stage", "STREAMLIT_STAGE"),
    },
}

CONFIG = {
    "document_stage":           YAML_CONFIG.get("document_stage",           "ANALYST_SEMANTIC_STAGE"),
    "chunks_table":             YAML_CONFIG.get("chunks_table",             "DOCUMENT_CHUNKS"),
    "chunking_function":        YAML_CONFIG.get("chunking_function",        "CHUNK_TEXT"),
    "search_service":           YAML_CONFIG.get("search_service",           "DOCUMENT_SEARCH_SERVICE"),
    "search_service_target_lag":YAML_CONFIG.get("search_service_target_lag","1 hour"),
    "refresh_procedure":        YAML_CONFIG.get("refresh_procedure",        "REFRESH_DOCUMENT_CHUNKS"),
    "app_title":                YAML_CONFIG.get("app_title",                "Commercial Off-the-Shelf (COTS) Q&A"),
}

# ---------------------------------------------------------------------------
# Logging — console (INFO) + rotating file (DEBUG) under logs/
# ---------------------------------------------------------------------------

def _setup_logging() -> logging.Logger:
    logs_dir = HERE / "logs"
    logs_dir.mkdir(exist_ok=True)

    logger = logging.getLogger("COTs.deploy")
    logger.setLevel(logging.DEBUG)
    if logger.handlers:
        return logger  # guard against reimport

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(message)s"))

    fh = RotatingFileHandler(
        logs_dir / "deploy.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))

    logger.addHandler(ch)
    logger.addHandler(fh)
    return logger


log = _setup_logging()


def _die(msg: str) -> None:
    log.error(msg)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------

def load_config(env: str) -> dict:
    load_dotenv(HERE / ".env", override=False)
    cfg = ENVIRONMENTS[env].copy()

    try:
        cfg["account"] = os.environ["SNOWFLAKE_ACCOUNT"]
        cfg["user"]    = os.environ["SNOWFLAKE_USER"]
    except KeyError as exc:
        _die(f"Required environment variable not set: {exc}")

    cfg["warehouse"] = os.getenv("SNOWFLAKE_WAREHOUSE", cfg["warehouse"])
    cfg["role"]      = os.getenv("SNOWFLAKE_ROLE",      cfg["role"])
    cfg["database"]  = os.getenv("SNOWFLAKE_DATABASE",  cfg["database"])
    cfg["schema"]    = os.getenv("SNOWFLAKE_SCHEMA",     cfg["schema"])

    if key_path := os.getenv("SNOWFLAKE_PRIVATE_KEY_PATH"):
        cfg["auth"]                   = "private_key"
        cfg["private_key_path"]       = key_path
        cfg["private_key_passphrase"] = os.getenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "")
    else:
        if "SNOWFLAKE_PASSWORD" not in os.environ:
            _die("Set SNOWFLAKE_PASSWORD (or SNOWFLAKE_PRIVATE_KEY_PATH for key-pair auth).")
        cfg["auth"]     = "password"
        cfg["password"] = os.environ["SNOWFLAKE_PASSWORD"]

    return cfg


def connect(cfg: dict) -> snowflake.connector.SnowflakeConnection:
    params = dict(
        account=cfg["account"],
        user=cfg["user"],
        warehouse=cfg["warehouse"],
        role=cfg["role"],
        database=cfg["database"],
        schema=cfg["schema"],
    )
    if cfg["auth"] == "private_key":
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives import serialization
        key_bytes = Path(cfg["private_key_path"]).read_bytes()
        passphrase = cfg["private_key_passphrase"].encode() or None
        pk = serialization.load_pem_private_key(key_bytes, password=passphrase, backend=default_backend())
        params["private_key"] = pk.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    else:
        params["password"] = cfg["password"]

    return snowflake.connector.connect(**params)


# ---------------------------------------------------------------------------
# Step 1 — Infrastructure setup
# ---------------------------------------------------------------------------

def _split_sql_statements(sql: str) -> list[str]:
    """Split on semicolons, preserving $$...$$ blocks and -- line comments."""
    statements, current, in_dollar_quote, in_line_comment, i = [], "", False, False, 0
    while i < len(sql):
        ch = sql[i]
        if in_line_comment:
            current += ch
            if ch == "\n":
                in_line_comment = False
            i += 1
        elif not in_dollar_quote and i < len(sql) - 1 and sql[i:i+2] == "--":
            in_line_comment = True
            current += "--"
            i += 2
        elif i < len(sql) - 1 and sql[i:i+2] == "$$":
            in_dollar_quote = not in_dollar_quote
            current += "$$"
            i += 2
        elif ch == ";" and not in_dollar_quote:
            if current.strip():
                statements.append(current)
            current, i = "", i + 1
        else:
            current += ch
            i += 1
    if current.strip():
        statements.append(current)
    return statements


def _strip_line_comments(sql: str) -> str:
    lines = [ln for ln in sql.splitlines() if not ln.lstrip().startswith("--")]
    return "\n".join(lines).strip()


def run_setup(conn: snowflake.connector.SnowflakeConnection, warehouse: str) -> None:
    sql_path = HERE / "sql" / "setup.sql"
    if not sql_path.exists():
        _die(f"sql/setup.sql not found at {sql_path}")

    raw = sql_path.read_text(encoding="utf-8")

    replacements = {
        "'COMPUTE_WH'":          f"'{warehouse}'",
        "AMS_POC":           CONFIG.get("database",          "AMS_POC"),
        "NETRADYNE":            CONFIG.get("schema",            "NETRADYNE"),
        "ANALYST_SEMANTIC_STAGE": CONFIG.get("document_stage",    "ANALYST_SEMANTIC_STAGE"),
        "DOCUMENT_CHUNKS":        CONFIG.get("chunks_table",      "DOCUMENT_CHUNKS"),
        "DOCUMENT_SEARCH_SERVICE":CONFIG.get("search_service",    "DOCUMENT_SEARCH_SERVICE"),
        "REFRESH_DOCUMENT_CHUNKS":CONFIG.get("refresh_procedure", "REFRESH_DOCUMENT_CHUNKS"),
    }
    for old, new in replacements.items():
        raw = raw.replace(old, new)
    # Replace UDF function name only in call positions (followed by `(`) to avoid
    # corrupting column names like RAW_CHUNK_TEXT that contain the function name as a substring.
    func_old = CONFIG.get("chunking_function", "CHUNK_TEXT")
    func_new = CONFIG.get("chunking_function", "CHUNK_TEXT")
    if func_old != func_new:
        raw = raw.replace(func_old + "(", func_new + "(")

    statements = [_strip_line_comments(s) for s in _split_sql_statements(raw)]
    statements = [s for s in statements if s]

    log.info("Running sql/setup.sql (%d statements) ...", len(statements))
    with conn.cursor() as cur:
        for stmt in statements:
            first_line = stmt.splitlines()[0][:80].replace("\n", " ")
            try:
                cur.execute(stmt)
                log.info("  OK   %s", first_line)
                log.debug("       Full statement:\n%s", stmt)
            except snowflake.connector.errors.ProgrammingError as exc:
                upper = stmt.upper().lstrip()
                if any(upper.startswith(kw) for kw in ("SELECT", "SHOW", "SET", "USE")):
                    log.debug("  --   %s  (skipped: %s)", first_line, exc)
                elif "CORTEX SEARCH SERVICE" in upper:
                    log.warning("  [WARN] %s", first_line)
                    log.warning("         Error: %s", exc)
                    log.warning("         Manual fix: create the Cortex Search Service in Snowsight")
                elif upper.startswith("CREATE") and "VIEW" in upper:
                    log.warning("  [WARN] %s", first_line)
                    log.warning("         Skipped: role lacks CREATE VIEW privilege.")
                    log.warning("         Grant it with: GRANT CREATE VIEW ON SCHEMA %s.%s TO ROLE %s",
                                CONFIG.get("database", "AMS_POC"),
                                CONFIG.get("schema", "NETRADYNE"),
                                "SNOWFLAKE_INTELLIGENCE_ADMIN")
                else:
                    log.error("  ERR  %s", first_line)
                    log.error("       %s", exc)
                    raise

    log.info("Infrastructure setup complete.")


# ---------------------------------------------------------------------------
# Step 2 — App deployment
# ---------------------------------------------------------------------------

def deploy_app(conn: snowflake.connector.SnowflakeConnection, cfg: dict) -> None:
    """Upload all .py files from app/ plus environment.yml; create STREAMLIT object."""
    db       = cfg["database"]
    schema   = cfg["schema"]
    wh       = cfg["warehouse"]
    app_name = cfg["app_name"]
    stage    = cfg["app_stage"]
    app_dir  = HERE / "app"
    env_file = app_dir / "environment.yml"

    stage_fqn = f"@{db}.{schema}.{stage}"

    with conn.cursor() as cur:
        log.info("Creating app stage %s ...", stage_fqn)
        cur.execute(f"""
            CREATE STAGE IF NOT EXISTS {db}.{schema}.{stage}
            COMMENT = 'Hosts COTS Q&A Streamlit in Snowflake application files'
        """)

        upload_files = sorted(app_dir.glob("*.py")) + ([env_file] if env_file.exists() else [])
        for upload_path in upload_files:
            if not upload_path.exists():
                log.warning("  SKIP  %s not found.", upload_path.name)
                continue
            log.info("Uploading %s ...", upload_path.name)
            file_path_escaped = str(upload_path).replace("\\", "\\\\")
            rows = cur.execute(
                f"PUT 'file://{file_path_escaped}' {stage_fqn}/ "
                f"AUTO_COMPRESS=FALSE OVERWRITE=TRUE"
            ).fetchall()
            for row in rows:
                status = row[6] if len(row) > 6 else "?"
                log.info("  %s -> %s  [%s]", row[0], row[1], status)
                log.debug("  PUT row: %s", row)

        log.info("Creating STREAMLIT %s.%s.%s ...", db, schema, app_name)
        cur.execute(f"""
            CREATE OR REPLACE STREAMLIT {db}.{schema}.{app_name}
              ROOT_LOCATION = '{stage_fqn}'
              MAIN_FILE     = '/CRS_app.py'
              QUERY_WAREHOUSE = {wh}
              TITLE         = '{CONFIG["app_title"]}'
        """)

        cur.execute(f"SHOW STREAMLITS LIKE '{app_name}' IN SCHEMA {db}.{schema}")
        rows = cur.fetchall()
        if rows:
            url_col = rows[0][8] if len(rows[0]) > 8 else "(run SHOW STREAMLITS to get URL)"
            log.info("  Streamlit URL: %s", url_col)

    log.info("App deployed as %s.%s.%s", db, schema, app_name)


# ---------------------------------------------------------------------------
# Step 2b — PDF upload
# ---------------------------------------------------------------------------

def upload_pdfs(conn: snowflake.connector.SnowflakeConnection, cfg: dict, pdf_dir: Path) -> None:
    db    = cfg["database"]
    schema = cfg["schema"]
    stage  = CONFIG["document_stage"]

    pdfs = list(pdf_dir.glob("*.pdf")) + list(pdf_dir.glob("*.PDF"))
    if not pdfs:
        _die(f"No PDF files found in {pdf_dir}")

    stage_fqn = f"@{db}.{schema}.{stage}"
    log.info("Uploading %d PDF(s) to %s ...", len(pdfs), stage_fqn)

    with conn.cursor() as cur:
        cur.execute(f"CREATE STAGE IF NOT EXISTS {db}.{schema}.{stage}")
        for pdf in pdfs:
            file_path_escaped = str(pdf).replace("\\", "\\\\")
            rows = cur.execute(
                f"PUT 'file://{file_path_escaped}' {stage_fqn}/ "
                f"AUTO_COMPRESS=FALSE OVERWRITE=TRUE"
            ).fetchall()
            for row in rows:
                status = row[6] if len(row) > 6 else "?"
                log.info("  %s -> %s  [%s]", row[0], row[1], status)

        log.info("Refreshing stage directory ...")
        cur.execute(f"ALTER STAGE {db}.{schema}.{stage} REFRESH")
        log.debug("  Stage refresh OK")

        log.info("Refreshing document chunks ...")
        try:
            cur.execute(f"CALL {db}.{schema}.{CONFIG['refresh_procedure']}()")
            result = cur.fetchone()
            log.info("  %s", result[0] if result else "Done.")
        except snowflake.connector.errors.ProgrammingError as exc:
            log.warning("  Chunk refresh failed: %s", exc)
            log.warning("  Run --setup first if the procedure does not exist yet.")

    log.info("PDF upload complete.")


# ---------------------------------------------------------------------------
# Step 3 — Validation
# ---------------------------------------------------------------------------

def validate(conn: snowflake.connector.SnowflakeConnection, cfg: dict) -> None:
    db             = cfg["database"]
    schema         = cfg["schema"]
    chunks_table   = CONFIG["chunks_table"]
    search_service = CONFIG["search_service"]
    ok             = True

    log.info("Validating deployment ...")
    with conn.cursor() as cur:
        # Chunk table
        cur.execute(f"SELECT COUNT(*) FROM {db}.{schema}.{chunks_table}")
        chunk_count = cur.fetchone()[0]
        if chunk_count > 0:
            log.info("  [OK]   %s rows: %s", chunks_table, f"{chunk_count:,}")
        else:
            log.warning("  [WARN] %s rows: 0 — upload PDFs and re-run --setup", chunks_table)
            ok = False

        # Audit table
        cur.execute(f"SHOW TABLES LIKE 'APP_QUERY_AUDIT' IN SCHEMA {db}.{schema}")
        found = bool(cur.fetchall())
        if found:
            log.info("  [OK]   APP_QUERY_AUDIT")
        else:
            log.warning("  [MISS] APP_QUERY_AUDIT — run --setup to create audit table")
            ok = False

        # Cortex Search service
        cur.execute(f"SHOW CORTEX SEARCH SERVICES LIKE '{search_service}' IN SCHEMA {db}.{schema}")
        found = bool(cur.fetchall())
        if found:
            log.info("  [OK]   CORTEX SEARCH SERVICE %s", search_service)
        else:
            log.warning("  [MISS] CORTEX SEARCH SERVICE %s", search_service)
            ok = False

        # Streamlit app
        cur.execute(f"SHOW STREAMLITS LIKE '{cfg['app_name']}' IN SCHEMA {db}.{schema}")
        found = bool(cur.fetchall())
        if found:
            log.info("  [OK]   STREAMLIT %s", cfg["app_name"])
        else:
            log.warning("  [MISS] STREAMLIT %s", cfg["app_name"])
            ok = False

    if ok:
        log.info("All checks passed.")
    else:
        log.warning("One or more checks failed - see above.")
        sys.exit(1)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deploy the COTS Q&A app to Snowflake.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""
            Examples:
              python deploy.py --all                        # Full setup + deploy + validate
              python deploy.py --setup                      # Infrastructure only
              python deploy.py --deploy                     # App upload + STREAMLIT object
              python deploy.py --validate                   # Health-check existing deployment
              python deploy.py --env prod --all             # Deploy to the prod environment
              python deploy.py --upload --pdf-dir ./docs    # Upload PDFs and rebuild index
        """),
    )
    parser.add_argument("--env",      default="dev", choices=list(ENVIRONMENTS),
                        help="Target environment profile (default: dev)")
    parser.add_argument("--setup",    action="store_true", help="Run sql/setup.sql")
    parser.add_argument("--deploy",   action="store_true", help="Upload app and create STREAMLIT")
    parser.add_argument("--validate", action="store_true", help="Validate deployment health")
    parser.add_argument("--all",      action="store_true", help="Equivalent to --setup --deploy --validate")
    parser.add_argument("--upload",   action="store_true", help="Upload PDFs to the document stage")
    parser.add_argument("--pdf-dir",  default=".", metavar="DIR",
                        help="Directory containing PDFs to upload (default: current dir)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if not any([args.setup, args.deploy, args.validate, args.all, args.upload]):
        _die("Specify at least one action: --setup, --deploy, --validate, --upload, or --all")

    if args.all:
        args.setup = args.deploy = args.validate = True

    cfg = load_config(args.env)

    log.info("Connecting to %s as %s (env=%s) ...", cfg["account"], cfg["user"], args.env)
    conn = connect(cfg)
    log.info("Connected.")

    try:
        if args.upload:
            upload_pdfs(conn, cfg, Path(args.pdf_dir).resolve())
        if args.setup:
            run_setup(conn, cfg["warehouse"])
        if args.deploy:
            deploy_app(conn, cfg)
        if args.validate:
            validate(conn, cfg)
    finally:
        conn.close()
        log.debug("Connection closed.")

    log.info("Done.")


if __name__ == "__main__":
    main()
