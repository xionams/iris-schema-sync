"""Tests against the two demo servers. They make and drop the schema SyncTest there.

docker compose up -d --build --wait && python3 tests/test_live.py
"""
import contextlib
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import schema_sync as s

SOURCE = os.environ.get("SYNC_TEST_SOURCE", "_SYSTEM@localhost:11972/USER")
TARGET = os.environ.get("SYNC_TEST_TARGET", "_SYSTEM@localhost:11973/USER")
os.environ.setdefault("IRIS_SOURCE_PASSWORD", "SYS")
os.environ.setdefault("IRIS_TARGET_PASSWORD", "SYS")
DROP = ["DROP VIEW SyncTest.V2", "DROP VIEW SyncTest.V1", "DROP TABLE SyncTest.Kid CASCADE", "DROP TABLE SyncTest.Main CASCADE",
        "DROP TABLE SyncTest.Col", "DROP TABLE SyncTest.Gone"]
ALL_TYPES = """CREATE TABLE SyncTest.Main (Id INTEGER NOT NULL, Name VARCHAR(50) DEFAULT 'x''y' NOT NULL,
 Quoted VARCHAR(50) DEFAULT OBJECTSCRIPT '"a ""b"" c"', Amt NUMERIC(10,2) DEFAULT -5.5,
 Dt DATE DEFAULT CURRENT_DATE, Ts TIMESTAMP, Ts2 TIMESTAMP2, Px POSIXTIME, D DOUBLE, B BIT, Big BIGINT, S SMALLINT, Ty TINYINT, Tm TIME,
 L LONGVARCHAR, LB LONGVARBINARY, VB VARBINARY(20), "Order" INTEGER, "My Col" INTEGER, Ex VARCHAR(30) COLLATE EXACT, G UNIQUEIDENTIFIER,
 V VECTOR(DOUBLE,3), M MONEY, Ai INTEGER AUTO_INCREMENT, Rv ROWVERSION, CONSTRAINT PKM PRIMARY KEY (Id), CONSTRAINT UQ UNIQUE (Name, Amt))"""
REST = ["CREATE TABLE SyncTest.Kid (Kid IDENTITY, MainId INTEGER, CONSTRAINT FKM FOREIGN KEY (MainId) REFERENCES SyncTest.Main (Id)"
        " ON DELETE CASCADE ON UPDATE SET NULL)",
        "CREATE TABLE SyncTest.Col (A INTEGER, B VARCHAR(9)) WITH STORAGETYPE = COLUMNAR",
        "CREATE BITMAP INDEX IxB ON SyncTest.Main (B)", "CREATE INDEX IxD ON SyncTest.Main (Ts) WITH DATA (D)",
        "CREATE BITSLICE INDEX IxS ON SyncTest.Main (S)", "CREATE COLUMNAR INDEX IxC ON SyncTest.Main (Amt)",
        'CREATE UNIQUE INDEX IxO ON SyncTest.Main ("Order", "My Col")',
        "CREATE VIEW SyncTest.V2 AS SELECT Id, \"Order\" FROM SyncTest.Main WHERE Name <> 'a  (b' WITH CHECK OPTION",
        'CREATE VIEW SyncTest.V1 ("A B", C) AS SELECT Id, "Order" FROM SyncTest.V2']


def execute(address, role, *statements, ignore=False):
    connection = s.connect(address, role)
    cursor, out = connection.cursor(), []
    for text in statements:
        try:
            cursor.execute(text)
            out = cursor.fetchall() if text.startswith("SELECT") else []
        except Exception:
            if not ignore:
                raise
    connection.close()
    return [tuple(r) for r in out]


def run(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = s.main([*args, "--schema", "SyncTest"])
    return code, out.getvalue()


class Live(unittest.TestCase):
    def setUp(self):
        for address, role in ((SOURCE, "SOURCE"), (TARGET, "TARGET")):
            execute(address, role, *DROP, ignore=True)
        execute(SOURCE, "SOURCE", ALL_TYPES, *REST)

    tearDownClass = classmethod(lambda cls: [execute(a, r, *DROP, ignore=True) for a, r in ((SOURCE, "SOURCE"), (TARGET, "TARGET"))])

    def test_empty_target_becomes_equal(self):
        code, text = run("apply", SOURCE, TARGET, "--yes")
        self.assertEqual(code, 0, text)
        self.assertEqual(run("diff", SOURCE, TARGET)[0], 0)

    def test_existing_data_survives_and_repeats_are_quiet(self):
        execute(TARGET, "TARGET", "CREATE TABLE SyncTest.Main (Id INTEGER NOT NULL, Name VARCHAR(20), Amt NUMERIC(8,2), S BIGINT, Old INTEGER,"
                " CONSTRAINT PKM PRIMARY KEY (Id))", "CREATE INDEX IxB ON SyncTest.Main (S)", "CREATE TABLE SyncTest.Gone (X INTEGER)",
                "INSERT INTO SyncTest.Main (Id, Name, Amt, S, Old) VALUES (1, 'Dana', 12.34, 70000, 9)", "INSERT INTO SyncTest.Gone VALUES (1)")
        read = "SELECT Id, Name, Amt, S FROM SyncTest.Main"
        before = execute(TARGET, "TARGET", read)
        code, text = run("diff", SOURCE, TARGET)
        self.assertEqual((code, execute(TARGET, "TARGET", read)), (1, before))
        code, text = run("apply", SOURCE, TARGET, "--yes")
        self.assertEqual(code, 1, text)  # the drops and the narrower column are held back
        self.assertEqual(execute(TARGET, "TARGET", read), before)
        self.assertEqual(execute(TARGET, "TARGET", "SELECT Old FROM SyncTest.Main"), [(9,)])
        self.assertEqual(execute(TARGET, "TARGET", "SELECT X FROM SyncTest.Gone"), [(1,)])
        self.assertIn("0 statements ready", run("diff", SOURCE, TARGET)[1])
        code, text = run("apply", SOURCE, TARGET, "--yes", "--allow-drop", "--allow-risky")
        self.assertEqual(code, 2, text)  # 70000 is no SMALLINT, so nothing may be sent at all
        self.assertIn("nothing was changed", text)
        self.assertEqual(execute(TARGET, "TARGET", "SELECT Old FROM SyncTest.Main"), [(9,)])
        self.assertEqual(execute(TARGET, "TARGET", read), before)
        execute(TARGET, "TARGET", "UPDATE SyncTest.Main SET S = 7")
        code, text = run("apply", SOURCE, TARGET, "--yes", "--allow-drop", "--allow-risky")
        self.assertEqual(code, 0, text)

    def test_the_check_agrees_with_iris(self):
        """Every pair of types: what the check lets through IRIS accepts. Values sit on and next to each limit."""
        types = {"SMALLINT": "32767, 32768, -32768, -32769", "INTEGER": "2147483647, 2147483648, 1.5", "NUMERIC(6,2)": "9999.99, 10000, 1.234",
                 "BIGINT": "9007199254740991, 5", "DOUBLE": "1.5, 1E10", "VARCHAR(5)": "'abcde', 'abcdef', '12', ''", "DATE": "", "BIT": "1"}
        n = accepted = 0
        execute(SOURCE, "SOURCE", *DROP, ignore=True)
        for new in types:
            for old, values in types.items():
                for value in [v.strip() for v in values.split(",") if v.strip()] if old != new else []:
                    n += 1
                    t = f"SyncTest.P{n}"
                    try:
                        execute(TARGET, "TARGET", f"CREATE TABLE {t} (C {old.replace('(5)', '(9)')})", f"INSERT INTO {t} VALUES ({value})")
                    except Exception:  # the value does not even fit the old type
                        execute(TARGET, "TARGET", f"DROP TABLE {t}", ignore=True)
                        continue
                    execute(SOURCE, "SOURCE", f"CREATE TABLE {t} (C {new})")
                    code, text = run("apply", SOURCE, TARGET, "--yes", "--allow-risky")
                    accepted += code == 0
                    self.assertTrue(code == 0 or "nothing was changed" in text, f"{old} {value} -> {new}: {text}")
                    for a, r in ((SOURCE, "SOURCE"), (TARGET, "TARGET")):
                        execute(a, r, f"DROP TABLE {t}")
        self.assertGreater(accepted, 20)
        self.assertGreater(n, accepted)

    def test_apply_asks_first(self):
        code, text = run("apply", SOURCE, TARGET)
        self.assertEqual(code, 2 if not sys.stdin.isatty() else 1, text)
        self.assertEqual(execute(TARGET, "TARGET", "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = 'SyncTest'"), [(0,)])


if __name__ == "__main__":
    unittest.main()
