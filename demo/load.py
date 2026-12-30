"""Run a .sql file on a server: python3 demo/load.py user@host:port/NAMESPACE file.sql"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import schema_sync

try:
    connection = schema_sync.connect(sys.argv[1], "SOURCE")
except schema_sync.Problem as e:
    sys.exit(f"Error: {e}")
cursor = connection.cursor()
with open(sys.argv[2], encoding="utf-8") as f:
    for statement in f.read().split(";\n"):
        if statement.strip():
            cursor.execute(statement)
connection.close()
