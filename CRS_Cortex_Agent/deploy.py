"""
deploy.py — CRS Cortex Agent deployment script

The CRS Cortex Agent is a Streamlit-in-Snowflake app that orchestrates two existing
Snowflake services — it does NOT create new infrastructure:
  • Cortex Analyst  → AMS_POC.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW (already deployed)
  • Cortex Search   → AMS_POC.NETRADYNE.DOCUMENT_SEARCH_SERVICE          (already deployed)

Steps performed by this script:
  1. Connect to Snowflake using credentials (env vars or interactive prompts)
  2. Verify the required upstream services exist
  3. Create STREAMLIT_STAGE in AMS_POC.CRS_GOLD if it does not exist
  4. Upload CRS_CORTEX_AGENT_APP.py + environment.yml to the stage
  5. Create or replace the Streamlit app in Snowflake

Usage:
    python deploy.py

Required environment variables (or supply them interactively when prompted):
    SNOWFLAKE_ACCOUNT    — e.g. xy12345.us-east-1
    SNOWFLAKE_USER       — Snowflake username
    SNOWFLAKE_PASSWORD   — Password (or use SNOWFLAKE_PRIVATE_KEY_PATH for key-pair auth)
    SNOWFLAKE_ROLE       — Role with CREATE STAGE / CREATE STREAMLIT privileges
    SNOWFLAKE_WAREHOUSE  — Warehouse to use during deployment

Optional overrides:
    SNOWFLAKE_DATABASE   — default: AMS_POC
    SNOWFLAKE_SCHEMA     — default: CRS_GOLD
"""

import os
import sys
import pathlib
import getpass
import textwrap

# Ensure UTF-8 output on Windows consoles
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import snowflake.connector
except ImportError:
    sys.exit(
        "snowflake-connector-python is required.\n"
        "Install it with:  pip install snowflake-connector-python"
    )

# ── Configuration ──────────────────────────────────────────────────────────────
HERE     = pathlib.Path(__file__).parent
APP_FILE = HERE / "CRS_CORTEX_AGENT_APP.py"
ENV_FILE = HERE / "environment.yml"

DATABASE        = os.environ.get("SNOWFLAKE_DATABASE", "AMS_POC")
SCHEMA          = os.environ.get("SNOWFLAKE_SCHEMA",   "CRS_GOLD")
STREAMLIT_STAGE = "STREAMLIT_STAGE"
APP_NAME        = "CRS_CORTEX_AGENT"
APP_TITLE       = "CRS AI Agent - Unified Driver Risk Intelligence"
WAREHOUSE       = os.environ.get("SNOWFLAKE_WAREHOUSE", "COMPUTE_WH")
ROLE            = os.environ.get("SNOWFLAKE_ROLE",      "SNOWFLAKE_INTELLIGENCE_ADMIN")

# Upstream services the agent depends on
ANALYST_STAGE   = f"{DATABASE}.CRS_GOLD.CRS_CORTEX_ANALYST_SEMANTIC_VIEW"
SEARCH_SERVICE  = f"{DATABASE}.NETRADYNE.DOCUMENT_SEARCH_SERVICE"


# ── Helpers ────────────────────────────────────────────────────────────────────
def _env_or_prompt(var: str, prompt: str, secret: bool = False) -> str:
    val = os.environ.get(var, "").strip()
    if val:
        return val
    val = getpass.getpass(f"  {prompt}: ") if secret else input(f"  {prompt}: ").strip()
    if not val:
        sys.exit(f"Required value '{var}' not provided.")
    return val


def _run(cur, sql: str, desc: str, allow_fail: bool = False) -> bool:
    print(f"  >>  {desc}...", end=" ", flush=True)
    try:
        cur.execute(sql)
        print("done")
        return True
    except snowflake.connector.errors.ProgrammingError as exc:
        if allow_fail:
            print(f"skipped ({exc})")
            return False
        print(f"FAILED\n     {exc}")
        raise


def _upload(cur, local_path: pathlib.Path, stage_path: str) -> None:
    print(f"  >>  Uploading {local_path.name} -> {stage_path}...", end=" ", flush=True)
    cur.execute(
        f"PUT 'file://{local_path.as_posix()}' '{stage_path}' "
        "OVERWRITE = TRUE AUTO_COMPRESS = FALSE"
    )
    print("done")


def _check_service(cur, fqn: str, label: str) -> None:
    """Warn (not fail) if a required upstream service cannot be found."""
    db, schema, name = fqn.split(".")
    try:
        cur.execute(f"SHOW CORTEX SEARCH SERVICES LIKE '{name}' IN SCHEMA {db}.{schema}")
        rows = cur.fetchall()
        if rows:
            print(f"  [OK] {label} found: {fqn}")
        else:
            print(f"  [WARN] {label} not found at {fqn} — deploy it first!")
    except Exception:
        # SHOW may fail if schema doesn't exist yet; treat as warning
        print(f"  [WARN] Could not verify {label} at {fqn}")


def _check_analyst_stage(cur, fqn: str) -> None:
    """Check that the Cortex Analyst semantic model stage exists."""
    db, schema, name = fqn.split(".")
    try:
        cur.execute(f"SHOW STAGES LIKE '{name}' IN SCHEMA {db}.{schema}")
        rows = cur.fetchall()
        if rows:
            print(f"  [OK] Analyst stage found: {fqn}")
        else:
            print(f"  [WARN] Analyst stage not found at {fqn} — deploy CRS_Cortex_Analyst first!")
    except Exception:
        print(f"  [WARN] Could not verify analyst stage at {fqn}")


# ── Main ───────────────────────────────────────────────────────────────────────
def main() -> None:
    print("\n===  CRS Cortex Agent — Deployment  ===\n")

    # Verify local files exist
    for f in (APP_FILE, ENV_FILE):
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
        # ── Context ────────────────────────────────────────────────────────
        cur.execute(f"USE ROLE {ROLE}")
        cur.execute(f"USE WAREHOUSE {WAREHOUSE}")
        cur.execute(f"USE DATABASE {DATABASE}")
        cur.execute(f"USE SCHEMA {SCHEMA}")

        # ── Step 1: Verify upstream dependencies ───────────────────────────
        print("Step 1 - Verifying upstream services")
        _check_analyst_stage(cur, ANALYST_STAGE)
        _check_service(cur, SEARCH_SERVICE, "Cortex Search service")

        # ── Step 2: Streamlit stage ────────────────────────────────────────
        print("\nStep 2 - Streamlit app stage")
        _run(
            cur,
            f"CREATE STAGE IF NOT EXISTS {STREAMLIT_STAGE} "
            "DIRECTORY = (ENABLE = TRUE) "
            "COMMENT = 'Streamlit application files'",
            f"Creating stage {STREAMLIT_STAGE}",
        )
        for artifact in (APP_FILE, ENV_FILE):
            _upload(cur, artifact, f"@{DATABASE}.{SCHEMA}.{STREAMLIT_STAGE}")

        # ── Step 3: Streamlit app ──────────────────────────────────────────
        print("\nStep 3 - Streamlit application")
        streamlit_sql = textwrap.dedent(f"""\
            CREATE OR REPLACE STREAMLIT {DATABASE}.{SCHEMA}.{APP_NAME}
                ROOT_LOCATION = '@{DATABASE}.{SCHEMA}.{STREAMLIT_STAGE}'
                MAIN_FILE     = 'CRS_CORTEX_AGENT_APP.py'
                QUERY_WAREHOUSE = {WAREHOUSE}
                TITLE         = '{APP_TITLE}'
        """)
        _run(cur, streamlit_sql, f"Creating Streamlit app {APP_NAME}")

        # Retrieve app URL
        cur.execute(f"SHOW STREAMLITS LIKE '{APP_NAME}' IN SCHEMA {DATABASE}.{SCHEMA}")
        rows = cur.fetchall()
        url  = None
        if rows:
            col_names = [d[0].lower() for d in cur.description]
            row_dict  = dict(zip(col_names, rows[0]))
            url       = row_dict.get("url_id") or row_dict.get("url")

        print("\n[OK]  Deployment complete!\n")
        if url:
            print(f"   App URL   : {url}")
        print(
            f"   App name  : {DATABASE}.{SCHEMA}.{APP_NAME}\n"
            f"   Stage     : @{DATABASE}.{SCHEMA}.{STREAMLIT_STAGE}\n\n"
            "Open Snowsight → Streamlit → CRS_CORTEX_AGENT to launch the app.\n"
        )

    except Exception as exc:
        print(f"\n[FAILED]  Deployment failed: {exc}")
        sys.exit(1)
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
