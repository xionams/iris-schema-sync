#!/usr/bin/env python3
"""Compare the SQL schemas of two InterSystems IRIS namespaces and bring the target in line with the source."""
import argparse
import getpass
import html
import json
import os
import re
import sys
import threading

FORMAT = 1
LIBRARY = re.compile(r"^(%|INFORMATION_SCHEMA$|Ens$|Ens_|EnsLib|EnsPortal|HS$|HS_|HSMOD|CSPX|IPM)", re.I)
# What a change needs before it may run.
SAFE, RISKY, DROP, MANUAL = "safe", "risky", "drop", "manual"
FLAG = {RISKY: "--allow-risky", DROP: "--allow-drop"}


class Problem(Exception):
    """A mistake the user can fix. Shown without a traceback."""


# ---------------------------------------------------------------- reading

def parse_address(text):
    m = re.fullmatch(r"([^@]+)@([^:/@]+)(?::(\d+))?/([^/]+)", text)
    if not m:
        raise Problem(f"'{text}' is neither a snapshot file nor an address like user@host:1972/NAMESPACE")
    return {"user": m[1], "host": m[2], "port": int(m[3] or 1972), "namespace": m[4]}


def connect(text, role):
    where = parse_address(text)
    try:
        import iris
    except ImportError:
        raise Problem("the IRIS driver is missing: pip install intersystems-irispython")
    variable = f"IRIS_{role}_PASSWORD"
    password = os.environ.get(variable)
    if password is None:
        if not sys.stdin.isatty():
            raise Problem(f"set {variable}: there is no terminal to ask for the password of {text}")
        password = getpass.getpass(f"Password for {text}: ")
    try:
        connection = iris.connect(where["host"], where["port"], where["namespace"], where["user"], password)
    except Exception as e:
        raise Problem(f"cannot connect to {text}: {first_line(e)}")
    connection.setAutoCommit(True)
    return connection


def first_line(error):
    text = str(error)
    m = re.search(r"%msg:\s*<(.*)>\]?\s*$", text, re.S)
    return " ".join((m[1] if m else text).split())


def rows(cursor, sql, *args):
    """The only way this module reads from a server, so that reading can never change it."""
    if not sql.lstrip().upper().startswith("SELECT"):
        raise AssertionError("only SELECT is allowed here")
    cursor.execute(sql, list(args))
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, r)) for r in cursor.fetchall()]


def parameters(text):
    """IRIS returns names and values in turn, one per line. An empty value is the same as no value.

    INDEXNULLMARKER is how an index stores NULL. IRIS 2026.3 sets it by itself and 2026.1 does not.
    """
    parts = (text or "").split("\r\n")
    return {k: v for k, v in zip(parts[::2], parts[1::2]) if v != "" and k != "INDEXNULLMARKER"}


def snapshot(connection, name, schemas=None):
    """Everything about the tables and views that this tool compares, as plain data."""
    cur = connection.cursor()
    wanted = {s.lower() for s in schemas or []}
    listed = rows(cur, "SELECT TABLE_SCHEMA AS S, TABLE_NAME AS T, TABLE_TYPE AS K, CLASSNAME AS C, IS_SHARDED AS SH,"
                       " IS_PARTITIONED AS PA FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE <> 'SYSTEM TABLE'")
    listed = [r for r in listed if (r["S"].lower() in wanted if wanted else not LIBRARY.match(r["S"]))]
    # INFORMATION_SCHEMA silently leaves out what the user may not see. That must not look like a missing table.
    try:
        exist = rows(cur, "SELECT SqlSchemaName AS S, SqlTableName AS T FROM %Dictionary.CompiledClass"
                          " WHERE ClassType IN ('persistent', 'view') AND Abstract = 0 AND NoExtent = 0")
        for table in ("CompiledProperty", "PropertyDefinition", "CompiledIndex", "CompiledForeignKey", "CompiledParameter"):
            rows(cur, f"SELECT TOP 1 Name FROM %Dictionary.{table}")
    except Exception as e:
        raise Problem(f"{name}: {first_line(e)}. See 'Permissions' in the README")
    seen = {(r["S"].lower(), r["T"].lower()) for r in listed}
    hidden = sorted(f"{r['S']}.{r['T']}" for r in exist if r["S"] and r["T"] and (r["S"].lower(), r["T"].lower()) not in seen
                    and (r["S"].lower() in wanted if wanted else not LIBRARY.match(r["S"])))
    if hidden:
        raise Problem(f"{name}: the user may not see {len(hidden)} tables or views, so the comparison would be wrong: "
                      + ", ".join(hidden[:5]) + (", ..." if len(hidden) > 5 else "") + ". Grant SELECT on them or choose other schemas")
    tables, views, fields, keys = {}, {}, {}, {}

    def fields_of(cls):
        """Property name -> SQL field name, also for a table outside the compared schemas."""
        if cls not in fields:
            fields[cls] = {r["Name"]: r["SqlFieldName"] or r["Name"] for r in rows(
                cur, "SELECT Name, SqlFieldName FROM %Dictionary.CompiledProperty WHERE parent = ?", cls)}
        return fields[cls]

    def columns_of(cls, properties):
        names = fields_of(cls)
        return [names.get(p.strip(), p.strip()) for p in (properties or "").split(",") if p.strip()]

    def plain(cls, properties):
        """False for an index on a collection or with its own collation, like Tags(ELEMENTS) or Name:Exact."""
        return all(p.strip() in fields_of(cls) for p in (properties or "").split(",") if p.strip())

    def key_of(cls, key):
        if (cls, key) not in keys:
            found = rows(cur, "SELECT Properties FROM %Dictionary.CompiledIndex WHERE parent = ? AND Name = ?", cls, key or "")
            table = rows(cur, "SELECT SqlSchemaName AS S, SqlTableName AS T FROM %Dictionary.CompiledClass WHERE Name = ?", cls)
            keys[cls, key] = (f"{table[0]['S']}.{table[0]['T']}" if table else cls,
                              columns_of(cls, found[0]["Properties"]) if found else [])
        return keys[cls, key]

    for item in listed:
        cls, full = item["C"], f"{item['S']}.{item['T']}"
        info = rows(cur, "SELECT DdlAllowed, ViewQuery FROM %Dictionary.CompiledClass WHERE Name = ?", cls)
        ddl = bool(info and info[0]["DdlAllowed"])
        if item["K"] == "VIEW":
            check = rows(cur, "SELECT CHECK_OPTION AS O FROM INFORMATION_SCHEMA.VIEWS WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?",
                         item["S"], item["T"])
            # ViewQuery is what was typed. VIEW_DEFINITION adds column names, and does not quote reserved words in them.
            text = re.sub(r"/\*#OPTIONS.*?\*/", "", (info and info[0]["ViewQuery"]) or "", flags=re.S).replace("\r\n", "\n").strip()
            if not text or not check:
                raise Problem(f"{name}: cannot read the definition of view {full}")
            views[full] = {"class": cls, "ddl": ddl, "definition": text, "check": check[0]["O"] or "NONE"}
            continue
        properties = {(r["SqlFieldName"] or r["Name"]).lower(): r for r in rows(
            cur, "SELECT Name, SqlFieldName, Type, Required, InitialExpression, Collection, _Identity AS Ident, Calculated,"
                 " SqlComputed, SqlComputeCode, Origin FROM %Dictionary.CompiledProperty WHERE parent = ?", cls)}
        given = {}
        for origin in {p["Origin"] for p in properties.values() if not p["Origin"].startswith("%")}:
            for r in rows(cur, "SELECT Name, %EXTERNAL(Parameters) AS Parameters FROM %Dictionary.PropertyDefinition WHERE parent = ?", origin):
                given[origin, r["Name"]] = parameters(r["Parameters"])
        columns = []
        for c in rows(cur, "SELECT COLUMN_NAME AS N, DATA_TYPE AS D, CHARACTER_MAXIMUM_LENGTH AS L, IS_NULLABLE AS U"
                           " FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION",
                      item["S"], item["T"]):
            p = properties.get(c["N"].lower())
            if p is None:  # the row ID, or a field of an embedded object
                columns.append({"name": c["N"], "type": c["D"], "params": {"MAXLEN": str(c["L"])} if c["L"] else {},
                                "required": c["U"] == "NO", "default": "", "special": "from a class"})
                continue
            special = ("computed: " + (p["SqlComputeCode"] or "").strip() if p["SqlComputed"] or p["Calculated"] else
                       p["Collection"] + " collection" if p["Collection"] else "identity" if p["Ident"] else "")
            default = p["InitialExpression"] or ""
            columns.append({"name": c["N"], "type": p["Type"], "params": given.get((p["Origin"], p["Name"]), {}),
                            "required": bool(p["Required"]), "default": "" if default == '""' else default, "special": special})
        indexes = {}
        for x in rows(cur, "SELECT Name, SqlName, Properties, Type, _Unique AS Uniq, PrimaryKey, IdKey, Data, Condition, TypeClass,"
                           " \"Extent\" AS Ext, Internal FROM %Dictionary.CompiledIndex WHERE parent = ?", cls):
            if x["Ext"] or x["Internal"] or x["Name"] == "IDKEY" or x["Name"].startswith("$"):
                continue
            indexes[x["SqlName"] or x["Name"]] = {
                "columns": columns_of(cls, x["Properties"]), "type": x["Type"] or "index", "unique": bool(x["Uniq"]),
                "primary": bool(x["PrimaryKey"]), "idkey": bool(x["IdKey"]), "data": columns_of(cls, x["Data"]),
                "condition": x["Condition"] or "", "typeclass": x["TypeClass"] or "",
                "plain": plain(cls, x["Properties"]) and plain(cls, x["Data"])}
        foreign = {}
        for f in rows(cur, "SELECT Name, SqlName, Properties, ReferencedClass, ReferencedKey, OnDelete, OnUpdate, NoCheck"
                           " FROM %Dictionary.CompiledForeignKey WHERE parent = ?", cls):
            table, target = key_of(f["ReferencedClass"], f["ReferencedKey"])
            foreign[f["SqlName"] or f["Name"]] = {
                "columns": columns_of(cls, f["Properties"]), "table": table, "references": target,
                "delete": f["OnDelete"] or "noaction", "update": f["OnUpdate"] or "noaction", "nocheck": bool(f["NoCheck"])}
        storage = rows(cur, "SELECT _Default AS D FROM %Dictionary.CompiledParameter WHERE parent = ? AND Name = 'STORAGEDEFAULT'", cls)
        tables[full] = {"class": cls, "ddl": ddl, "columns": columns, "indexes": indexes, "foreign": foreign,
                        "storage": (storage[0]["D"] if storage and storage[0]["D"] else "row").lower(),
                        "sharded": item["SH"] == "YES", "partitioned": item["PA"] == "YES"}
    version = rows(cur, "SELECT $ZVERSION AS V")[0]["V"]
    return {"format": FORMAT, "name": name, "version": version, "schemas": sorted(wanted), "tables": tables, "views": views}


def load(text, role, schemas):
    """A snapshot from a file, or a fresh one from a server."""
    if os.path.isfile(text):
        try:
            with open(text, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError:
            data = {}
        if data.get("format") != FORMAT:
            raise Problem(f"{text} is not a snapshot made by this version of schema_sync")
        taken = set(data["schemas"])
        wanted = {s.lower() for s in schemas or []}
        if taken and (not wanted or wanted - taken):
            raise Problem(f"{text} holds only {', '.join(sorted(taken))}: pass the same --schema")
        if wanted:
            for part in ("tables", "views"):
                data[part] = {k: v for k, v in data[part].items() if k.rpartition(".")[0].lower() in wanted}
        return data
    connection = connect(text, role)
    try:
        return snapshot(connection, text, schemas)
    finally:
        connection.close()


# ---------------------------------------------------------------- SQL text

def quote(name):
    return ".".join('"' + part.replace('"', '""') + '"' for part in name.split(".", 1)) if "." in name else \
        '"' + name.replace('"', '""') + '"'


def quote_column(name):
    return '"' + name.replace('"', '""') + '"'


def literal(text):
    return "'" + text.replace("'", "''") + "'"


def field_list(names):
    return ", ".join(quote_column(n) for n in names)


PLAIN = {"BigInt": "BIGINT", "SmallInt": "SMALLINT", "TinyInt": "TINYINT", "Double": "DOUBLE", "Boolean": "BIT", "Date": "DATE",
         "Time": "TIME", "Currency": "MONEY", "UniqueIdentifier": "UNIQUEIDENTIFIER"}


def sql_type(column):
    """The usual SQL name where it is exact, else the data type class itself, which IRIS accepts in DDL.

    TIMESTAMP is never used: a system setting decides which class it becomes, so it can differ between two servers.
    """
    kind, p = column["type"], dict(column["params"])
    short = kind.rpartition(".")[2]
    collate = f" COLLATE {p.pop('COLLATION')}" if p.get("COLLATION") and re.fullmatch(r"\w+", p["COLLATION"]) else ""
    if kind == "%Library.Integer" and p == {"MAXVAL": "2147483647", "MINVAL": "-2147483648"}:
        return "INTEGER" + collate
    if kind == "%Library.String" and set(p) == {"MAXLEN"} and p["MAXLEN"].isdigit():
        return f"VARCHAR({p['MAXLEN']})" + collate
    if kind == "%Library.Binary" and set(p) == {"MAXLEN"} and p["MAXLEN"].isdigit():
        return f"VARBINARY({p['MAXLEN']})"
    if kind == "%Library.Numeric" and set(p) == {"MAXVAL", "MINVAL", "SCALE"}:
        m = re.fullmatch(r"(9*)(?:\.(9+))?", p["MAXVAL"])
        if m and p["MINVAL"] == "-" + p["MAXVAL"] and len(m[2] or "") == int(p["SCALE"]):
            return f"NUMERIC({len(m[1]) + int(p['SCALE'])},{p['SCALE']})"
    if kind == "%Library.Vector" and set(p) == {"DATATYPE", "LEN"}:
        return f"VECTOR({p['DATATYPE']},{p['LEN']})"
    if kind.startswith("%Library.") and short in PLAIN and not p and not collate:
        return PLAIN[short]
    if kind == "%Stream.GlobalCharacter" and not p:
        return "LONGVARCHAR"
    if kind == "%Stream.GlobalBinary" and not p:
        return "LONGVARBINARY"
    p = column["params"]
    inside = ",".join(f"{k}={v if re.fullmatch(r'-?[0-9.]+', v) else literal(v)}" for k, v in sorted(p.items()))
    return kind + (f"({inside})" if inside else "")


def sql_default(expression):
    if not expression:
        return ""
    if re.fullmatch(r"-?\d+(\.\d+)?", expression):
        return f" DEFAULT {expression}"
    m = re.fullmatch(r'"((?:[^"]|"")*)"', expression, re.S)
    if m and '"' not in m[1]:  # IRIS does not escape a double quote in DEFAULT 'text', and then fails to compile the table
        return " DEFAULT " + literal(m[1])
    return " DEFAULT OBJECTSCRIPT " + literal(expression)


def sql_column(column):
    if column["special"] == "identity":
        return f"{quote_column(column['name'])} IDENTITY"
    return (f"{quote_column(column['name'])} {sql_type(column)}{sql_default(column['default'])}"
            + (" NOT NULL" if column["required"] else ""))


def sql_index(table, name, x):
    """None when SQL cannot create this index exactly."""
    if not x["plain"] or not x["columns"] or x["condition"] or x["typeclass"] or (x["idkey"] and not x["primary"]):
        return None
    if x["primary"]:
        return f"ALTER TABLE {quote(table)} ADD CONSTRAINT {quote_column(name)} PRIMARY KEY ({field_list(x['columns'])})"
    kind = {"index": "", "key": "", "bitmap": "BITMAP ", "bitslice": "BITSLICE ", "columnar": "COLUMNAR "}.get(x["type"])
    if kind is None or (kind and x["unique"]):
        return None
    return (f"CREATE {'UNIQUE ' if x['unique'] else ''}{kind}INDEX {quote_column(name)} ON {quote(table)} ({field_list(x['columns'])})"
            + (f" WITH DATA ({field_list(x['data'])})" if x["data"] else ""))


ACTIONS = {"noaction": "NO ACTION", "cascade": "CASCADE", "setnull": "SET NULL", "setdefault": "SET DEFAULT"}


def sql_foreign(table, name, f):
    return (f"ALTER TABLE {quote(table)} ADD CONSTRAINT {quote_column(name)} FOREIGN KEY ({field_list(f['columns'])})"
            f" REFERENCES {quote(f['table'])}" + (f" ({field_list(f['references'])})" if f["references"] else "")
            + (f" ON DELETE {ACTIONS[f['delete']]}" if f["delete"] != "noaction" else "")
            + (f" ON UPDATE {ACTIONS[f['update']]}" if f["update"] != "noaction" else "")
            + (" NOCHECK" if f["nocheck"] else ""))


def sql_view(name, view):
    m = re.match(r'\(((?:"[^"]*"|[^()"])*)\)\s*(?=SELECT\b|WITH\b|\()', view["definition"], re.I)
    names = f" ({m[1]})" if m else ""
    body = view["definition"][m.end():] if m else view["definition"]
    check = {"LOCAL": " WITH LOCAL CHECK OPTION", "CASCADE": " WITH CASCADED CHECK OPTION",
             "CASCADED": " WITH CASCADED CHECK OPTION"}.get(view["check"].upper(), "")
    return f"CREATE OR REPLACE VIEW {quote(name)}{names} AS {body.strip()}{check}"


# ---------------------------------------------------------------- comparing

def pairs(left, right):
    """Names on either side, matched the way IRIS SQL matches them: without case."""
    a, b = {k.lower(): k for k in left}, {k.lower(): k for k in right}
    for key in sorted(a.keys() | b.keys()):
        yield a.get(key), b.get(key)


def widens(old, new):
    """True when every value of the old type is also a value of the new one."""
    if old["special"] or new["special"]:
        return False
    whole = ["%Library.TinyInt", "%Library.SmallInt", "%Library.Integer", "%Library.BigInt"]
    normal = {"MAXVAL": "2147483647", "MINVAL": "-2147483648"}
    if old["type"] in whole and new["type"] in whole and all(c["params"] in ({}, normal) for c in (old, new)):
        return whole.index(old["type"]) < whole.index(new["type"])
    if old["type"] != new["type"]:
        return False
    a, b = dict(old["params"]), dict(new["params"])
    if new["type"] in ("%Library.String", "%Library.Binary"):
        x, y = a.pop("MAXLEN", "50"), b.pop("MAXLEN", "50")
        return a == b and x.isdigit() and y.isdigit() and int(x) <= int(y)
    if new["type"] == "%Library.Numeric":
        try:
            grows = float(a.pop("MAXVAL")) <= float(b.pop("MAXVAL")) and float(a.pop("MINVAL")) >= float(b.pop("MINVAL"))
        except (KeyError, ValueError):
            return False
        return a == b and grows
    return False


RANGES = {"TinyInt": ("-128", "127"), "SmallInt": ("-32768", "32767"), "BigInt": ("-9223372036854775808", "9223372036854775807")}
NUMBERS = {"%Library." + n for n in ("TinyInt", "SmallInt", "Integer", "BigInt", "Numeric", "Decimal", "Double", "Currency")}


def misfits(table, name, old, new):
    """A query that counts the values IRIS would refuse in the new type.

    apply asks this for every type change before it sends the first statement, so it does not stop halfway.
    """
    field, tests = quote_column(name), None
    if old["type"] in NUMBERS and new["type"] in NUMBERS:
        low, high = RANGES.get(new["type"].rpartition(".")[2], ("", ""))
        low, high = new["params"].get("MINVAL", low), new["params"].get("MAXVAL", high)
        if all(re.fullmatch(r"-?\d*\.?\d*", v) for v in (low, high)):
            tests = [f"{field} {sign} {v}" for sign, v in (("<", low), (">", high)) if v]
    elif old["type"] == new["type"] and new["type"] in ("%Library.String", "%Library.Binary"):
        extra = {k: v for k, v in new["params"].items() if k not in ("MAXLEN", "COLLATION", "TRUNCATE")}
        size = new["params"].get("MAXLEN", "50")
        if size.isdigit() and all(old["params"].get(k) == v for k, v in extra.items()):
            tests = [f"CHARACTER_LENGTH({field}) > {size}"]
    where = f"{field} IS NOT NULL" if tests is None else " OR ".join(tests) or "1 = 0"
    return f"SELECT COUNT(*) AS N FROM {quote(table)} WHERE {where}"


def shown(column):
    return sql_type(column) + (f" ({column['special']})" if column["special"] not in ("", "from a class") else "")


def change(order, obj, what, level, sql=None, why="", check=None):
    return {"order": order, "object": obj, "what": what, "level": level, "sql": sql, "why": why, "check": check}


def compare(source, target):
    """The changes that would make the target equal to the source, in the order they have to run."""
    out = []
    for a, b in pairs(source["tables"], target["tables"]):
        if b is None:
            out += missing_table(a, source["tables"][a])
        elif a is None:
            t = target["tables"][b]
            out.append(change(80, b, "table is only in the target", DROP if t["ddl"] else MANUAL,
                              f"DROP TABLE {quote(b)}" if t["ddl"] else None,
                              "deletes the table with its data" if t["ddl"] else f"delete class {t['class']} on the target"))
            if t["ddl"]:
                out += [change(10, b, f"foreign key {f} is only in the target", DROP,
                               f"ALTER TABLE {quote(b)} DROP CONSTRAINT {quote_column(f)}") for f in t["foreign"]]
        else:
            out += table_changes(b, source["tables"][a], target["tables"][b])
    out += view_changes(source, target)
    out.sort(key=lambda c: c["order"])  # stable, so views keep their own order
    return hold_dependents(out)


def mentions(name):
    """Finds the last part of a table or view name in a query. Before a dot it would be a schema."""
    return re.compile(r"(?<!\w)" + re.escape(name.partition(".")[2]) + r'(?!\w|"?\s*\.)', re.I)


def hold_dependents(changes):
    """A view or foreign key on something that has to be made by hand cannot run before it."""
    waiting = [c["object"] for c in changes if c["level"] == MANUAL and c["what"].endswith(" is missing") and c["order"] in (30, 90)]
    more = True
    while more:
        more = False
        for c in changes:
            if c["order"] not in (70, 90) or c["level"] != SAFE:
                continue
            text = c["sql"].split(" REFERENCES " if c["order"] == 70 else " AS ", 1)[-1]
            first = next((w for w in waiting if w != c["object"] and mentions(w).search(text)), None)
            if first:
                c.update(level=MANUAL, sql=None, why=f"needs {first} first: make it, then compare again")
                more = c["order"] == 90
                waiting += [c["object"]] if more else []
    return changes


def missing_table(name, t):
    if not t["ddl"]:
        return [change(30, name, "table is missing", MANUAL, None, f"comes from class {t['class']}: load that class on the target")]
    odd = [c["name"] for c in t["columns"] if c["special"] not in ("", "identity")]
    if odd or t["sharded"] or t["partitioned"]:
        why = f"column {', '.join(odd)} cannot be written as plain SQL" if odd else "sharded or partitioned"
        return [change(30, name, "table is missing", MANUAL, None, f"{why}: create it by hand or load class {t['class']}")]
    lines = [sql_column(c) for c in t["columns"]]
    lines += [f"CONSTRAINT {quote_column(n)} PRIMARY KEY ({field_list(x['columns'])})"
              for n, x in t["indexes"].items() if x["primary"]]
    storage = " WITH STORAGETYPE = COLUMNAR" if t["storage"] == "columnar" else ""
    out = [change(30, name, "table is missing", SAFE,
                  f"CREATE TABLE {quote(name)} (\n    " + ",\n    ".join(lines) + f"\n){storage}")]
    out += [new_index(name, n, x, "is missing") for n, x in t["indexes"].items() if not x["primary"]]
    out += [change(70, name, f"foreign key {n} is missing", SAFE, sql_foreign(name, n, f)) for n, f in t["foreign"].items()]
    return out


def new_index(table, name, x, what):
    sql = sql_index(table, name, x)
    label = "primary key" if x["primary"] else "index"
    return change(60, table, f"{label} {name} {what}", SAFE if sql else MANUAL, sql,
                  "" if sql else "this kind of index cannot be written as plain SQL")


def drop_index(table, name, x):
    return (f"ALTER TABLE {quote(table)} DROP CONSTRAINT {quote_column(name)}" if x["primary"]
            else f"DROP INDEX {quote_column(name)} ON {quote(table)}")


def table_changes(name, a, b):
    out = []
    for flag, label in (("storage", "storage type"), ("sharded", "sharding"), ("partitioned", "partitioning")):
        if a[flag] != b[flag]:
            out.append(change(50, name, f"{label} differs", MANUAL, None, f"{b[flag]} in the target, {a[flag]} in the source"))
    left, right = {c["name"]: c for c in a["columns"]}, {c["name"]: c for c in b["columns"]}
    for x, y in pairs(left, right):
        if y is None:
            c, plain = left[x], left[x]["special"] == ""
            out.append(change(40, name, f"column {x} is missing", SAFE if plain else MANUAL,
                              f"ALTER TABLE {quote(name)} ADD COLUMN {sql_column(c)}" if plain else None,
                              "" if plain else f"{c['special']}: add it by hand"))
        elif x is None:
            out.append(change(75, name, f"column {y} is only in the target", DROP,
                              f"ALTER TABLE {quote(name)} DROP COLUMN {quote_column(y)}", "deletes the column with its data"))
        else:
            out += column_changes(name, left[x], right[y])
    for x, y in pairs(a["indexes"], b["indexes"]):
        if y is None:
            out.append(new_index(name, x, a["indexes"][x], "is missing"))
        elif x is None:
            i = b["indexes"][y]
            out.append(change(20, name, f"{'primary key' if i['primary'] else 'index'} {y} is only in the target", DROP,
                              drop_index(name, y, i)))
        elif fold(a["indexes"][x]) != fold(b["indexes"][y]):
            again = new_index(name, x, a["indexes"][x], "differs")
            if again["sql"]:
                out.append(change(20, name, again["what"], SAFE, drop_index(name, y, b["indexes"][y]), "dropped and built again"))
            out.append(again)
    for x, y in pairs(a["foreign"], b["foreign"]):
        remove = f"ALTER TABLE {quote(name)} DROP CONSTRAINT {quote_column(y or '')}"
        if y is None:
            out.append(change(70, name, f"foreign key {x} is missing", SAFE, sql_foreign(name, x, a["foreign"][x])))
        elif x is None:
            out.append(change(10, name, f"foreign key {y} is only in the target", DROP, remove))
        elif fold(a["foreign"][x]) != fold(b["foreign"][y]):
            out.append(change(10, name, f"foreign key {x} differs", SAFE, remove, "dropped and added again"))
            out.append(change(70, name, f"foreign key {x} differs", SAFE, sql_foreign(name, x, a["foreign"][x])))
    if out and not b["ddl"]:
        # IRIS refuses DDL here (SQLCODE -300), and the class is the place to change anyway.
        out = [dict(c, level=MANUAL, sql=None, why=f"defined by class {b['class']}: change the class on the target") for c in out]
        seen = set()
        out = [c for c in out if c["what"] not in seen and not seen.add(c["what"])]
    return out


def fold(value):
    return json.loads(json.dumps(value).lower())


def column_changes(table, a, b):
    out, head = [], f"ALTER TABLE {quote(table)} ALTER COLUMN {quote_column(b['name'])}"
    if a["special"] or b["special"]:
        differs = a["special"] != b["special"] or a["special"] != "identity" and (a["type"], a["params"]) != (b["type"], b["params"])
        return [change(50, table, f"column {b['name']}: {shown(b)} -> {shown(a)}", MANUAL, None, "SQL cannot change this column")
                ] if differs else out
    if (a["type"], a["params"]) != (b["type"], b["params"]):
        old, new = sql_type(b), sql_type(a)
        ok = widens(b, a)
        out.append(change(50, table, f"column {b['name']}: {old} -> {new}", SAFE if ok else RISKY, f"{head} {new}",
                          "" if ok else "existing values may not fit, or may read differently afterwards",
                          misfits(table, b["name"], b, a)))
    if a["default"] != b["default"]:
        out.append(change(51, table, f"column {b['name']}: {(sql_default(b['default']) or ' no DEFAULT')[1:]} -> "
                                     f"{(sql_default(a['default']) or ' no DEFAULT')[1:]}",
                          SAFE, f"{head} SET{sql_default(a['default'])}" if a["default"] else f"{head} DROP DEFAULT"))
    if a["required"] != b["required"]:
        out.append(change(52, table, f"column {b['name']}: {'NOT NULL' if a['required'] else 'NULL'}", SAFE,
                          f"{head} {'NOT NULL' if a['required'] else 'NULL'}"))
    return out


def view_changes(source, target):
    def same(v):
        # Spaces and line ends do not matter, except inside quotes.
        parts = re.split(r"""('(?:[^']|'')*'|"(?:[^"]|"")*")""", v["definition"])
        text = "".join(p if n % 2 else re.sub(r"\s+", " ", re.sub(r"\s*,\s*", ",", p)) for n, p in enumerate(parts))
        return text.strip(), v["check"].upper()

    out, todo = [], []
    for a, b in pairs(source["views"], target["views"]):
        if b is None or a and same(source["views"][a]) != same(target["views"][b]):
            todo.append((a, b))
        elif a is None:
            ddl = target["views"][b]["ddl"]
            out.append(change(15, b, "view is only in the target", DROP if ddl else MANUAL, f"DROP VIEW {quote(b)}" if ddl else None,
                              "" if ddl else f"delete class {target['views'][b]['class']} on the target"))
    # A view that reads another changed view has to come after it.
    names = {a: mentions(a) for a, _ in todo}
    done = []
    while todo:
        ready = [p for p in todo if not any(o != p[0] and names[o].search(source["views"][p[0]]["definition"]) for o, _ in todo)]
        for p in ready or todo[:1]:
            todo.remove(p)
            done.append(p)
    for a, b in done:
        ddl = source["views"][a]["ddl"] and (b is None or target["views"][b]["ddl"])
        out.append(change(90, a, "view is missing" if b is None else "view differs", SAFE if ddl else MANUAL,
                          sql_view(a, source["views"][a]) if ddl else None,
                          "" if ddl else f"comes from class {source['views'][a]['class']}: load that class on the target"))
    return out


# ---------------------------------------------------------------- output

def runs(c, allow):
    return c["level"] == SAFE or c["level"] in allow


def needs(c):
    return "by hand" if c["level"] == MANUAL else "needs " + FLAG[c["level"]]


def one_line(text):
    return " ".join(text.split())


def as_text(changes, source, target, allow):
    if not changes:
        return f"No differences. {len(source['tables'])} tables and {len(source['views'])} views are the same."
    lines, current = [], None
    for c in sorted(changes, key=lambda c: c["object"].lower()):
        if c["object"] != current:
            current = c["object"]
            lines.append(f"\n{current}")
        mark = "+" if runs(c, allow) else "!"
        note = "" if runs(c, allow) else f"  [{needs(c)}]"
        text = f"  {mark} {c['what']}{note}" + (f": {c['why']}" if c["why"] else "")
        if not (lines and lines[-1] == text) and not (c["why"].startswith("dropped and")):
            lines.append(text)
    ready = sum(runs(c, allow) for c in changes)
    lines.append(f"\n{ready} statement{'s' * (ready != 1)} ready, {len(changes) - ready} held back.")
    return "\n".join(lines).lstrip("\n")


def as_script(changes, source, target, allow):
    """The statements that are allowed. The others stay visible as comments."""
    out = [f"-- Source: {one_line(source['name'])}", f"-- Target: {one_line(target['name'])}", "-- Made by iris-schema-sync. Review before you run it.", ""]
    for c in changes:
        why = f" ({one_line(c['why'])})" if c["why"] else ""
        if runs(c, allow):
            out.append(f"-- {one_line(c['object'] + ': ' + c['what'])}{why}")
            out += [f"-- Run this first, it must say 0: {one_line(c['check'])}"] if c["check"] else []
            out += [c["sql"] + ";", ""]
        else:
            out.append(f"-- HELD BACK, {needs(c)}: {one_line(c['object'] + ': ' + c['what'])}{why}")
            out += [f"--   {line}" for line in (c["sql"] or "").splitlines()] + [""]
    return "\n".join(out)


def as_html(changes, source, target, allow):
    e = html.escape
    groups = {}
    for c in changes:
        groups.setdefault(c["object"], []).append(c)
    body = []
    for name in sorted(groups, key=str.lower):
        body.append(f"<section><h2>{e(name)}</h2>")
        for c in groups[name]:
            ok = runs(c, allow)
            body.append(f"<div class='{'ok' if ok else 'held'}'><p><b>{e(c['what'])}</b>"
                        f"<span>{'ready' if ok else e(needs(c))}</span></p>"
                        + (f"<p>{e(c['why'])}</p>" if c["why"] else "") + (f"<pre>{e(c['sql'])}</pre>" if c["sql"] else "") + "</div>")
        body.append("</section>")
    ready = sum(runs(c, allow) for c in changes)
    total = f"{ready} ready, {len(changes) - ready} held back" if changes else "No differences"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Schema differences</title><style>
:root{{color-scheme:light dark;--line:light-dark(#d5dae1,#3a414b);--soft:light-dark(#5a6472,#a3adba);--ok:light-dark(#13714a,#5fd0a0);--held:light-dark(#a04a00,#f0a860)}}
body{{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;background:light-dark(#fff,#15181d);color:light-dark(#1b1f24,#e8ebef)}}
h1{{font-size:1.5rem;margin:0}}h2{{font-size:1.1rem;margin:2rem 0 .5rem;overflow-wrap:anywhere}}p{{margin:.25rem 0}}header p{{color:var(--soft);overflow-wrap:anywhere}}
div{{border:1px solid var(--line);border-radius:6px;padding:.6rem .8rem;margin:.5rem 0}}div p:first-child{{display:flex;gap:1rem;justify-content:space-between;flex-wrap:wrap}}
.ok span{{color:var(--ok)}}.held span{{color:var(--held)}}pre{{margin:.4rem 0 0;white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.45 ui-monospace,monospace}}
</style></head><body><header><h1>{e(total)}</h1><p>Source: {e(source['name'])}</p><p>Target: {e(target['name'])}</p></header>
{''.join(body)}</body></html>
"""


# ---------------------------------------------------------------- commands

def purge(connection, table):
    """Drop the cached queries of one table, right before the table changes. The change makes them stale anyway.

    IRIS builds stale queries again in the background. On 2026.1 to 2026.3, after a type change, that job was seen
    to block itself and everyone who used the query or changed the table, for 120 seconds each time.
    """
    import iris
    iris.createIRIS(connection).classMethodValue("%SYSTEM.SQL", "PurgeForTable", table)


def execute(connection, c):
    """Run one change, and say so when it has to wait, for example for a lock of an application."""
    note = threading.Timer(30, lambda: print("  still waiting: another process may be using this table", file=sys.stderr, flush=True))
    note.daemon = True
    note.start()
    try:
        if not c["sql"].startswith("CREATE TABLE"):
            purge(connection, c["object"])
        connection.cursor().execute(c["sql"])
    finally:
        note.cancel()


def apply(args, allow):
    if os.path.isfile(args.target):
        raise Problem("the target of apply must be a server, not a snapshot file")
    source = load(args.source, "SOURCE", args.schema)
    connection = connect(args.target, "TARGET")
    try:
        target = snapshot(connection, args.target, args.schema)
        changes = compare(source, target)
        plan = [c for c in changes if runs(c, allow)]
        print(as_text(changes, source, target, allow))
        if not plan:
            return 1 if changes else 0
        print("\n" + as_script(plan, source, target, allow))
        if not args.yes:
            if not sys.stdin.isatty():
                raise Problem("nothing was changed: pass --yes to run without a question")
            namespace = parse_address(args.target)["namespace"]
            if input(f"Run {len(plan)} statements on {args.target}? Type {namespace} to go on: ").strip() != namespace:
                print("Nothing was changed.")
                return 1
        cur = connection.cursor()
        bad = [(c, n) for c in plan if c["check"] for n in [rows(cur, c["check"])[0]["N"]] if n]
        if bad:
            raise Problem("nothing was changed, because existing values do not fit:\n" + "\n".join(
                f"  {c['object']}, {c['what']}: {n} value{'s' * (n != 1)}. See them with: "
                f"{c['check'].replace('COUNT(*) AS N', '*')}" for c, n in bad))
        for n, c in enumerate(plan, 1):
            print(f"[{n}/{len(plan)}] {one_line(c['sql'])[:150]}", flush=True)
            try:
                execute(connection, c)
            except Exception as e:
                print(f"\nFailed: {first_line(e)}\nStopped. {n - 1} of {len(plan)} statements ran. Fix the cause and run apply again:"
                      " it compares first, so it continues from here.", file=sys.stderr)
                return 2
        left = compare(source, snapshot(connection, args.target, args.schema))
        print("\nAfter the run:\n" + as_text(left, source, target, allow))
        if any(runs(c, allow) for c in left):
            print("\nSome differences came back. Please report this.", file=sys.stderr)
            return 2
        return 1 if left else 0
    finally:
        connection.close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="iris-schema-sync", description=__doc__,
                                epilog="Passwords come from IRIS_SOURCE_PASSWORD and IRIS_TARGET_PASSWORD, or are asked for.")
    sub = p.add_subparsers(dest="command", required=True)
    one = sub.add_parser("snapshot", help="save the schema of a server to a file")
    one.add_argument("source", help="user@host:1972/NAMESPACE")
    one.add_argument("-o", "--output", required=True)
    one.add_argument("--schema", action="append", help="only this SQL schema (repeat for more)")
    for name, text in (("diff", "show the differences and change nothing"), ("apply", "run the changes on the target, after a question")):
        s = sub.add_parser(name, help=text)
        s.add_argument("source", help="user@host:1972/NAMESPACE or a snapshot file")
        s.add_argument("target", help="the side to change" if name == "apply" else "user@host:1972/NAMESPACE or a snapshot file")
        s.add_argument("--schema", action="append", help="only this SQL schema (repeat for more)")
        s.add_argument("--allow-drop", action="store_true", help="also drop what is only in the target")
        s.add_argument("--allow-risky", action="store_true", help="also change types that existing values may not fit")
        if name == "diff":
            s.add_argument("--sql", metavar="FILE", help="write the SQL script")
            s.add_argument("--html", metavar="FILE", help="write a report page")
        else:
            s.add_argument("--yes", action="store_true", help="do not ask")
    args = p.parse_args(argv)
    try:
        if args.command == "snapshot":
            data = load(args.source, "SOURCE", args.schema)
            with open(args.output, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            print(f"{len(data['tables'])} tables and {len(data['views'])} views saved to {args.output}")
            return 0
        if args.source == args.target:
            raise Problem("source and target are the same")
        allow = {level for level, on in ((DROP, args.allow_drop), (RISKY, args.allow_risky)) if on}
        if args.command == "apply":
            return apply(args, allow)
        source, target = load(args.source, "SOURCE", args.schema), load(args.target, "TARGET", args.schema)
        changes = compare(source, target)
        print(as_text(changes, source, target, allow))
        for path, make in ((args.sql, as_script), (args.html, as_html)):
            if path:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(make(changes, source, target, allow))
        return 1 if changes else 0
    except Problem as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
