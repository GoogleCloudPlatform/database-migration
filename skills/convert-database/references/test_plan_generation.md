# Test Plan Generation (`test_plan.json`)

Analyze `source.sql` (`source_engine` SQL) and the loaded dependency DDLs
directly to generate a compact JSON test plan (`{entity_dir}/test_plan.json`).

## Analytical Checks Before Planning

1.  **Coverage & Multi-Routine CUTs**:
    -   **Single-routine CUTs**: Plan 2–3 primary happy-path scenarios plus 1–2
        important boundary or branch edge cases where applicable. Omit top-level
        `routines` and per-case `routine`.
    -   **Multi-routine CUTs (e.g., Oracle packages)**: List **every** public
        routine exposed in the specification (each overload separately; omit
        private body-only helpers, which are tested through public callers) in
        top-level `routines`, and cover **every** entry with at least 2 test
        cases per routine (3 when branches/edge cases warrant; 2 for packages
        with >15 routines). Never cover a multi-routine package with only
        package-wide scenarios; each case calls one routine and copies its exact
        `routines` signature into `routine`.
    -   **Non-code CUTs (tables, constraints, indexes, UDTs, sequences,
        synonyms)**: omit `routines` and `routine`, and plan concise DML
        verification cases (`INSERT`/`SELECT`/`UPDATE`/`DELETE`) matching the
        object kind:
        -   **Table**: `INSERT` + `SELECT` verifying column defaults,
            generated/computed columns, data types, partitioning, and round-trip
            values.
        -   **Constraint**: both valid `INSERT`/`UPDATE` (succeeds, confirmed
            with `SELECT`) and violating `INSERT`/`UPDATE`/`DELETE` (raises the
            expected constraint violation; include FK cascade/restrict checks
            when defined).
        -   **Index**: `INSERT` + `SELECT` exercising indexed, expression, or
            filtered (`WHERE`) columns, plus duplicate-key rejection for
            `UNIQUE` indexes.
        -   **UDT / Domain**: create a temporary table or cast/select values of
            the type (and test rejection of an invalid value for domains with
            `CHECK` constraints).
        -   **Sequence**: fetch consecutive values (`NEXTVAL`/`NEXT VALUE FOR` →
            `nextval()`) to verify start, increment, and bounds/cycling.
        -   **Synonym**: query or call through the synonym to verify it resolves
            to the target object.
2.  **Type Defaults & Return Contract Precedence**:
    -   Apply `source_engine` default lengths, precisions, scales, and
        alignment/padding when types (`binary`, `char`, `varchar`,
        `decimal`/`numeric`) omit explicit modifiers.
    -   The declared `RETURNS` type or output column definition is the
        definitive output contract: the engine truncates or coerces wider
        internal `CAST`/`CONVERT` expressions to it.
3.  **Data Constraints & Dependencies**:
    -   Identify foreign keys, unique/`CHECK` constraints, and **every**
        `NOT NULL` column in dependent tables so setup inserts populate all
        required parent rows and `NOT NULL` columns (even if unused by the CUT's
        logic).
4.  **Observable Behavior Only**:
    -   Focus strictly on observable functional behavior; never comment on code
        style or anti-patterns.
    -   Express error-handling outcomes via observable state changes, status
        flags, or expected error codes rather than brittle full exception
        message prose (`common_invariants.md`).

## Output Schema

```json
{
  "routines": ["PKG.PROC_A(NUMBER)", "PKG.PROC_B(NUMBER, VARCHAR2)"],
  "test_case_descriptions": [
    {
      "name": "Short_Descriptive_Name_No_Spaces",
      "description": "One-sentence summary of the business logic verified.",
      "setup": "Concrete initial rows (incl. FK parents & NOT NULL cols) and hardcoded inputs.",
      "expected": "Exact return value, output params, final rows, or error code.",
      "routine": "PKG.PROC_A(NUMBER)"
    }
  ]
}
```

## Field Rules (Keep Each Field to One Concise Sentence)

1.  **`setup`**:
    -   Specify concrete, hardcoded values (valid hex-only GUIDs for
        `UNIQUEIDENTIFIER`; unambiguous ISO 8601 dates, using day > 12 when
        testing date-format parsing), satisfying all FK, `NOT NULL`, unique, and
        `CHECK` constraints.
2.  **`expected`**:
    -   Specify concrete column values and exact return values rather than bare
        row counts. Give raw unescaped string content (`'value'`, not
        `''value''`), applying `source_engine` default lengths/padding and
        return-type truncation.
    -   Prefer logical bounds when dynamic timestamps/durations are involved.
3.  **No Table Constraint Tests (for Code CUTs)**:
    -   When the CUT is a routine, trigger, or view, never plan a case whose
        sole purpose is making a table reject an invalid column length/precision
        or `NOT NULL`/`CHECK`/FK/unique violation — unless the CUT itself
        catches and handles that exception, in which case test the CUT's
        handling. (This restriction does **not** apply when the CUT itself is a
        `CONSTRAINT`, `TABLE`, `UNIQUE INDEX`, or `DOMAIN` UDT.)
