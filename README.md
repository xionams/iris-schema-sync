# IRIS Schema Sync

**TL;DR** Two InterSystems IRIS servers should have the same tables, and they don't. IRIS Schema Sync compares their SQL schemas, writes the SQL script that brings the target in line with the source, and runs it only when you say so. You install nothing on the servers.

Implements the idea [Automated Schema Comparison and Synchronization](https://ideas.intersystems.com/ideas/DPI-I-599).

![Report](docs/report.png)

## Install

Needs Python 3.9 or later.

```bash
pip install git+https://github.com/xionams/iris-schema-sync.git
```

## Use

See what differs. This never changes anything:

```bash
iris-schema-sync diff admin@prod1:1972/APP admin@prod2:1972/APP --sql sync.sql --html report.html
```

Bring the second server in line with the first. It shows the plan and asks before it runs:

```bash
iris-schema-sync apply admin@prod1:1972/APP admin@prod2:1972/APP
```

No connection between the two servers? Save one side to a file and compare against the file:

```bash
iris-schema-sync snapshot admin@prod1:1972/APP -o prod1.json
iris-schema-sync diff prod1.json admin@prod2:1972/APP
```

Passwords come from `IRIS_SOURCE_PASSWORD` and `IRIS_TARGET_PASSWORD`, or you are asked for them. They are never saved.

`--schema Shop` limits the work to one SQL schema, and you can repeat it. Without it, all schemas are compared except those of IRIS itself (`%...`, `Ens...`, `HS...`).

`diff` exits with 0 when nothing differs, 1 when something does and 2 on an error, so a nightly job can watch for drift.

## What is safe

| Change | Runs |
| --- | --- |
| New table, column, index, foreign key or view. Wider type, default, NOT NULL. Changed index, foreign key or view | always |
| Type change that existing values may not fit | with `--allow-risky` |
| Drop of anything that is only in the target | with `--allow-drop` |
| Table or view that comes from a class | never |

- What is held back stays in the script as a comment, so you see all of it.
- Before `apply` sends the first statement, it checks that existing values fit every changed type. If one does not, nothing runs.
- `apply` stops at the first error. Run it again to continue: it compares first.
- After the run it compares again and shows what is left.

IRIS refuses `ALTER TABLE` on a table that comes from an ObjectScript class. The tool shows how it differs and which class to deploy. It does not copy the class: each server keeps its own storage definition for the data it already has.

## Permissions

`diff` and `snapshot` work with a read-only user. It needs `SELECT` on the schemas to compare, and on six dictionary tables:

```sql
GRANT SELECT ON SCHEMA Shop TO reader;
GRANT SELECT ON %Dictionary.CompiledClass, %Dictionary.CompiledProperty, %Dictionary.PropertyDefinition,
    %Dictionary.CompiledIndex, %Dictionary.CompiledForeignKey, %Dictionary.CompiledParameter TO reader;
```

It also needs Read on the resource of every database that has classes mapped into the namespace. When IPM is installed that is usually `%DB_%DEFAULT`, and without it you see a `<PROTECT>` error.

`apply` also needs the SQL privileges for the changes themselves, such as `%ALTER_TABLE`, and Use on the resource `%Native_ClassExecution`.

If the user may not see a table, the tool stops and says so. It does not report the table as missing.

## Try the demo

Needs Docker, about 4 GB of disk and the Python driver (`pip install intersystems-irispython`). It starts two servers with different schemas:

```bash
git clone https://github.com/xionams/iris-schema-sync.git
cd iris-schema-sync
docker compose up -d --build --wait
bash demo/run.sh
```

Open `report.html`. Then bring the target in line, and compare again:

```bash
export IRIS_SOURCE_PASSWORD=SYS IRIS_TARGET_PASSWORD=SYS
python3 schema_sync.py apply _SYSTEM@localhost:11972/USER _SYSTEM@localhost:11973/USER --schema Shop
```

`docker compose down` removes both servers.

## Why not INFORMATION_SCHEMA alone

It hides differences. `VARCHAR(30)` looks the same with and without `COLLATE EXACT`, a bitmap index looks like any other index, and `%TimeStamp` and `%PosixTime` are both `timestamp`. This tool reads the class dictionary too, so it sees them and writes them exactly.

## Limits

- Compared: tables, columns, types, defaults, NOT NULL, primary keys, indexes, foreign keys and views. Not compared: data, column order, triggers, procedures, privileges and descriptions.
- A renamed column looks like one column to drop and one to add.
- Computed columns, sharded or partitioned tables, and indexes with a condition or a special type are reported, not written.
- IRIS cannot roll back a series of `ALTER TABLE` statements. Take a backup first.
- Before a table changes, its cached queries are purged. The change makes them stale anyway.
- Tested on IRIS Community 2026.1 and 2026.3.

## Tests

```bash
python3 tests/test_offline.py
python3 tests/test_live.py   # needs the two demo servers
```

Developed with the help of an AI assistant.
