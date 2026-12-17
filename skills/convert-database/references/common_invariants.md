# TestGen Verification Invariants & Type Contracts

This document specifies the mandatory invariants, type assertion rules, and PEP
249 contracts for all test generation and conversion tasks.

## 1. Mandatory Invariants (Do Not Violate)

1.  **ABSOLUTE PROHIBITION: NEVER ALTER OR REDEFINE THE CODE UNDER TEST (CUT):**

    -   The target CUT and its dependent schema are ALREADY deployed on the
        database.
    -   NEVER execute DDL statements (`CREATE OR REPLACE FUNCTION/PROCEDURE`,
        `ALTER`, `DROP`, etc.) in the test script to fix, patch, workaround, or
        redefine the CUT.
    -   The test MUST execute against the deployed target CUT verbatim as given.
        If the target CUT has a syntax error, type mismatch, runtime error, or
        defect, the test MUST fail! Patching the CUT in the test invalidates the
        evaluation benchmark.

2.  **ABSOLUTE PROHIBITION: NEVER ALTER ASSERTIONS OR EXPECTED VALUES:**

    -   The source test assertions and expected values represent the IMMUTABLE
        GROUND TRUTH specification.
    -   NEVER inspect the target CUT logic or return expressions and adjust
        expected values to match what the target CUT returns (e.g., NEVER change
        `expected_value = 1` to `2` because the target CUT returns `2`).
    -   If the target CUT returns a value different from what the source test
        expects, KEEP the original expected value verbatim and let the assertion
        fail (`AssertionError`). That is the primary goal of the test.
    -   All assertions (`self.assertEqual`, `self.assertTrue`, etc.) must remain
        100% IDENTICAL in intent and expected values.
    -   Do NOT alter expected outcome values, comparison thresholds, or asserted
        row counts.
    -   Do NOT mask differences: do NOT strip or pad spaces (`.rstrip()`,
        `.strip()`, `.ljust()`), and do NOT alter assertions, patch DDL, or
        type-cast return values to mask CUT behavior.
    -   Do NOT alter setup data (Arrange phase table inserts and values must
        remain identical).
    -   **Only exception: DMS schema changes** (`schema_changes` in
        `dependencies.json`, see `leaf_guidelines.md`). Use the target table and
        column names everywhere (setup, queries, assertions on names). When a
        column's target type changed (e.g. `decimal(10,4)` → `NUMERIC(10,2)`),
        keep the setup values, and recompute only the expected values that
        depend on values stored in that column, as the source logic computes
        them from the values the target type stores (PostgreSQL rounds a numeric
        to its scale). On the line of each recomputed value, add a comment that
        shows the arithmetic and the old value, e.g. `# schema change:
        order_items.unit_cost decimal(10,4) -> NUMERIC(10,2): 2.1234 stored as
        2.12, 2.12 * 3 = 6.36 (was 6.3702)`. If a setup value no longer fits the
        target type (too long, too many digits), change nothing in that case
        except a `# schema change: <value> does not fit <column> <type>` comment
        on the setup line: the case then fails as a test defect. Nothing else
        may change, and never for any other reason.

3.  **STRICT SIGNATURE CONTRACT:**

    -   The test method MUST strictly define `def run_test(self, conn):`.
    -   The connection `conn` is already established (standard PEP 249
        connection).
    -   Do NOT include any cross-engine branching (`if engine == ...`). The test
        is written 100% exclusively for the target engine.

4.  **SINGLE-THREADED AND SHORT:**

    -   NEVER use threads, processes or event loops in a test: no `threading`,
        `multiprocessing`, `subprocess`, `asyncio`, `concurrent.futures`,
        `signal` or `os.fork`. Each test runs in its own short-lived process and
        one connection; concurrency crashes or hangs it.
    -   NEVER sleep longer than 5 seconds (`time.sleep`). Every query has a
        15-second timeout and every test a fixed time limit.
    -   For code that waits or depends on time (e.g. `WAITFOR DELAY`,
        `DBMS_LOCK.SLEEP`, `DBMS_SESSION.SLEEP`), call it with the shortest
        delay its parameters allow (at most a few seconds), measure the elapsed
        time with `time.monotonic()` around the call, and assert it with a
        tolerance (e.g. at least 90% of the requested delay). If the delay is
        fixed in the code and longer than 5 seconds, do not call it; test the
        other paths.
    -   A test that breaks these rules is cut off by the time limit and fails.

## 2. PEP 249 Driver Contracts

-   **Row Counts & DML Side Effects:** NEVER use `cursor.rowcount` to verify row
    counts or affected rows for stored procedures or DML statements. DB-API
    drivers across different database engines implement `cursor.rowcount`
    inconsistently (e.g., PostgreSQL `psycopg` returns `-1` for CALL statements
    per PEP 249). Always verify row counts and side effects by executing a
    dedicated `SELECT COUNT(*) FROM dbo.table WHERE ...` query.
-   **Parameter Placeholders:** Match the active DB-API driver's placeholder
    style:
    -   PostgreSQL (`psycopg`) and SQL Server (`pymssql`): always use `%s`
        format placeholders with tuple arguments (e.g.,
        `cursor.execute("SELECT * FROM dbo.func(%s, %s)", (val1, val2))`); NEVER
        use `%d`, `%f`, `?`, or `:name` markers.
    -   Oracle (`oracledb`): always use named (`:name`, with a dict) or numeric
        (`:1`, `:2`, with a sequence) bind variables; NEVER use `%s`, `%d`, or
        `?` markers.
-   **Expected Database Errors:** When asserting that a call raises a database
    error (`with self.assertRaises(...) as ctx:`), NEVER accept bare
    `DatabaseError` alone — unrelated failures such as missing tables/functions
    (`42P01`, `42883`, `ORA-00942`) or syntax errors inherit from
    `DatabaseError` and would pass falsely. Always assert the expected error
    code/SQLSTATE or message as well (e.g., `ctx.exception.sqlstate` on
    `psycopg`, `ORA-xxxxx` / message substring on `oracledb`, or error number /
    message substring on `pymssql`).
-   **Anonymous Column Names:** When verifying result sets, assert actual row
    data values (`self.assertEqual(row, (1, 2))`). NEVER assert
    `cursor.description` column names for unaliased expressions (e.g.
    `SELECT 1 AS a, 2;`), as different database engines assign dialect-specific
    default names for anonymous columns (e.g., SQL Server uses `""` while
    PostgreSQL uses `"?column?"`).
-   **Cursor Closure:** Always close cursors when finished: `cursor.close()`.

## 3. Type Assertions by Data Type

-   **Primitive Types (Strings, Integers, Booleans, Floats):** Exact verbatim
    match (`self.assertEqual(actual, expected)`). Never alter whitespace or
    casing. For 32-bit floats with binary noise, round to precision before exact
    assertion (`self.assertEqual(round(actual, 4), 1.2345)`).
-   **XML Documents:** Assert canonical XML equivalence using
    `xml.etree.ElementTree`: `self.assertEqual(ET.canonicalize(actual,
    strip_text=True), ET.canonicalize(expected, strip_text=True))` You MUST
    ALWAYS pass `strip_text=True` on BOTH `actual` and `expected` to eliminate
    false formatting mismatches.
-   **JSON Documents:** Assert parsed object equivalence using `json`:
    `self.assertEqual(json.loads(actual), json.loads(expected))`
-   **Dates, Times & Timestamps:** Format SQL/plan date and timestamp literals
    strictly in ISO 8601 (`YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`). In Python
    assertions, the driver returns native `datetime.date`, `datetime.time`, or
    `datetime.datetime` objects — do NOT convert `actual` to `str()`. Assert
    directly against the native expected object (`self.assertEqual(actual,
    datetime.datetime(2026, 9, 10, 14, 30, 0, 123456))`).
-   **UUIDs / Identifiers:** The driver returns native `uuid.UUID`. Assert
    directly without `str()`: `self.assertEqual(actual,
    uuid.UUID('11111111-2222-3333-4444-555566667777'))`.
-   **Exact Numerics & Currency:** PostgreSQL `NUMERIC`/`DECIMAL` returns native
    `decimal.Decimal` in `psycopg` (even when `oracledb` returns `int` for
    integer-valued `NUMBER` columns). Assert directly without `str()`
    (`self.assertEqual(actual, decimal.Decimal('123.45'))`), and never restrict
    `assertIsInstance` to `int` alone on `NUMBER`/`NUMERIC`/`DECIMAL` columns
    (use `(int, decimal.Decimal)` if checking type).
-   **Binary Data:** The driver returns native `bytes`. Assert directly:
    `self.assertEqual(actual, b'\x01\x02\x03')`.
