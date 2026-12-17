# PostgreSQL Conversion Rules (Entities Without a Draft)

Read by the Converter when DMS has no draft of the entity
(`Starting DDL: NONE`): you write the first PostgreSQL DDL from `source.sql`.
Other entities, the converted tests and DMS find the objects by the names below,
so follow them exactly. They match what the DMS converter writes for entities
that have a draft. Check every referenced table, view, column and routine
against the dependency DDLs (`entities/{dep_path}/pg.sql`).

## Names

-   If `context.json` already has a non-empty `draftEntityName`, use that target
    schema and object name (keeping identifiers unquoted unless a reserved word
    or special character requires quoting) instead of deriving the name from
    `source.sql`.
-   All identifiers (schemas, objects, columns, parameters, variables) in lower
    case, unquoted: `"SAMPLE"."EMP_PKG"` → `sample.emp_pkg`, `dbo.usp_CountRows`
    → `dbo.usp_countrows`. Quote only an identifier that is a reserved word or
    that the dependency DDL quotes.
-   Keep the source schema (lower-cased) and always schema-qualify objects:
    `CREATE OR REPLACE FUNCTION sample.fn_x(...)`, `FROM sample.employees`.
-   In routine bodies, qualify a parameter with the routine name where it could
    clash with a column (`WHERE t.id = procedure_4.p_id`).
-   SQL Server: `@name` parameters and variables become `_name` (`@Source` →
    `_source`).

## Object kinds

-   If `context.json` already has a non-empty `draftEntityType`, create that
    PostgreSQL object kind by default (`DATABASE_ENTITY_TYPE_FUNCTION` →
    `FUNCTION`, `DATABASE_ENTITY_TYPE_STORED_PROCEDURE` → `PROCEDURE`,
    `DATABASE_ENTITY_TYPE_VIEW` → `VIEW`,
    `DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW` → `MATERIALIZED VIEW`,
    `DATABASE_ENTITY_TYPE_TRIGGER` → `TRIGGER`, `DATABASE_ENTITY_TYPE_TABLE` →
    `TABLE`, `DATABASE_ENTITY_TYPE_CONSTRAINT` → `ALTER TABLE ...`
    constraint/default, `DATABASE_ENTITY_TYPE_INDEX` → `INDEX`,
    `DATABASE_ENTITY_TYPE_UDT` → `TYPE` or `DOMAIN`,
    `DATABASE_ENTITY_TYPE_SEQUENCE` → `SEQUENCE`, `DATABASE_ENTITY_TYPE_SCHEMA`
    → `SCHEMA`). Exception: when the rules below require another kind for this
    source (e.g. a SQL Server procedure with several result sets →
    `FUNCTION ... RETURNS SETOF refcursor`, or a synonym mapped to a view),
    follow the rules below; the kind you create is recorded as the new
    `draftEntityType`.
-   A function stays a `FUNCTION` and a procedure a `PROCEDURE`
    (`CREATE OR REPLACE`, `LANGUAGE plpgsql`, body in `$$ ... $$`), except a SQL
    Server procedure that returns several result sets, or result sets and a
    return status (see **Procedure result sets and return status** below). For
    Oracle `OUT` parameters on procedures, prefer `INOUT` (works on every
    PostgreSQL version, including <14, and matches DMS).
-   **SQL Server functions**: a scalar function → `RETURNS <type>`; an inline or
    multi-statement table-valued function → `RETURNS TABLE (col type, ...)` with
    the source's column names (lower case) and order, returning the rows with
    `RETURN QUERY`.
-   **Oracle package** → a schema with the package's name, without the owner
    schema (`SAMPLE.EMP_PKG` → `emp_pkg`):
    `CREATE SCHEMA IF NOT EXISTS emp_pkg;`, then every routine of the
    specification and body as `emp_pkg.<routine>`. Overloads stay overloads.
    Package variables have no session state in PostgreSQL: keep their uses
    faithful and add a short comment where they are declared.
-   **Trigger** → a trigger function named like the trigger in the table's
    schema (`sample.dept_name_upper() RETURNS trigger`), then
    `DROP TRIGGER IF EXISTS dept_name_upper ON sample.departments;` and
    `CREATE TRIGGER ... EXECUTE FUNCTION sample.dept_name_upper();`, all in the
    one DDL (applied and committed together).
-   **View** → `CREATE OR REPLACE VIEW schema.name (col1, col2, ...) AS ...`
    with the source's column names (lower case) in the source's order.
-   **Non-code objects** (when DMS has no draft):
    -   **Table**: `CREATE TABLE schema.name (...)` preserving table/column
        names and DMS-compatible column types; translate defaults,
        generated/computed columns (`GENERATED ALWAYS AS (...) STORED`), and
        partitioning to PostgreSQL equivalents.
    -   **Constraint**: `ALTER TABLE schema.table ADD CONSTRAINT name ...` (or
        `ALTER TABLE schema.table ALTER COLUMN col SET DEFAULT ...` /
        `SET NOT NULL` for default/not-null constraints).
    -   **Index**: `CREATE [UNIQUE] INDEX name ON schema.table (...)` (keeping
        expression/partial `WHERE` predicates faithful to `source.sql`).
    -   **UDT / Sequence / Schema / Synonym**: `CREATE TYPE` or `CREATE DOMAIN`,
        `CREATE SEQUENCE`, `CREATE SCHEMA IF NOT EXISTS`; for synonyms (no
        native PostgreSQL synonym), create a `VIEW` or wrapper routine targeting
        the underlying object.
-   **Materialized view** → `DROP MATERIALIZED VIEW IF EXISTS schema.name;` then
    `CREATE MATERIALIZED VIEW schema.name (col1, ...) AS ...`.
-   **Parameter order (`42P13`)**: **never reorder** source parameters to work
    around PostgreSQL's rule that every parameter after one with a `DEFAULT`
    must also have a `DEFAULT` (`SQLSTATE 42P13`). Reordering silently swaps
    positional arguments for callers. Keep the exact source parameter order and
    give trailing required parameter(s) a `DEFAULT`: either `DEFAULT NULL`, or
    (when omitting a required parameter must still raise an error) a sentinel
    default checked at runtime with `RAISE EXCEPTION`.

## Procedure result sets and return status

Follow the DMS converter's calling contract exactly: callers, the converted
tests and other entities' DDLs call the procedure this way. Decide by what the
source procedure does (a `SELECT` that returns rows to the caller, an `EXEC` of
a procedure whose result sets pass through, and `RETURN <value>`):

Source procedure                                                                                                         | PostgreSQL object
:----------------------------------------------------------------------------------------------------------------------- | :----------------
No result set, no `RETURN <value>`                                                                                       | `PROCEDURE`, same parameters
No result set, `RETURN <value>`                                                                                          | `PROCEDURE` + `INOUT return_value integer`
Exactly one result set, no `RETURN <value>`                                                                              | `PROCEDURE` + `INOUT result_set_refcursor refcursor`
Two or more result sets (including passed-through results of called procedures), or any result set with `RETURN <value>` | `FUNCTION ... RETURNS SETOF refcursor`

-   **`INOUT return_value integer`** (no result set): the last parameter (with
    `DEFAULT NULL` only when an earlier parameter has a default). `RETURN n` →
    `return_value := n; RETURN;`. Callers: `CALL schema.proc(args, NULL)` and
    read `return_value` from the returned row.
-   **`INOUT result_set_refcursor refcursor`** (one result set; no `DEFAULT`):
    appended **after** the source parameters, or placed **first** when there are
    no source parameters or a source parameter has a default (it has none
    itself, so it cannot follow a defaulted one). Return the rows with:

    ```sql
    <proc>.result_set_refcursor := NULL;
    OPEN result_set_refcursor FOR SELECT ...;
    ```

    The reset to `NULL` makes PostgreSQL open a new portal on every call, so
    calling the procedure twice in a transaction never fails with
    `DuplicateCursor`. Callers: `CALL schema.proc(args, NULL)` (or the cursor
    first), then `FETCH ALL FROM "<returned portal name>"`.
-   **`FUNCTION ... RETURNS SETOF refcursor`** (several result sets, or result
    sets and a return status), with the source parameters unchanged:

    ```sql
    CREATE OR REPLACE FUNCTION schema.proc(_p INTEGER)
      RETURNS SETOF refcursor
      LANGUAGE plpgsql
      AS $$
        DECLARE
          result_set_refcursor refcursor;
          return_value INTEGER := 0;  -- only with RETURN <value> in the source
        BEGIN
          <<body>> BEGIN
            -- each result set, in source order:
            result_set_refcursor := NULL;
            OPEN result_set_refcursor FOR SELECT ...;
            RETURN NEXT result_set_refcursor;
            -- RETURN n in the source:
            return_value := n;
            EXIT body;
          END;
          -- only with RETURN <value> in the source: the status as a last cursor
          <<return_values>> BEGIN
            result_set_refcursor := 'return_value';
            OPEN result_set_refcursor FOR SELECT return_value;
            RETURN NEXT result_set_refcursor;
          END;
        END;
      $$;
    ```

    Callers: `SELECT * FROM schema.proc(args)`, then fetch each returned portal;
    the status is in the portal named `return_value`.
-   **Calling another converted procedure** keeps its contract: a `PROCEDURE`
    with one result set → declare a local refcursor,
    `CALL schema.callee(args, local_cursor);` and `RETURN NEXT local_cursor;` to
    pass the rows through; a `SETOF refcursor` function →
    `FOR result_set_refcursor IN (SELECT schema.callee(args)) LOOP`,
    `RETURN NEXT` each portal named `<unnamed portal ...>`, and for
    `EXEC @rc = callee` read the `return_value` portal with
    `FETCH result_set_refcursor INTO _rc;` then `CLOSE` it.
-   **Oracle**: a procedure using `DBMS_SQL.RETURN_RESULT(c)` gets an `INOUT`
    refcursor parameter, reset to `NULL` before `OPEN` as above.

## Types

-   Use the column types of the tables' `pg.sql` for values stored in or read
    from them.
-   Oracle: `NUMBER` → `DECIMAL` (`NUMBER(p,s)` → `DECIMAL(p,s)`), `VARCHAR2(n)`
    / `NVARCHAR2(n)` → `VARCHAR(n)` (unsized parameters: `VARCHAR`), `DATE` →
    `TIMESTAMP(0)`, `CLOB` → `TEXT`, `BLOB` / `RAW` → `BYTEA`, `PLS_INTEGER` →
    `INTEGER`, `BOOLEAN` → `BOOLEAN`.
-   SQL Server: `NVARCHAR(n)` / `VARCHAR(n)` → `VARCHAR(n)`, `(MAX)` → `TEXT`,
    `DATETIME` / `DATETIME2` → `TIMESTAMP`, `BIT` → `BOOLEAN` only where the
    tables use it, `MONEY` → `DECIMAL(19,4)`, `UNIQUEIDENTIFIER` → `UUID`.

## Common constructs

-   Oracle `SELECT ... INTO` → `SELECT ... INTO STRICT` (keeps `NO_DATA_FOUND`
    and `TOO_MANY_ROWS`); `FROM dual` is dropped; `seq.NEXTVAL` →
    `nextval('schema.seq')`; `SYSDATE` → `localtimestamp(0)`; `NVL` →
    `coalesce`; `DECODE` → `CASE`; `DBMS_OUTPUT.PUT_LINE` → `RAISE NOTICE`;
    `RAISE_APPLICATION_ERROR(n, msg)` → `RAISE EXCEPTION` keeping the message.
-   Oracle treats `''` as `NULL`; keep that behavior where the code depends on
    it (e.g. wrap string operands of `COALESCE` / `NVL` in `NULLIF(x, '')`,
    including fallback string columns that could hold `''` in PostgreSQL).
-   SQL Server: `ISNULL` → `coalesce`, `GETDATE()` → `localtimestamp`, `+` on
    strings → `||` (or `concat` when `NULL` must not propagate),
    `SET NOCOUNT ON` is dropped, `TOP n` → `LIMIT n`.
-   Keep transaction control (`COMMIT` / `ROLLBACK`) only in procedures, as in
    the source.
