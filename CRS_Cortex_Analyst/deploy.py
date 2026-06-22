"""
deploy.py — CRS Cortex Analyst deployment script

Steps performed:
  1. Connect to Snowflake using credentials (env vars or prompts)
  2. Create CRS_CORTEX_ANALYST_SEMANTIC_VIEW stage if it does not exist
  3. Upload CRS_CORTEX_ANALYST_SEMANTIC_VIEW.yml to the stage
  4. Create STREAMLIT_STAGE if it does not exist
  5. Upload CRS_CORTEX_ANALYST_APP.py + environment.yml to the Streamlit stage
  6. Create or replace the Streamlit app in Snowflake

Usage:
    python deploy.py

Required environment variables (or set them interactively):
    SNOWFLAKE_ACCOUNT   — e.g. xy12345.us-east-1
    SNOWFLAKE_USER      — Snowflake username
    SNOWFLAKE_PASSWORD  — Password (or use SNOWFLAKE_PRIVATE_KEY_PATH for key-pair)
    SNOWFLAKE_ROLE      — Role with CREATE STAGE / CREATE STREAMLIT privileges
    SNOWFLAKE_WAREHOUSE — Warehouse to use during deployment

Optional overrides:
    SNOWFLAKE_DATABASE  — default: AMS_GOLD
    SNOWFLAKE_SCHEMA    — default: GOLD
"""

import os
import sys
import pathlib
import getpass
import textwrap

try:
    import snowflake.connector
except ImportError:
    sys.exit(
        "snowflake-connector-python is required.\n"
        "Install it with:  pip install snowflake-connector-python"
    )

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
HERE      = pathlib.Path(__file__).parent
YAML_FILE = HERE / "CRS_CORTEX_ANALYST_SEMANTIC_VIEW.yml"
APP_FILE  = HERE / "CRS_CORTEX_ANALYST_APP.py"
ENV_FILE  = HERE / "environment.yml"

DATABASE         = os.environ.get("SNOWFLAKE_DATABASE", "AMS_GOLD")
SCHEMA           = os.environ.get("SNOWFLAKE_SCHEMA",   "GOLD")
ANALYST_STAGE    = "CRS_CORTEX_ANALYST_SEMANTIC_VIEW"
STREAMLIT_STAGE  = "STREAMLIT_STAGE"
APP_NAME         = "CRS_CORTEX_ANALYST"
APP_TITLE        = "CRS Driver Risk Intelligence"
WAREHOUSE        = os.environ.get("SNOWFLAKE_WAREHOUSE", "COMPUTE_WH")
ROLE             = os.environ.get("SNOWFLAKE_ROLE",      "SNOWFLAKE_INTELLIGENCE_ADMIN")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _env_or_prompt(var: str, prompt: str, secret: bool = False) -> str:
    val = os.environ.get(var, "").strip()
    if val:
        return val
    if secret:
        val = getpass.getpass(f"  {prompt}: ")
    else:
        val = input(f"  {prompt}: ").strip()
    if not val:
        sys.exit(f"Required value '{var}' not provided.")
    return val


def _run(cur, sql: str, desc: str) -> None:
    print(f"  >>  {desc}...", end=" ", flush=True)
    try:
        cur.execute(sql)
        print("done")
    except snowflake.connector.errors.ProgrammingError as exc:
        print(f"FAILED\n     {exc}")
        raise


def _upload(cur, local_path: pathlib.Path, stage_path: str, desc: str) -> None:
    print(f"  >>  Uploading {local_path.name} -> {stage_path}...", end=" ", flush=True)
    cur.execute(f"PUT 'file://{local_path.as_posix()}' '{stage_path}' OVERWRITE = TRUE AUTO_COMPRESS = FALSE")
    print("done")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    print("\n===  CRS Cortex Analyst - Deployment  ===\n")

    # Verify local files exist
    for f in (YAML_FILE, APP_FILE, ENV_FILE):
        if not f.exists():
            sys.exit(f"Required file not found: {f}")

    # Gather credentials
    print("Snowflake connection details:")
    account  = _env_or_prompt("SNOWFLAKE_ACCOUNT",  "Account (e.g. xy12345.us-east-1)")
    user     = _env_or_prompt("SNOWFLAKE_USER",     "Username")
    password = _env_or_prompt("SNOWFLAKE_PASSWORD", "Password", secret=True)

    print(f"\nConnecting to {account} as {user}...", end=" ", flush=True)
    try:
        conn = snowflake.connector.connect(
            account   = account,
            user      = user,
            password  = password,
            warehouse = WAREHOUSE,
            database  = DATABASE,
            schema    = SCHEMA,
            role      = ROLE,
        )
        print("connected\n")
    except Exception as exc:
        sys.exit(f"Connection failed: {exc}")

    cur = conn.cursor()

    try:
        # ── Context ──────────────────────────────────────────────────────────
        cur.execute(f"USE ROLE {ROLE}")
        cur.execute(f"USE WAREHOUSE {WAREHOUSE}")
        cur.execute(f"USE DATABASE {DATABASE}")
        cur.execute(f"USE SCHEMA {SCHEMA}")

        print("Step 1 - Analyst semantic model stage")
        _run(cur,
             f"CREATE STAGE IF NOT EXISTS {ANALYST_STAGE} "
             "DIRECTORY = (ENABLE = TRUE) "
             "COMMENT = 'Cortex Analyst semantic model files'",
             f"Creating stage {ANALYST_STAGE}")
        _upload(cur, YAML_FILE,
                f"@{DATABASE}.{SCHEMA}.{ANALYST_STAGE}",
                "Uploading semantic model YAML")

        print("\nStep 2 - Streamlit app stage")
        _run(cur,
             f"CREATE STAGE IF NOT EXISTS {STREAMLIT_STAGE} "
             "DIRECTORY = (ENABLE = TRUE) "
             "COMMENT = 'Streamlit application files'",
             f"Creating stage {STREAMLIT_STAGE}")
        for artifact in (APP_FILE, ENV_FILE):
            _upload(cur, artifact,
                    f"@{DATABASE}.{SCHEMA}.{STREAMLIT_STAGE}",
                    f"Uploading {artifact.name}")

        print("\nStep 3 - Streamlit application")
        streamlit_sql = textwrap.dedent(f"""\
            CREATE OR REPLACE STREAMLIT {DATABASE}.{SCHEMA}.{APP_NAME}
                ROOT_LOCATION = '@{DATABASE}.{SCHEMA}.{STREAMLIT_STAGE}'
                MAIN_FILE     = 'CRS_CORTEX_ANALYST_APP.py'
                QUERY_WAREHOUSE = {WAREHOUSE}
                TITLE         = '{APP_TITLE}'
        """)
        _run(cur, streamlit_sql, f"Creating Streamlit app {APP_NAME}")

        # Retrieve the app URL
        cur.execute(f"SHOW STREAMLITS LIKE '{APP_NAME}' IN SCHEMA {DATABASE}.{SCHEMA}")
        rows = cur.fetchall()
        url  = None
        if rows:
            col_names = [d[0].lower() for d in cur.description]
            row_dict  = dict(zip(col_names, rows[0]))
            url       = row_dict.get("url_id") or row_dict.get("url")

        print("\n[OK]  Deployment complete!\n")
        if url:
            print(f"   App URL : {url}")
        print(
            f"   App name: {DATABASE}.{SCHEMA}.{APP_NAME}\n"
            f"   Stage   : @{DATABASE}.{SCHEMA}.{ANALYST_STAGE}/CRS_CORTEX_ANALYST_SEMANTIC_VIEW.yml\n"
        )
        print("Open Snowsight -> Streamlit -> CRS_CORTEX_ANALYST to launch the app.\n")

    except Exception as exc:
        print(f"\n[FAILED]  Deployment failed: {exc}")
        sys.exit(1)
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
