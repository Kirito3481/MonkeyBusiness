"""Player data storage: one SQLite file (db.sqlite3), used through the calls the modules already
made on TinyDB.

    get_db().table("iidx_profile").get(where("card") == cid)
    get_db().table("iidx_scores_best").upsert(score, (where("iidx_id") == i) & (where("music_id") == m))

Why not TinyDB any more: it parsed the whole db.json for every get/search and rewrote the whole
file for every insert/upsert, so every request slowed down as the file grew (0.2 - 0.6 s per call
at 43 MB, tens of seconds for one IIDX score save at 68 MB). Here a call reads or writes only the
documents it concerns.

How it is stored: one SQL table per former TinyDB table, one row per document:

    doc_id INTEGER PRIMARY KEY   the TinyDB document id (DDR's ghostid is one of these)
    doc    TEXT                  the document as JSON

A query is answered in two steps. SQLite picks candidate rows with json_extract(), then the
condition is checked again in Python on the decoded document. The second step decides, so the
result is what TinyDB returned; the first only has to leave no match out. Fields a query compares
with == get an index the first time that combination of fields is asked for.

Different from TinyDB on purpose:
  - documents come in the order of their ids, and the id of a removed document is not given out again
  - comparing what cannot be ordered (3 < "a") is no match instead of a TypeError
  - what search() returns is a copy: changing it does not change what the next search() returns

A db.json found without a db.sqlite3 (or next to one that holds nothing yet) is imported once at
startup (import_json) and left untouched.

While it is open there are also db.sqlite3-wal and -shm. What they hold is folded into db.sqlite3 a
second after a write and when the program ends, so the one file is the whole database.

    python core_database.py info              tables and row counts
    python core_database.py export [file]     write the data as a TinyDB style json file
    python core_database.py import <file>     build db.sqlite3 from such a file
"""

import atexit
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager

DB_FILE = "db.sqlite3"
LEGACY_JSON_FILE = "db.json"

# An index is made per combination of fields compared with ==. A table is asked in a handful of
# ways; the limit only keeps an unusual caller (the web api takes any field) from piling them up.
MAX_AUTO_INDEXES = 24
# Writes go to db.sqlite3-wal first. This long after a write they are folded into db.sqlite3 itself, so that
# the one file holds everything even when the server is not shut down but killed (a closed console window).
CHECKPOINT_DELAY = 1.0

# AUTOINCREMENT: the id of a removed document is never given to a new one (TinyDB did not reuse
# ids while it ran either), so a stored reference such as DDR's ghostid cannot end up on another play.
_COLUMNS = "doc_id INTEGER PRIMARY KEY AUTOINCREMENT, doc TEXT NOT NULL"

_NO_SQL = object()
_SAFE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SAFE_TABLE = re.compile(r"[A-Za-z0-9_]+\Z")
_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


# NaN and Infinity are not JSON. SQLite reads text holding them from 3.42 on; one such document in an older
# SQLite would break every query on its table, so there it is refused when it is written instead.
_NAN_OK = sqlite3.sqlite_version_info >= (3, 42, 0)


def _dumps(document):
    try:
        return json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=_NAN_OK)
    except ValueError as e:
        if "JSON compliant" in str(e):
            raise ValueError(
                f"{e}: NaN and Infinity cannot be stored with SQLite {sqlite3.sqlite_version} (3.42 or newer can)"
            ) from None
        raise


def _sql_value(value):
    """value as something SQLite compares the way Python does, or _NO_SQL."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if _INT64_MIN <= value <= _INT64_MAX else _NO_SQL
    if isinstance(value, float):
        return value if math.isfinite(value) else _NO_SQL
    if isinstance(value, str):
        if "\x00" in value:
            return _NO_SQL
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate cannot be bound
            return _NO_SQL
        return value
    return _NO_SQL


class Condition:
    """What a comparison on a Query gives: called with a document it says whether the document
    matches. Combine with & | ~. `sql` (with `params`) is a WHERE clause that is true for every
    matching document and possibly for more; None when there is none."""

    __slots__ = ("_test", "sql", "params", "eq_fields", "range_fields")

    def __init__(self, test, sql=None, params=(), eq_fields=frozenset(), range_fields=frozenset()):
        self._test = test
        self.sql = sql
        self.params = tuple(params)
        self.eq_fields = eq_fields  # paths compared with == in every branch of an AND
        self.range_fields = range_fields  # paths compared with < <= > >= there

    def __call__(self, document):
        return self._test(document)

    def __and__(self, other):
        a, b = self._test, other._test
        if self.sql and other.sql:
            sql, params = f"({self.sql}) AND ({other.sql})", self.params + other.params
        elif self.sql:  # one side alone still leaves no match out
            sql, params = self.sql, self.params
        else:
            sql, params = other.sql, other.params
        return Condition(
            lambda document: a(document) and b(document),
            sql,
            params,
            self.eq_fields | other.eq_fields,
            self.range_fields | other.range_fields,
        )

    def __or__(self, other):
        a, b = self._test, other._test
        if self.sql and other.sql:
            sql, params = f"({self.sql}) OR ({other.sql})", self.params + other.params
        else:
            sql, params = None, ()
        return Condition(lambda document: a(document) or b(document), sql, params)

    def __invert__(self):
        a = self._test
        return Condition(lambda document: not a(document))


class Query:
    """A field of a document: where("card"), Query().card or Query()["card"]; a further
    .name / ["name"] goes into a nested dict. Comparing it gives a Condition."""

    __slots__ = ("_path",)

    def __init__(self, path=()):
        self._path = tuple(path)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return Query(self._path + (name,))

    def __getitem__(self, name):
        return Query(self._path + (name,))

    __hash__ = None  # == builds a Condition, so a Query cannot be a dict key

    # -- helpers ---------------------------------------------------------------------------

    def _json_path(self):
        """The field as a JSON path SQLite understands, or None (then Python does all the work)."""
        if not self._path or not all(isinstance(p, str) and _SAFE_KEY.match(p) for p in self._path):
            return None
        return "$." + ".".join(self._path)

    def _condition(self, test, sql=None, params=(), eq=False, rng=False):
        if not self._path:
            raise ValueError("Query has no path")
        path = self._path

        def run(document):
            value = document
            try:
                for part in path:
                    value = value[part]
            except (KeyError, TypeError, IndexError):
                return False  # a document without the field never matches, also not with !=
            try:
                return bool(test(value))
            except TypeError:  # 3 < "a": not comparable is not a match
                return False

        field = ".".join(path) if sql else None
        return Condition(
            run,
            sql,
            params,
            frozenset([field]) if eq and sql else frozenset(),
            frozenset([field]) if rng and sql else frozenset(),
        )

    def _compare(self, op, python_test, rhs, eq=False):
        json_path, value = self._json_path(), _sql_value(rhs)
        if json_path is None or value is _NO_SQL:
            return self._condition(python_test)
        return self._condition(python_test, f"json_extract(doc,'{json_path}') {op} ?", (value,), eq=eq, rng=not eq)

    # -- comparisons -----------------------------------------------------------------------

    def __eq__(self, rhs):
        return self._compare("=", lambda value: value == rhs, rhs, eq=True)

    def __ne__(self, rhs):
        json_path, value = self._json_path(), _sql_value(rhs)
        if json_path is None or value is _NO_SQL:
            return self._condition(lambda v: v != rhs)
        # a list or dict comes out of json_extract as its JSON text, which could equal a string rhs
        sql = (
            f"json_type(doc,'{json_path}') IS NOT NULL AND "
            f"(json_extract(doc,'{json_path}') IS NOT ? OR json_type(doc,'{json_path}') IN ('array','object'))"
        )
        return self._condition(lambda v: v != rhs, sql, (value,))

    def __lt__(self, rhs):
        return self._compare("<", lambda value: value < rhs, rhs)

    def __le__(self, rhs):
        return self._compare("<=", lambda value: value <= rhs, rhs)

    def __gt__(self, rhs):
        return self._compare(">", lambda value: value > rhs, rhs)

    def __ge__(self, rhs):
        return self._compare(">=", lambda value: value >= rhs, rhs)

    def exists(self):
        json_path = self._json_path()
        sql = f"json_type(doc,'{json_path}') IS NOT NULL" if json_path else None
        return self._condition(lambda value: True, sql)

    def one_of(self, items):
        items = list(items)
        json_path, values = self._json_path(), [_sql_value(item) for item in items]
        if json_path is None or not items or len(items) > 500 or any(v is _NO_SQL for v in values):
            return self._condition(lambda value: value in items)
        marks = ",".join("?" * len(values))
        return self._condition(lambda value: value in items, f"json_extract(doc,'{json_path}') IN ({marks})", values)

    def test(self, func, *args):
        return self._condition(lambda value: func(value, *args))

    def matches(self, regex, flags=0):
        return self._condition(lambda value: re.match(regex, value, flags) is not None)

    def search(self, regex, flags=0):
        return self._condition(lambda value: re.search(regex, value, flags) is not None)


def where(key):
    return Query((key,))


class Document(dict):
    """A stored document with its id. upsert() of a Document updates that id, whatever the query."""

    def __init__(self, value, doc_id):
        super().__init__(value)
        self.doc_id = doc_id


class Table:
    def __init__(self, database, name):
        if not _SAFE_TABLE.match(name):
            raise ValueError(f"table name {name!r}: only letters, digits and _ are allowed")
        self._db = database
        self.name = name
        self._sql_name = f'"{name}"'
        self._indexes = None  # names of the indexes this table has, read when first needed
        with database._lock:
            database._conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._sql_name} ({_COLUMNS})"
            )

    # -- reading ---------------------------------------------------------------------------

    def _index_for(self, cond):
        """Make sure the fields cond compares with == have an index (one per combination)."""
        if cond.eq_fields:
            fields = sorted(cond.eq_fields)
        elif len(cond.range_fields) == 1:
            fields = list(cond.range_fields)
        else:
            return
        name = f"ix:{self.name}:{','.join(fields)}"
        if self._indexes is None:
            self._indexes = {
                row[0]
                for row in self._db._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (self.name,)
                )
            }
        if name in self._indexes or len(self._indexes) >= MAX_AUTO_INDEXES:
            return
        columns = ", ".join(f"json_extract(doc,'$.{field}')" for field in fields)
        self._db._conn.execute(f'CREATE INDEX IF NOT EXISTS "{name}" ON {self._sql_name} ({columns})')
        self._indexes.add(name)

    def _matching(self, cond, first_only=False):
        """Documents matching cond (all of them for None), in doc_id order."""
        if cond is not None and not isinstance(cond, Condition):
            if not callable(cond):
                raise TypeError(f"expected a query such as where('key') == value, got {type(cond).__name__}")
            cond = Condition(cond)  # any function of a document will do, it just cannot use an index
        with self._db._lock:
            if cond is None or cond.sql is None:
                cursor = self._db._conn.execute(f"SELECT doc_id, doc FROM {self._sql_name} ORDER BY doc_id")
            else:
                self._index_for(cond)
                cursor = self._db._conn.execute(
                    f"SELECT doc_id, doc FROM {self._sql_name} WHERE {cond.sql} ORDER BY doc_id", cond.params
                )
            found = []
            try:
                for doc_id, text in cursor:
                    document = json.loads(text)
                    if cond is None or cond(document):
                        found.append(Document(document, doc_id))
                        if first_only:
                            break
            finally:
                cursor.close()
            return found

    def _by_id(self, doc_id):
        with self._db._lock:
            row = self._db._conn.execute(f"SELECT doc FROM {self._sql_name} WHERE doc_id = ?", (doc_id,)).fetchone()
        return None if row is None else Document(json.loads(row[0]), doc_id)

    def all(self):
        return self._matching(None)

    def search(self, cond):
        return self._matching(cond)

    def get(self, cond=None, doc_id=None, doc_ids=None):
        if doc_id is not None:
            return self._by_id(doc_id)
        if doc_ids is not None:
            return [document for document in map(self._by_id, sorted(set(doc_ids))) if document is not None]
        if cond is None:
            raise RuntimeError("You have to pass either cond or doc_id or doc_ids")
        found = self._matching(cond, first_only=True)
        return found[0] if found else None

    def contains(self, cond=None, doc_id=None):
        if doc_id is not None:
            return self._by_id(doc_id) is not None
        if cond is None:
            raise RuntimeError("You have to pass either cond or doc_id")
        return self.get(cond) is not None

    def count(self, cond):
        return len(self._matching(cond))

    def __len__(self):
        with self._db._lock:
            return self._db._conn.execute(f"SELECT COUNT(*) FROM {self._sql_name}").fetchone()[0]

    def __iter__(self):
        return iter(self.all())

    # -- writing ---------------------------------------------------------------------------

    def insert(self, document):
        if not isinstance(document, Mapping):
            raise ValueError("Document is not a Mapping")
        text = _dumps(dict(document))
        with self._db.transaction():
            if isinstance(document, Document):
                try:
                    self._db._conn.execute(
                        f"INSERT INTO {self._sql_name} (doc_id, doc) VALUES (?, ?)", (document.doc_id, text)
                    )
                except sqlite3.IntegrityError:
                    raise ValueError(f"Document with ID {document.doc_id} already exists") from None
                return document.doc_id
            return self._db._conn.execute(f"INSERT INTO {self._sql_name} (doc) VALUES (?)", (text,)).lastrowid

    def insert_multiple(self, documents):
        with self._db.transaction():
            return [self.insert(document) for document in documents]

    def _apply(self, fields, document):
        """Change document the way update() is asked to and store it."""
        if callable(fields):
            fields(document)
        else:
            document.update(fields)
        self._db._conn.execute(
            f"UPDATE {self._sql_name} SET doc = ? WHERE doc_id = ?", (_dumps(dict(document)), document.doc_id)
        )

    def update(self, fields, cond=None, doc_ids=None):
        """Merge fields (a dict, or a function changing the document) into the documents with
        these ids (ids that do not exist are skipped), else into those matching cond, else into all.
        Returns the ids changed."""
        with self._db.transaction():
            if doc_ids is not None:
                documents = [document for document in map(self._by_id, doc_ids) if document is not None]
            else:
                documents = self._matching(cond)
            for document in documents:
                self._apply(fields, document)
            return [document.doc_id for document in documents]

    def upsert(self, document, cond=None):
        """Update the documents matching cond with document, or insert it when there is none.
        A Document (something read from a table) is matched by its own id instead of by cond."""
        doc_ids = [document.doc_id] if isinstance(document, Document) else None
        if doc_ids is None and cond is None:
            raise ValueError("If you don't specify a search query, you must specify a doc_id. Hint: use a Document.")
        with self._db.transaction():
            return self.update(document, cond, doc_ids) or [self.insert(document)]

    def remove(self, cond=None, doc_ids=None):
        with self._db.transaction():
            if doc_ids is not None:
                removed = [doc_id for doc_id in doc_ids if self._by_id(doc_id) is not None]
            elif cond is not None:
                removed = [document.doc_id for document in self._matching(cond)]
            else:
                raise RuntimeError("Use truncate() to remove all documents")
            self._db._conn.executemany(
                f"DELETE FROM {self._sql_name} WHERE doc_id = ?", [(doc_id,) for doc_id in removed]
            )
            return removed

    def truncate(self):
        """Remove every document. Ids start again at 1, as they did with TinyDB."""
        with self._db.transaction():
            self._db._conn.execute(f"DELETE FROM {self._sql_name}")
            self._db._conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (self.name,))


class Database:
    def __init__(self, path=DB_FILE):
        self.path = path
        self._lock = threading.RLock()
        self._tables = {}
        self._depth = 0
        self._timer = None
        self._closed = False
        # handlers run on the event loop thread; the lock covers anything that does not
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        try:
            self._conn.execute("SELECT json_extract('{\"a\":1}', '$.a'), json_type('{\"a\":1}', '$.a')").fetchone()
            self._conn.execute("PRAGMA busy_timeout = 5000")
            # WAL + NORMAL: a write is an append without waiting for the disk, and a crash or power
            # loss cannot leave a half written file (at worst the last moments of writes are missing)
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.DatabaseError as e:
            self._conn.close()
            if "no such function" in str(e):
                raise RuntimeError(
                    f"The SQLite of this Python ({sqlite3.sqlite_version}) has no JSON functions; use a newer Python."
                ) from e
            raise RuntimeError(
                f"{path} cannot be used as the database ({e}). If it is a db.json from an older version: "
                f"start the server with it in this folder, or run: python core_database.py import <file>"
            ) from e

    def table(self, name):
        with self._lock:
            table = self._tables.get(name)
            if table is None:
                table = self._tables[name] = Table(self, name)
            return table

    def tables(self):
        """Names of the tables that hold at least one document."""
        with self._lock:
            names = [
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            return {
                name for name in names if self._conn.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() is not None
            }

    def drop_table(self, name):
        if not _SAFE_TABLE.match(name):
            raise ValueError(f"table name {name!r}: only letters, digits and _ are allowed")
        with self.transaction():
            self._conn.execute(f'DROP TABLE IF EXISTS "{name}"')
            self._tables.pop(name, None)

    def drop_tables(self):
        for name in list(self.tables() | set(self._tables)):
            self.drop_table(name)

    @contextmanager
    def transaction(self):
        """Everything written inside is stored together or, after an exception, not at all.
        Also what makes many writes in a row fast (import scripts)."""
        with self._lock:
            if self._depth == 0:
                self._conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._conn.execute("ROLLBACK")
                    # a table or index made in there is gone again
                    self._tables.clear()
                raise
            else:
                self._depth -= 1
                if self._depth == 0:
                    try:
                        self._conn.execute("COMMIT")
                    except BaseException:  # disk full, ...: do not leave the connection inside a transaction
                        if self._conn.in_transaction:
                            self._conn.execute("ROLLBACK")
                        self._tables.clear()
                        raise
                    if self._timer is None:
                        self._timer = threading.Timer(CHECKPOINT_DELAY, self._checkpoint)
                        self._timer.daemon = True
                        self._timer.start()

    def _checkpoint(self):
        with self._lock:
            self._timer = None
            if not self._closed:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
                except sqlite3.Error:
                    pass  # another process is in the way; the next write tries again

    def backup(self, path=None):
        """A consistent copy of the database in another file, also while the server is running.
        Without a path: db_<time>.sqlite3 next to the database. Never overwrites; returns the path."""
        if path is None:
            stem = os.path.join(os.path.dirname(self.path), f"db_{round(time.time())}")
            path, n = stem + ".sqlite3", 1
            while os.path.exists(path):
                n += 1
                path = f"{stem}_{n}.sqlite3"
        elif os.path.exists(path):
            raise FileExistsError(f"{path} already exists")
        with self._lock:
            target = sqlite3.connect(path)
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return path

    def compact(self):
        """Give the space of removed documents back to the file system."""
        with self._lock:
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def export_json(self, path):
        """Write everything as a TinyDB style json file: {table: {doc_id: document}}."""
        data = {}
        with self._lock:
            for name in sorted(self.tables()):
                data[name] = {str(document.doc_id): dict(document) for document in self.table(name).all()}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        return {name: len(documents) for name, documents in data.items()}

    def close(self):
        """Fold everything into the one file (db.sqlite3-wal and -shm go away) and close it."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
            try:
                self._conn.execute("PRAGMA optimize")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            except sqlite3.Error:
                pass
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _same(a, b):
    """a == b, except that 1, 1.0 and True differ, key order counts and NaN equals NaN."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same(value, b[key]) for key, value in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return a == b or (a != a and b != b)


def import_json(json_path, db_path, log=print, replace=False):
    """Build db_path from a TinyDB json file, keeping every document id. The new file is put in
    place only after every document has been read back from it and compared with the json;
    json_path is not changed. Returns {table: number of documents}."""
    if os.path.exists(db_path) and not replace:
        raise FileExistsError(f"{db_path} already exists")
    started = time.perf_counter()
    if os.path.getsize(json_path) == 0:
        data = {}  # what TinyDB leaves behind before the first write
    else:
        with open(json_path, encoding="utf-8") as f:
            try:
                data = json.load(f)
            except ValueError as e:
                raise ValueError(f"{json_path} cannot be read ({e}); nothing was imported") from None
    if not isinstance(data, dict):
        raise ValueError(f"{json_path} is not a TinyDB file (expected an object of tables)")

    tables = {}
    for name, documents in data.items():
        if not _SAFE_TABLE.match(name):
            raise ValueError(f"{json_path}: table name {name!r} cannot be imported")
        if not isinstance(documents, dict):
            raise ValueError(f"{json_path}: table {name!r} is not an object of documents")
        by_id = {}
        for doc_id, document in documents.items():
            if not isinstance(document, dict):
                raise ValueError(f"{json_path}: {name}[{doc_id}] is not a document")
            if int(doc_id) in by_id:
                raise ValueError(f"{json_path}: {name} has the document id {int(doc_id)} twice")
            by_id[int(doc_id)] = document
        tables[name] = by_id
    if os.path.exists(db_path) and not any(tables.values()):
        return {}  # nothing in the json to replace an existing (empty) database with

    building = db_path + ".importing"
    for leftover in (building, building + "-journal", building + "-wal", building + "-shm"):
        if os.path.exists(leftover):
            os.remove(leftover)
    conn = sqlite3.connect(building, isolation_level=None)
    try:
        conn.execute("BEGIN")
        for name, by_id in tables.items():
            conn.execute(f'CREATE TABLE "{name}" ({_COLUMNS})')
            conn.executemany(
                f'INSERT INTO "{name}" (doc_id, doc) VALUES (?, ?)',
                ((doc_id, _dumps(document)) for doc_id, document in sorted(by_id.items())),
            )
        conn.execute("COMMIT")
        # read everything back from the new file and compare it with the json before the file is trusted
        for name, by_id in tables.items():
            stored = conn.execute(f'SELECT doc_id, doc FROM "{name}" ORDER BY doc_id').fetchall()
            if [doc_id for doc_id, _ in stored] != sorted(by_id):
                raise RuntimeError(f"import of {json_path}: table {name} does not have the same document ids")
            for doc_id, text in stored:
                if not _same(json.loads(text), by_id[doc_id]):
                    raise RuntimeError(f"import of {json_path}: {name}[{doc_id}] does not read back as it was")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"import of {json_path}: integrity check of the new database failed")
    except BaseException:
        conn.close()
        if os.path.exists(building):
            os.remove(building)
        raise
    conn.close()
    for leftover in (db_path + "-wal", db_path + "-shm"):  # of the database being replaced
        if os.path.exists(leftover):
            os.remove(leftover)
    os.replace(building, db_path)

    counts = {name: len(by_id) for name, by_id in tables.items()}
    if log:
        log(f"Imported {json_path} into {db_path}:")
        for name, count in sorted(counts.items()):
            log(f"  {name}: {count}")
        log(
            f"  {sum(counts.values())} documents in {len(counts)} tables, every one read back and compared, "
            f"{time.perf_counter() - started:.1f} s"
        )
        log(f"  {json_path} was not changed. It is no longer read; keep it as a backup.")
    return counts


def _without_documents(db_path):
    """True when there is no database at db_path, or one that holds no document at all."""
    if not os.path.exists(db_path):
        return True
    db = Database(db_path)
    try:
        return not db.tables()
    finally:
        db.close()


_db = None
_db_lock = threading.Lock()


def get_db():
    global _db
    if _db is None:
        with _db_lock:
            if _db is None:
                # a db.json from before SQLite is taken over once: when there is no database yet (or only
                # an empty one, from a start before db.json was copied here)
                if os.path.exists(LEGACY_JSON_FILE) and _without_documents(DB_FILE):
                    import_json(LEGACY_JSON_FILE, DB_FILE, replace=True)
                _db = Database(DB_FILE)
                atexit.register(_db.close)
    return _db


def _main(argv):
    command = argv[1] if len(argv) > 1 else "info"
    if command == "info":
        if not os.path.exists(DB_FILE):
            raise SystemExit(f"{DB_FILE} not found in {os.getcwd()}")
        with Database(DB_FILE) as db:
            for name in sorted(db.tables()):
                print(f"{name}: {len(db.table(name))}")
    elif command == "export":
        if not os.path.exists(DB_FILE):
            raise SystemExit(f"{DB_FILE} not found in {os.getcwd()}")
        target = argv[2] if len(argv) > 2 else f"db_export_{round(time.time())}.json"
        with Database(DB_FILE) as db:
            counts = db.export_json(target)
        print(f"{sum(counts.values())} documents in {len(counts)} tables written to {target}")
    elif command == "import" and len(argv) > 2:
        if os.path.exists(DB_FILE):
            kept = f"{DB_FILE}.{round(time.time())}.bak"
            with Database(DB_FILE) as db:  # folds the -wal file in before the file is moved
                db._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            os.replace(DB_FILE, kept)
            print(f"The existing {DB_FILE} was kept as {kept}")
        import_json(argv[2], DB_FILE)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    _main(sys.argv)
