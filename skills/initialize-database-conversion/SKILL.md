---
name: initialize-database-conversion
metadata:
  publisher: google
description: >-
  Migrates a SQL Server or Oracle database to Cloud SQL for PostgreSQL or
  AlloyDB for PostgreSQL by creating and initializing a GCP
  DataMigrationService Conversion Workspace: extracts the source schema
  metadata, seeds the workspace from it, and converts the schema and code to
  PostgreSQL with Gemini (unless asked not to use AI or not to convert).
  Use when:
    - Migrating a SQL Server or Oracle database to Cloud SQL for PostgreSQL
      or AlloyDB (heterogeneous migration).
    - Setting up a new database conversion workspace.
    - Seeding a workspace with database schema metadata.
  Don't use for:
    - Transferring a database to Google Cloud on the same engine
      (e.g., SQL Server to Cloud SQL for SQL Server) (use create-migration).
    - Managing database migration jobs (use create-migration).
    - Migrating users, roles and permissions (use migrate-users).
    - Verifying, fixing or changing an existing DMS conversion workspace.
allowed-tools: Bash(gcloud --version) Bash(python3 --version) Bash(gcloud components update *) Bash(python3 -m pip show *) Bash(uname -s) Read
compatibility: >-
  Requires: python3, pyyaml, keyring, pymssql (if converting from SQL server),
  oracledb (if converting from Oracle), gcloud (version >= 596.0.0),
  internet access
---

<!-- disableFinding(LINE_OVER_80) -->

# Create and Initialize a Conversion Workspace

This skill helps you create and initialize a GCP DataMigrationService Conversion
Workspace for the purpose of migrating an Oracle or Sql Server database to Cloud
SQL for PostgreSQL or AlloyDB.

## Strict Operational Rules

*   **NEVER** use file-writing/editing tools or shell commands to create,
    modify, or generate new scripts. The only exception is downloading and
    running the official Google Cloud CLI installer exactly as written in
    [references/prerequisite.md](references/prerequisite.md) ("gcloud is
    missing"), after the user approved it.
*   **NEVER** run arbitrary Python via `-c` or interactive prompts.
*   Execute **ONLY** the pre-bundled scripts provided in the `scripts` folder of
    this skill (see [Skill Directory and Paths](#skill-directory-and-paths)) and
    the commands listed in this document,
    [references/prerequisite.md](references/prerequisite.md), and
    [references/extraction_and_conversion.md](references/extraction_and_conversion.md).
*   Prerequisite install/update commands (see
    [references/prerequisite.md](references/prerequisite.md)) may be run
    **ONLY** after the user explicitly approved them in the current session.

## Skill Directory and Paths

`<skill_dir>` is the absolute path of the directory that contains this
`SKILL.md` file (the path it was loaded from; some agents state it as the
skill's base directory). Fill it in like any other parameter; do not run shell
commands to compute it.

*   The bundled files are inside `<skill_dir>`: the scripts are run as
    `python3 "<skill_dir>/scripts/<script>.py" ...` (exactly as written in the
    skill's commands), and relative links in this document (e.g.,
    [references/prerequisite.md](references/prerequisite.md)) are relative to
    `<skill_dir>`.
*   All other paths (the configuration file, e.g. `dms-conversion.yaml`, the
    search for configuration files, customization files, and the extractor's
    `workspace-init/<YYYYMMDD-HHMMSS>` output folder) are relative to the
    current working directory (the user's workspace), **not** to `<skill_dir>`.
*   **NEVER** `cd` into `<skill_dir>`. Run every command from the current
    working directory, so that the relative paths above keep working.

## Important General guidelines that *SHOULD NEVER BE IGNORED*

1.  If any command (gcloud, python scripts, etc.) returns with an error, a
    failure or unexpected result, then *halt and report*: report it clearly to
    the user and *stop the skill immediately and halt the process*. *Do NOT
    attempt to auto-fix, retry, or proceed to subsequent steps*. Failures
    usually indicate connectivity or configuration issues that require manual
    intervention. **When reporting the error, suggest relevant troubleshooting
    steps (e.g., for connection timeouts, suggest checking if the database is
    running, verifying host/port, and checking firewall/network access; for
    gcloud `unrecognized arguments` errors, suggest updating gcloud).** **The
    only exception** is missing or outdated prerequisites: if a command fails
    with `command not found` (for `gcloud` or `python3`) or
    `ModuleNotFoundError: No module named '<x>'`, follow "2. Fix Prerequisites"
    in [references/prerequisite.md](references/prerequisite.md) for that
    problem. If it is fixed, re-run the failed command once (these errors happen
    before the command did any work); otherwise stop.

2.  Never write back to the user a password value.

3.  **NEVER** ask the user for a database password. Do not attempt to check or
    read password environment variables directly. If an extraction script fails
    with an error indicating that a password must be provided (e.g., "Password
    must be provided..."), notify the user that they must set the password in
    the keyring and stop the skill immediately.

4.  Never construct a command for execution (gcloud, python script, bash script)
    yourself. Only use the commands as they are provided in this document and
    its referenced files under `references/`. You may only set the parameter
    values as specified.

5.  Always get input from the user, unless they choose to use all settings from
    an existing configuration file (see "Load and Update Configuration" in
    [references/configuration.md](references/configuration.md)). If there are
    values loaded from the configuration file and the user did not choose to use
    all of them, show them as the default values but still always ask.

6.  **Long-running commands.** The extractors (metadata queries on the source
    database), the workspace initializer (GCS upload, workspace creation and
    seeding), and the conversion workspace `convert` command can run for many
    minutes (much longer for large databases). Agent shell tools often stop
    commands after a time limit, so run these commands as follows:

    *   If your shell tool can run a command in the background and notify you
        when it finishes (e.g., a `run_in_background` option, or commands that
        are automatically sent to the background), use it. Then wait for the
        completion notification: do **NOT** poll in a loop or use `sleep`. When
        it arrives, read the command's full output.
    *   Otherwise, run the command in the foreground with the longest timeout
        your shell tool allows.
    *   Never wrap the command (e.g., with `nohup`, `&`, `timeout`, or output
        redirection) or change its arguments to change how it runs.
    *   If the command was stopped because of the tool's time limit (or you lost
        track of it), it neither succeeded nor failed: the operation may still
        be running in Google Cloud (or, for an extractor, on the source
        database). Do **NOT** re-run the command. Tell the user that the command
        took longer than the agent could wait, that the operation may still be
        running, and give them the 'Conversion Workspace Console URL' (if it was
        already printed) to check its status. Then **stop the skill**.

7.  **Choice questions.** Use your question tool (if you have one) for a choice
    only when it can show every option in a single question. If it limits the
    number of options and there are more (e.g., the configuration file list or
    the schema list), do **NOT** drop, shorten, group, or split the options
    across several questions. Instead, write all the options as a numbered list
    in a message, and ask the user to reply with the numbers or names of their
    choice (or choices, for a multi-select question).

## Entry point

Orchestrates the whole process: creates the conversion workspace and converts
the schema. This is the default action. You must follow the steps in their exact
order. A failure of one of the steps should halt processing and report back to
the user.

### Options from the user's request

Before starting, determine these two options from the user's request (the
message that started the skill). They are **never asked** as questions:

*   `<use_ai>`: Yes by default (the workspace uses Gemini). No **only** if the
    user explicitly asked not to use AI / Gemini (e.g., "don't use AI", "without
    Gemini", "no AI"). With `<use_ai>` No, the skill does not ask for the Gemini
    processing location, creates the workspace without Gemini auto-conversion,
    and does not enable the Vertex AI API. `<use_ai>` also becomes No if the
    user selects `Don't use Gemini` in "Select Gemini Processing Location".
*   `<convert>`: Yes by default (the workspace is converted right after it is
    created and seeded). No **only** if the user explicitly asked not to convert
    (e.g., "create the workspace but don't convert it"). With `<convert>` No,
    the skill stops after the workspace is created and seeded.

If the request is ambiguous about either option, use the default.

Copy this checklist and track progress:

-   [ ] 1. Welcome and overview
-   [ ] 2. Load configuration
-   [ ] 3. Verify prerequisites (gcloud, python3 and Python packages)
-   [ ] 4. Query schema information
-   [ ] 5. Select schemas for conversion (skipped if `<convert>` is No)
-   [ ] 6. Select Gemini processing location (skipped if `<use_ai>` is No)
-   [ ] 7. Run workspace initializer (Setup GCS bucket, upload, workspace
    creation, and seeding)
-   [ ] 8. Write the extraction report
-   [ ] 9. Provide customizations (skipped if `<convert>` is No)
-   [ ] 10. Convert the workspace (skipped if `<convert>` is No)

**Steps:**

Perform these steps **in order**:

*   **Welcome and Overview**: Display a clear welcome message to the user
    explaining what this skill does:

    1.  Extracts source database schema metadata (tables, views, procedures,
        functions, constraints, types, etc.) from Oracle or SQL Server into JSON
        files and uploads them to a Google Cloud Storage (GCS) bucket.
    2.  Creates a Google Cloud Data Migration Service (DMS) Conversion Workspace
        targeting Cloud SQL for PostgreSQL or AlloyDB and seeds the workspace
        from the uploaded GCS metadata.
    3.  Allows selecting schemas, writes an HTML report of the objects in each
        schema (and whether it is converted) that links to the workspace, and
        applies optional customization rules.
    4.  Runs the automated schema conversion (using Gemini, to minimize manual
        conversion work).

    Adapt the message to `<use_ai>` and `<convert>`: if `<use_ai>` is No, say
    that Gemini will not be used; if `<convert>` is No, say that the workspace
    will be created and seeded but not converted (item 3 then only writes the
    report, and item 4 is omitted).

*   **Load and update configuration**: Read
    [references/configuration.md](references/configuration.md) and follow "Load
    and Update Configuration" to get all parameters. Let the result be
    `<config>`, `<config_path>`, and `<use_all_settings>`.

*   **Verify prerequisites**: Read
    [references/prerequisite.md](references/prerequisite.md) and follow it,
    starting at "1. Verify Prerequisites", with `<db_type>` set to
    `<config.db_type>`. It verifies gcloud, python3 and the Python packages
    required for that source database type only, and offers to install or update
    whatever is missing (only with the user's approval). Continue only if it
    reports that all prerequisites are met; otherwise **stop the skill**.

*   **Query schema information**: Read
    [references/extraction_and_conversion.md](references/extraction_and_conversion.md)
    and follow "Query Schema Information" with `<config>`. Get back
    `<output_dir_path>`.

*   **Determine Workspace Name**:

    *   Ask the user for the workspace name, and store it as `<workspace_name>`.
        It must start with a letter, contain only letters, numbers, spaces and
        hyphens, and be at most 60 characters long. If it does not, explain
        these rules and ask again. Do not change the name yourself.

*   **Select schemas**: If `<convert>` is Yes, follow "Select Schemas" in
    [references/extraction_and_conversion.md](references/extraction_and_conversion.md)
    with `<output_dir_path>`. Keep the returned `<global_filter>` and
    `<selected_schemas>`. If `<convert>` is No, skip it.

*   **Select Gemini processing location**: If `<use_ai>` is Yes, follow "Select
    Gemini Processing Location" in
    [references/configuration.md](references/configuration.md) with `<config>`,
    `<config_path>`, and `<use_all_settings>`. Get back
    `<ai_processing_location>` and `<use_ai>` (the user may choose
    `Don't use Gemini` there, which sets `<use_ai>` to No for the rest of the
    skill). If `<use_ai>` is No, skip it.

*   **Run workspace initializer**:

    *   Verify that `<config_path>`, `<workspace_name>`, `<output_dir_path>`,
        `<global_filter>` (when `<convert>` is Yes), and
        `<ai_processing_location>` (when `<use_ai>` is Yes) do not contain a
        single quote `'` or control characters; if any does, report the error
        and **stop the skill**.

    *   Construct the command to run the workspace initializer (handles GCS
        upload, workspace creation, seeding, verification, and setting the
        global filter):

        ```bash
        python3 "<skill_dir>/scripts/workspace_init.py" \
          --config_path='<config_path>' \
          --workspace_name='<workspace_name>' \
          --output_dir='<output_dir_path>' \
          --global_filter='<global_filter>' \
          --ai_processing_location='<ai_processing_location>'
        ```

        If `<convert>` is No, leave out the `--global_filter` line. If
        `<use_ai>` is No, replace the last line with `--no_ai` (and no
        `--ai_processing_location`).

    *   Run the command as a long-running command (see General Guideline 6).
        When it finishes, summarize its progress (bucket, upload, workspace
        creation, seeding and verification) and report the final status to the
        user.

    *   If the command fails, **stop the skill**.

    *   Capture the resource name printed by the initializer in its
        `Conversion Workspace Resource Name: <name>` line as
        `<workspace_resource_name>` (the initializer also persists this value to
        `workspace.workspace_id` in `<config_path>`).

*   Write to the user the 'Conversion Workspace Console URL' as written in the
    initializer log.

*   If `<convert>` is No: follow "Write Extraction Report" in
    [references/extraction_and_conversion.md](references/extraction_and_conversion.md)
    with no converted schemas (every schema is shown as Seeded), passing
    `<config_path>`, `<output_dir_path>`, `<workspace_name>`, and
    `<workspace_resource_name>`. Then tell the user that the workspace was
    created and seeded but not converted, as they asked, and that they can
    convert it later in the Google Cloud console. Repeat the 'Conversion
    Workspace Console URL' and (if the report was written) the extraction report
    location `<output_dir_path>/report.html`. Then **stop the skill**.

*   Otherwise, follow "Convert Workspace" in
    [references/extraction_and_conversion.md](references/extraction_and_conversion.md)
    passing `<config>`, `<config_path>`, `<use_ai>`, `<output_dir_path>`,
    `<workspace_name>`, `<workspace_resource_name>`, and `<selected_schemas>`.

## Troubleshooting

### Context Aware Access (CAA) Blocked Errors

If you see errors related to Context Aware Access (e.g., when creating a GCS
bucket or conversion workspace), it usually means `gcloud` needs to be
configured to use client certificates.

**Error Example:**

```
ERROR: (gcloud.storage.buckets.create) There was a problem refreshing your current auth tokens: Access was blocked by Context Aware Access.
```

**Solution:**

Run the following command in your terminal to enable client certificates:

```bash
gcloud config set context_aware/use_client_certificate true
```

And then re-authenticate if necessary:

```bash
gcloud auth login
```
