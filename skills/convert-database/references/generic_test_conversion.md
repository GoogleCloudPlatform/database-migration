# PostgreSQL Python Test Conversion Rules

Convert each passed source Python unit test (`test_source.py`, written for
`source_engine` / `source_package`) into an equivalent PostgreSQL (`psycopg`)
unit test (`test_target.py`) aligned with the target Code Under Test (`pg.sql`,
or `candidate.sql` when `target_ddl_type == "CANDIDATE"`).

## Mandatory Conversion Rules

Follow all invariants, placeholder styles (`%s` on `psycopg`), exception
specificity, and native type assertions in
[common_invariants.md](common_invariants.md):

1.  **Never alter or redefine the CUT**: Never execute DDL in the test to patch
    or redefine the target CUT; if the CUT is broken, let the test fail.
2.  **Preserve setup data, assertions, and expected values**: Source setup rows
    and expected outcomes are ground truth (converting SQL syntax/identifiers,
    mapping source `BIT` `0`/`1` to PostgreSQL `BOOLEAN` `False`/`True`, and
    allowing `decimal.Decimal` where `psycopg` returns `NUMERIC`/`DECIMAL` for
    Oracle `NUMBER` columns that returned `int` in `oracledb`). Never strip/pad
    strings or adjust expected values to match buggy CUT output.
3.  **Target PostgreSQL version compatibility**: When `postgres_version` is a
    specific major version (not `"latest"`), ensure all SQL in setup,
    invocation, and assertions is compatible with PostgreSQL `postgres_version`.

## Target CUT Invocation & Return Mechanisms (Act Phase)

Compare `pg.sql` (or `candidate.sql`) against `source.sql` to invoke the target
CUT properly:

1.  **Result Sets and Server Cursors**:
    -   `INOUT ... refcursor` parameter: pass a cursor name, read the portal
        name (`cursor.fetchone()[0]`), and run `FETCH ALL FROM "<portal_name>"`.
    -   `RETURNS SETOF refcursor`: call `SELECT * FROM schema.func(...)`, read
        returned portal names, and `FETCH ALL` from each portal in sequence.
    -   `RETURNS TABLE (...)` / `RETURNS SETOF ...`: call
        `SELECT * FROM schema.func(...)` and `cursor.fetchall()` directly.
    -   The connection starts with `autocommit=False`; keep `autocommit=False`
        until all `FETCH ALL` cursor reads finish.
2.  **Procedures with `COMMIT` or `ROLLBACK` (`SQLSTATE 2D000`)**:
    -   PostgreSQL raises `InvalidTransactionTermination` (`2D000`) when a
        `PROCEDURE` (`CALL ...`) executes `COMMIT` or `ROLLBACK` inside an open
        transaction block (`autocommit=False`).
    -   Inspect **both** `source.sql` and the target PostgreSQL DDL: when the
        target is a `PROCEDURE` that executes (or whose `source.sql` executes,
        without `AUTONOMOUS_TRANSACTION`) `COMMIT` or `ROLLBACK`:
        *   **Standard case** (source test does not leave uncommitted caller DML
            open before the call to test `conn.rollback()` isolation): commit
            setup DML first (`conn.commit()`), then set `conn.autocommit = True`
            around `CALL` (`try: conn.autocommit = True; cursor.execute("CALL
            ...") finally: conn.autocommit = False`). Each case runs in its own
            temporary database, dropped afterwards, so committed rows cannot
            leak into another case.
        *   **Caller `conn.rollback()` after a committing procedure** (source
            test calls a procedure with internal `COMMIT;` and then calls
            `conn.rollback()` expecting uncommitted DML from an exception/early
            branch inside the procedure to roll back): commit setup DML first,
            set `conn.autocommit = True`, and execute
            `DO $$ BEGIN CALL schema.proc(...); ROLLBACK; END $$;` so internal
            `COMMIT;` work persists while any uncommitted post-commit work rolls
            back cleanly.
        *   **Autonomous-transaction isolation test** (source test leaves
            uncommitted caller rows open *before* calling the procedure and
            calls `conn.rollback()` afterwards): keep `autocommit=False` and do
            NOT commit caller rows before `CALL`.
3.  **Return Values, Output Parameters, Triggers & Views**:
    -   Check whether output parameters are returned in the `CALL`/`SELECT`
        result tuple (`INOUT`/`OUT`), via a named `refcursor`, or as a scalar
        return value.
    -   For triggers, execute the triggering DML on the attached table and query
        resulting table state; for views / materialized views, refresh MVs with
        `REFRESH MATERIALIZED VIEW` after setup and `SELECT` with deterministic
        `ORDER BY`.
    -   For non-code objects: execute `INSERT`/`SELECT`/`UPDATE`/`DELETE`
        directly against the converted table/constraint/index/synonym (with
        deterministic `ORDER BY`), `SELECT nextval('schema.seq')` for sequences,
        or a `CREATE TEMP TABLE` / cast query for UDTs/domains; map expected
        constraint/unique/FK/NOT-NULL violations to specific PostgreSQL
        SQLSTATEs (`23505`, `23514`, `23503`, `23502`).
4.  **Exception & `SQLERRM` Assertions**:
    -   When converting `assertRaises`, always assert `ctx.exception.sqlstate`
        (e.g., `'42701'`, `'23505'`, or `'P0001'` plus expected message
        substring for `RAISE EXCEPTION`) — never bare
        `assertRaises(psycopg.DatabaseError)`.
    -   When the CUT catches an exception and logs/returns `SQLERRM` /
        `ERROR_MESSAGE()`, replace source-engine error codes (`ORA-xxxxx`,
        `Msg ...`) in output assertions with the equivalent PostgreSQL error
        phrase or non-empty error presence rather than asserting `'ORA-...'` on
        PostgreSQL.

## Output Format

Write only the complete, self-contained Python module
(`class ...(unittest.TestCase): def run_test(self, conn): ...`), with no
Markdown fences.
