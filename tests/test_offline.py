"""Tests that need no server: python3 tests/test_offline.py"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import schema_sync as s


def column(name, type="%Library.String", params=None, required=False, default="", special=""):
    params = {"MAXLEN": "50"} if params is None and type == "%Library.String" else params or {}
    return {"name": name, "type": type, "params": params, "required": required, "default": default, "special": special}


def index(*columns, **more):
    return dict({"columns": list(columns), "type": "index", "unique": False, "primary": False, "idkey": False, "data": [],
                 "condition": "", "typeclass": "", "plain": True}, **more)


def table(*columns, **more):
    return dict({"class": "A.T", "ddl": True, "columns": list(columns), "indexes": {}, "foreign": {}, "storage": "row",
                 "sharded": False, "partitioned": False}, **more)


def view(text, **more):
    return dict({"class": "A.V", "ddl": True, "definition": text, "check": "NONE"}, **more)


def schema(tables=None, views=None):
    return {"format": s.FORMAT, "name": "x", "version": "", "schemas": [], "tables": tables or {}, "views": views or {}}


def number(precision, scale):
    top = "9" * (precision - scale) + ("." + "9" * scale if scale else "")
    return {"MAXVAL": top, "MINVAL": "-" + top, "SCALE": str(scale)}


class Compare(unittest.TestCase):
    def changes(self, a, b):
        return s.compare(schema({"A.T": a} if a else {}), schema({"A.T": b} if b else {}))

    def test_same_is_no_change_and_case_does_not_matter(self):
        one, two = table(column("Id"), indexes={"IX": index("Id")}), table(column("ID"), indexes={"ix": index("ID")})
        self.assertEqual(s.compare(schema({"A.T": one}), schema({"a.t": two})), [])

    def test_drops_never_run_by_default(self):
        extra = table(column("Id"), column("Old"), indexes={"IX": index("Id")})
        for c in self.changes(table(column("Id")), extra) + self.changes(None, extra):
            self.assertEqual(c["level"], s.DROP)
            self.assertFalse(s.runs(c, set()))
            self.assertFalse(s.runs(c, {s.RISKY}))

    def test_only_wider_types_are_safe(self):
        text = "%Library.String"
        cases = [(text, {"MAXLEN": "50"}, text, {"MAXLEN": "80"}, True), (text, {"MAXLEN": "80"}, text, {"MAXLEN": "50"}, False),
                 (text, {"MAXLEN": "50"}, text, {"MAXLEN": "50", "COLLATION": "EXACT"}, False),
                 ("%Library.SmallInt", {}, "%Library.BigInt", {}, True), ("%Library.BigInt", {}, "%Library.SmallInt", {}, False),
                 ("%Library.Numeric", number(10, 2), "%Library.Numeric", number(12, 2), True),
                 ("%Library.Numeric", number(12, 2), "%Library.Numeric", number(10, 2), False),
                 ("%Library.Numeric", number(12, 2), "%Library.Numeric", number(12, 4), False),
                 ("%Library.Numeric", number(10, 2), "%Library.Integer", {}, False)]
        for old, p, new, q, safe in cases:
            got = self.changes(table(column("C", new, q)), table(column("C", old, p)))
            self.assertEqual([c["level"] for c in got], [s.SAFE if safe else s.RISKY], (old, p, new, q))

    def test_class_tables_are_never_changed(self):
        got = self.changes(table(column("Id"), column("New"), indexes={"IX": index("Id")}), table(column("Id"), ddl=False))
        got += self.changes(table(column("Id"), ddl=False), None) + self.changes(None, table(column("Id"), ddl=False))
        self.assertEqual(len(got), 4)
        self.assertTrue(all(c["level"] == s.MANUAL and c["sql"] is None for c in got))

    def test_what_needs_a_class_table_waits_for_it(self):
        f = {"columns": ["Id"], "table": "A.Cls", "references": ["Id"], "delete": "noaction", "update": "noaction", "nocheck": False}
        source = schema({"A.Cls": table(column("Id"), ddl=False), "A.T": table(column("Id"), foreign={"FK": f})},
                        {"A.One": view("SELECT Id FROM A.Cls"), "A.Two": view("SELECT Id FROM A.One"), "A.Ok": view("SELECT Id FROM A.T")})
        ready = [c["object"] + c["what"] for c in s.compare(source, schema()) if s.runs(c, {s.DROP, s.RISKY})]
        self.assertEqual(ready, ["A.Ttable is missing", "A.Okview is missing"])

    def test_views_run_in_the_order_they_need(self):
        views = {"A.A": view("SELECT * FROM A.B"), "A.B": view("SELECT * FROM A.C"), "A.C": view("SELECT 1 AS X")}
        self.assertEqual([c["object"] for c in s.compare(schema(views=views), schema())], ["A.C", "A.B", "A.A"])

    def test_spaces_in_a_view_matter_only_inside_quotes(self):
        def differs(a, b):
            return bool(s.compare(schema(views={"A.V": view(a)}), schema(views={"A.V": view(b)})))
        self.assertFalse(differs("SELECT a,  b\nFROM t", "SELECT a, b FROM t"))
        self.assertTrue(differs("SELECT 'a  b' FROM t", "SELECT 'a b' FROM t"))


class Text(unittest.TestCase):
    def test_types(self):
        for want, c in (("VARCHAR(50)", column("C")), ("NUMERIC(10,2)", column("C", "%Library.Numeric", number(10, 2))),
                        ("VARCHAR(9) COLLATE EXACT", column("C", params={"MAXLEN": "9", "COLLATION": "EXACT"})),
                        ("INTEGER", column("C", "%Library.Integer", {"MAXVAL": "2147483647", "MINVAL": "-2147483648"})),
                        ("%Library.Integer", column("C", "%Library.Integer")), ("%Library.PosixTime", column("C", "%Library.PosixTime")),
                        ("%Library.String(MAXLEN=9,VALUELIST=',a''b')", column("C", params={"MAXLEN": "9", "VALUELIST": ",a'b"}))):
            self.assertEqual(s.sql_type(c), want)

    def test_defaults(self):
        for expression, want in (("", ""), ("5", " DEFAULT 5"), ('"it\'s"', " DEFAULT 'it''s'"),
                                 ('"a ""x"""', " DEFAULT OBJECTSCRIPT '\"a \"\"x\"\"\"'"),
                                 ("+$h", " DEFAULT OBJECTSCRIPT '+$h'")):
            self.assertEqual(s.sql_default(expression), want)

    def test_names_cannot_break_out(self):
        self.assertEqual(s.quote('A.x"; DROP TABLE y'), '"A"."x""; DROP TABLE y"')
        c = s.change(1, "A.T\nDROP TABLE A.B", "x", s.MANUAL)
        self.assertTrue(all(line.startswith("--") or not line for line in s.as_script([c], schema(), schema(), set()).splitlines()))
        self.assertNotIn("<img", s.as_html([s.change(1, "<img src=x>", "<img>", s.SAFE, "<img>")], schema(), schema(), set()))

    def test_parameters(self):
        self.assertEqual(s.parameters("MAXLEN\r\n20\r\nVALUELIST\r\n,a,MAXLEN,9\r\nCAPTION\r\n"), {"MAXLEN": "20", "VALUELIST": ",a,MAXLEN,9"})

    def test_reading_cannot_write(self):
        with self.assertRaises(AssertionError):
            s.rows(None, "DROP TABLE A.T")


class Command(unittest.TestCase):
    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = s.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_files_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            a, b, partial, bad = (os.path.join(d, n) for n in ("a.json", "b.json", "p.json", "bad.json"))
            for path, data in ((a, schema({"A.T": table(column("Id"))})), (b, schema()), (partial, dict(schema(), schemas=["a"])), (bad, {})):
                with open(path, "w") as f:
                    json.dump(data, f)
            self.assertEqual(self.run_main("diff", a, b)[0], 1)
            self.assertEqual(self.run_main("diff", a, b, "--schema", "Other")[0], 0)
            self.assertEqual(self.run_main("diff", a, a)[0], 2)
            self.assertIn("--schema", self.run_main("diff", a, partial)[2])
            self.assertIn("not a snapshot", self.run_main("diff", a, bad)[2])
            self.assertIn("must be a server", self.run_main("apply", a, b)[2])


if __name__ == "__main__":
    unittest.main()
