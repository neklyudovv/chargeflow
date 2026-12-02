#!/bin/sh
set -eu

clickhouse-client \
  --user "$CLICKHOUSE_USER" \
  --password "$CLICKHOUSE_PASSWORD" \
  --param_read_username "$CLICKHOUSE_READ_USERNAME" \
  --param_read_password "$CLICKHOUSE_READ_PASSWORD" \
  --query "CREATE USER IF NOT EXISTS {read_username:Identifier} IDENTIFIED WITH sha256_password BY {read_password:String}"

clickhouse-client \
  --user "$CLICKHOUSE_USER" \
  --password "$CLICKHOUSE_PASSWORD" \
  --param_read_username "$CLICKHOUSE_READ_USERNAME" \
  --query "CREATE SETTINGS PROFILE IF NOT EXISTS analytics_readonly SETTINGS readonly = 1, max_execution_time = 10, max_rows_to_read = 10000000, max_result_rows = 100000 TO {read_username:Identifier}"

clickhouse-client \
  --user "$CLICKHOUSE_USER" \
  --password "$CLICKHOUSE_PASSWORD" \
  --param_database "$CLICKHOUSE_DB" \
  --param_read_username "$CLICKHOUSE_READ_USERNAME" \
  --query "GRANT SELECT ON {database:Identifier}.* TO {read_username:Identifier}"
