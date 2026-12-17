# Source Python Test Generation (`test_source.py`)

Write a self-contained PEP 249 Python unit test module for `source_engine` using
`source_package` (`pymssql` for `SQLSERVER`, `oracledb` for `ORACLE`), following
every rule in [common_invariants.md](common_invariants.md)
(`def run_test(self, conn):`, no engine branching, no DDL patching, native
Python types, specific exception checks, `cursor.close()`).

## Arrange-Act-Assert Structure

1.  **Arrange (Setup)**:
    -   Open `cursor = conn.cursor()` and insert the test case's setup rows
        using actual schema/table names from `source.sql` and dependency DDLs
        (never placeholder `dbo.` names on non-`dbo` schemas) and ISO 8601 date
        strings.
    -   Never build or execute dynamic SQL (`sp_executesql`, `EXEC('...')`,
        `EXECUTE IMMEDIATE`) in test code.
2.  **Act & Fetch**:
    -   **Views / Materialized Views**: Refresh MVs after setup
        (`DBMS_MVIEW.REFRESH` on Oracle) and `SELECT` with a deterministic
        `ORDER BY`.
    -   **Functions**: `SELECT schema.fn(...)` or
        `SELECT * FROM schema.fn(...)`.
    -   **Triggers**: Execute the triggering `INSERT` / `UPDATE` / `DELETE` on
        the attached table and query resulting table rows.
    -   **Stored Procedures**: Respect parameter modes (`IN`, `OUT`, `INOUT`)
        and driver idioms below.
    -   **Tables**: `INSERT` test rows (including omitting columns with defaults
        or generated/computed values) and `SELECT` with deterministic `ORDER BY`
        to verify stored values.
    -   **Constraints**: Execute valid `INSERT`/`UPDATE` (assert persisted rows
        via `SELECT`) and violating `INSERT`/`UPDATE`/`DELETE` inside
        `assertRaises` checking the engine's specific constraint error; for FKs
        with `ON DELETE`/`ON UPDATE` actions, assert the resulting child rows.
    -   **Indexes**: `INSERT` rows matching (and outside, for filtered indexes)
        the index definition and `SELECT` with `ORDER BY`; for `UNIQUE` indexes,
        also assert duplicate insertion fails with the unique-violation error.
    -   **UDTs / Domains**: Create a temporary table (or cast/select a literal)
        using the type, `INSERT`/`SELECT` valid values, and assert invalid
        domain values fail if the domain has a `CHECK` constraint.
    -   **Sequences**: Fetch consecutive values
        (`SELECT schema.seq.NEXTVAL FROM DUAL` on Oracle;
        `SELECT NEXT VALUE FOR schema.seq` on SQL Server) and assert exact
        values.
    -   **Synonyms**: `SELECT` from or invoke the synonym and assert the
        expected result.
3.  **Assert**:
    -   Assert exact native Python values per `common_invariants.md`.
    -   Never assert exact session user or database names (`USER`,
        `SUSER_SNAME()`, `DB_NAME()`, `SYS_CONTEXT('USERENV', ...)`) — tests run
        in random temporary schemas/databases; assert only non-empty presence.
    -   For `binary`/`varbinary` outputs (`CAST`/`CONVERT`), match
        `source_engine`'s exact default byte length, alignment, and
        zero-padding.

## Driver-Specific Rules (`source_package`)

-   **`pymssql` (`SQLSERVER`)**:
    -   Bind markers: `%s` with a tuple (never `%d`, `?`, or `:name`).
    -   `OUTPUT` / `INOUT` parameters: prefer a T-SQL batch declaring `@out`
        variables, executing `EXEC s.proc ..., @out OUTPUT`, and `SELECT @out`,
        advancing past preceding result sets via `cursor.nextset()`.
    -   Procedures executing `ROLLBACK TRAN` (or changing `@@TRANCOUNT`): commit
        setup rows first and set `conn.autocommit(True)` before calling,
        restoring `conn.autocommit(False)` in `finally:` (unless testing
        rollback of uncommitted caller rows).
-   **`oracledb` (`ORACLE`)**:
    -   Bind variables: `:name` (dict) or `:1`, `:2` (sequence) — **never**
        `%s`, `%d`, or `?`. Omit trailing `;` on SQL statements passed to
        `cursor.execute` (PL/SQL `BEGIN ... END;` blocks keep `END;`).
    -   `OUT` / `IN OUT` parameters: allocate via `cursor.var(...)`, invoke via
        `cursor.callproc` / `cursor.callfunc` or `BEGIN ... END;`, and read via
        `.getvalue()`.
    -   Result sets: `cursor.nextset()` is unsupported; read
        `DBMS_SQL.RETURN_RESULT` cursors via `cursor.getimplicitresults()` and
        `SYS_REFCURSOR` parameters via `cursor.var(oracledb.DB_TYPE_CURSOR)`.
        Oracle `DATE` returns `datetime.datetime`.
    -   `HTP` / `OWA_UTIL`: if `source.sql` calls `HTP.*` or `OWA_UTIL.*`,
        initialize OWA CGI in Arrange (`DECLARE nm OWA.VC_ARR; vl OWA.VC_ARR;
        BEGIN OWA.INIT_CGI_ENV(0, nm, vl); END;`) to avoid `ORA-06502`.

## Output Format

Write only the complete Python module (`import unittest` ...
`class ...(unittest.TestCase): def run_test(self, conn): ...`), with no Markdown
fences.
