# Snowflake Privileges Requirements

## Required Grants

The `SNOWFLAKE_INTELLIGENCE_ADMIN` role must have the following privileges to deploy the COTs application:

### Schema Privileges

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

> **Important — Cortex Search Service:** The `GRANT CREATE CORTEX SEARCH SERVICE` privilege is not included in standard Snowflake roles and must be explicitly granted by an **ACCOUNTADMIN**. If this grant is missing, the `--setup` step will warn and skip Cortex Search Service creation; the service must then be created manually in Snowsight.

## How to Apply

1. Connect to your Snowflake account as an **account admin**
2. Run the SQL statements above in Snowsight or your SQL client
3. Verify the grants were applied:

```sql
SHOW GRANTS TO ROLE SNOWFLAKE_INTELLIGENCE_ADMIN;
```

## Post-Setup Verification

After granting privileges, you can proceed with the deployment:

```bash
python deploy.py --all
```
