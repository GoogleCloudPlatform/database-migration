# Repair or Adapt PostgreSQL Python Test (`test_target.py`)

Fix **only** the invocation and result-fetching logic (Act block) in an existing
`test_target.py` whose execution against `pg.sql` or `candidate.sql` failed with
`DRIVER_OR_SYNTAX` (based on the `unit_test` `error_message` / `traceback` and
target DDL).

## Rules

1.  Follow all invariants in [common_invariants.md](common_invariants.md): keep
    `def run_test(self, conn):`, `%s` placeholders, and `postgres_version` SQL
    compatibility (when not `"latest"`).
2.  **Never** alter setup data (Arrange), assertions, or expected values
    (Assert), and **never** execute DDL to patch the CUT.
3.  **Common PostgreSQL invocation repairs**:
    -   **Server cursors (`refcursor`)**: read the returned portal name
        (`cursor.fetchone()[0]`) and execute `FETCH ALL FROM "<portal_name>"`
        before committing.
    -   **Table/scalar function vs procedure**: use `SELECT * FROM s.fn(...)`
        for `FUNCTION`s and `CALL s.proc(...)` for `PROCEDURE`s, matching the
        target DDL's `IN`/`OUT`/`INOUT` parameter list.
    -   **`PROCEDURE` transaction termination (`SQLSTATE 2D000`)**: if `CALL`
        failed with `invalid transaction termination` at `COMMIT` or `ROLLBACK`
        (and the test is not testing rollback of caller rows inserted before
        `CALL`), commit setup rows first (`conn.commit()`) and wrap `CALL` in
        `conn.autocommit = True` (`try: ... finally: conn.autocommit = False`;
        if the test calls `conn.rollback()` after `CALL` to discard uncommitted
        branch DML, run `DO $$ BEGIN CALL s.proc(...); ROLLBACK; END $$;` under
        `conn.autocommit = True`).
4.  Output only the complete Python module, with no Markdown fences.
