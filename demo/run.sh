#!/usr/bin/env bash
# Fill the two demo servers and show the differences: docker compose up -d --build --wait && bash demo/run.sh
set -e
cd "$(dirname "$0")/.."
export IRIS_SOURCE_PASSWORD=SYS IRIS_TARGET_PASSWORD=SYS
source=_SYSTEM@localhost:11972/USER target=_SYSTEM@localhost:11973/USER
python3 demo/load.py "$source" demo/source.sql
python3 demo/load.py "$target" demo/target.sql
python3 schema_sync.py diff "$source" "$target" --schema Shop --sql sync.sql --html report.html || [ $? -eq 1 ]
echo "Written: sync.sql and report.html"
