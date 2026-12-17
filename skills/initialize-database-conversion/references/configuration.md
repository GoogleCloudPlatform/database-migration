<!-- disableFinding(LINE_OVER_80) -->

# Configuration and Gemini Processing Location

This file is used by the `initialize-database-conversion` skill to load and
update the YAML configuration file and to select the Gemini processing location.
All operational rules and General Guidelines in `SKILL.md` apply.

## Configuration File

Settings like database connection details (except passwords), GCS bucket,
Project ID, and Location can be stored in a YAML file.

*   **Default Path:** `dms-conversion.yaml` (shared with `convert-database`;
    when writing updates, preserve all existing sections and keys that this
    skill does not modify, such as `conversion`, `test_containers`, and
    `workspace.workspace_id`)
*   The user can specify a different path within the workspace at the start.
*   The skill will prompt for any missing parameters and save them back to the
    used configuration file for future runs (passwords are never saved).

**Example `dms-conversion.yaml` structure (sections used by this skill):**

```yaml
workspace:
  project_id: <your_gcp_project_id>
  location: <your_gcp_region> # e.g., us-central1
  workspace_id: <your_dms_workspace_id> # Populated automatically when the workspace is created
  source_database: sqlserver # or oracle
  destination_database: postgresql # or alloydb

init:
  gcs_bucket: <your_gcs_bucket_name>
  customization_files: # Optional comma-separated list of file names
  vertex_location: "" # Where Gemini processes schema and code: Global, US or Europe. Empty = ask the user.

source_sqlserver:
  host: <your_sqlserver_host>
  port: <your_sqlserver_port> # Optional, defaults to 1433 in script
  username: <your_sqlserver_username>
  database: <your_sqlserver_database_name>

source_oracle:
  host: <your_oracle_host>
  port: <your_oracle_port> # Optional, defaults to 1521 in script
  username: <your_oracle_username>
  service_name: <your_oracle_service_name>
```

## Load and Update Configuration

Purpose: Manages loading and saving of configuration parameters.

**Workflow:**

1.  Search the workspace for configuration files matching `*.yaml` or `*.yml`.

    *   If files are found, ask the user to select one of them, or to choose
        "Specify another path" or "Create new dms-conversion.yaml" (see General
        Guideline 7 in `SKILL.md`).
    *   If the user selects "Specify another path", prompt them for the path.
    *   If the user selects "Create new dms-conversion.yaml" or if no files were
        found, set `<config_path>` to `dms-conversion.yaml`.
    *   Set `<config_path>` to the chosen/entered path.

2.  Attempt to read the YAML file at `<config_path>`. If not found, start with
    an empty configuration dictionary.

3.  If the configuration file was found and is not empty:

    *   Ask the user: "Do you want to use all the settings from this
        configuration file?". The question itself **must** include the loaded
        configuration, one `key: value` per line (nested values as
        `workspace.project_id: ...`, `source_sqlserver.host: ...`), so the user
        can see what they are approving: question tools often hide the text
        written before the question. Ask it only after `<config_path>` was
        chosen (never in the same question tool call as the file choice). Let
        the response be `<use_all_settings>`.

4.  **Get Base Config:**

    Ensure `workspace` and `init` mappings exist in the configuration dictionary
    without removing any unrelated sections or keys.

    *   Determine `workspace.source_database`:
        *   If `<use_all_settings>` is Yes and `workspace.source_database` is in
            config, use it.
        *   Otherwise, prompt the user.
        *   Store the value in lowercase (`sqlserver` or `oracle`) in
            `workspace.source_database`. Let `<db_type>` be its UPPERCASE form
            (`SQLSERVER` or `ORACLE`). Allowed values are only `sqlserver` or
            `oracle` (case-insensitive).
    *   Determine `workspace.project_id`:
        *   If `<use_all_settings>` is Yes and `workspace.project_id` is in
            config, use it.
        *   Otherwise, prompt the user.
    *   Determine `init.gcs_bucket`:
        *   If `init.gcs_bucket` is not present in config, generate a new bucket
            name with the pattern
            `dms-database-report-<YYYYMMDD>-<8_char_random_string>`, update
            config dict, and inform the user.
        *   If `init.gcs_bucket` is present:
            *   If `<use_all_settings>` is Yes, use it.
            *   If `<use_all_settings>` is No, prompt the user (using config
                value as default).
    *   Determine `workspace.location`:
        *   If `<use_all_settings>` is Yes and `workspace.location` is in
            config, use it.
        *   Otherwise, prompt the user.
    *   Determine `workspace.destination_database`:
        *   If `<use_all_settings>` is Yes and `workspace.destination_database`
            is in config, use it.
        *   Otherwise, prompt the user.
        *   Store the value in lowercase (`postgresql` or `alloydb`) in
            `workspace.destination_database`.
    *   Determine `init.vertex_location`:
        *   If `init.vertex_location` is not present in config, add it with an
            empty string value (`""`). Do **not** prompt the user here; it is
            resolved in the
            [Select Gemini Processing Location](#select-gemini-processing-location)
            step.

5.  **Get DB Connection Details:**

    *   Read the nested parameters for `source_<source_database>` (i.e.,
        `source_sqlserver` or `source_oracle`) from config dict.
    *   For each mandatory parameter (host, username, database or service_name):
        *   If `<use_all_settings>` is Yes and the parameter has a value in
            config, use it.
        *   Otherwise, prompt the user (using config value as default if
            present).
    *   For the optional `port` parameter (default: 1433 for SQL Server, 1521
        for Oracle):
        *   If `<use_all_settings>` is Yes, use the config value if present,
            otherwise the default. Do **not** ask the user.
        *   Otherwise, prompt the user, offering the config value (if present)
            or the default as the default answer.
        *   Store the port in the config dict only if it is not the default.

6.  Convert the updated configuration dictionary to YAML format, preserving any
    existing keys/sections not modified above.

7.  Write the YAML content back to the file at `<config_path>`.

8.  Return the dictionary containing all gathered parameters: `db_type`
    (`SQLSERVER` or `ORACLE`), `destination_database` (`postgresql` or
    `alloydb`), `project_id`, `gcs_bucket`, `location`, `vertex_location`,
    `customization_files` (when present), and all db connection params (plus
    `<config_path>`). Also return `<use_all_settings>`; if no configuration file
    was loaded (or it was empty), set `<use_all_settings>` to No.

## Select Gemini Processing Location

Purpose: Determines where Gemini processes the schema and code, and persists the
choice in the configuration file (`init.vertex_location`). The location is
passed to the workspace initializer: DMS requires this consent when the
workspace is created (it is created with Gemini auto-conversion). Only used when
`<use_ai>` is Yes.

**Workflow:**

1.  If `<config.vertex_location>` (`init.vertex_location`) is not one of
    `Global`, `US` or `Europe`, it is invalid, so treat it as empty.

2.  If `<use_all_settings>` is Yes and `<config.vertex_location>` is not empty,
    let `<vertex_location>` be `<config.vertex_location>` and go directly to
    step 6 (do not ask the user).

3.  Compute the default option:

    *   If `<config.vertex_location>` is not empty, the default is its value.
    *   Otherwise, if `<config.location>` (`workspace.location`) starts with
        `us-`, the default is `US`.
    *   Otherwise, if `<config.location>` (`workspace.location`) starts with
        `europe-`, the default is `Europe`.
    *   Otherwise, the default is `Global`.

4.  Ask the user: "Choose where Gemini processes your schema and code". Offer
    exactly these options, in this order: `Global`, `US`, `Europe`,
    `Don't use Gemini`. No other option is valid so don't offer the option to
    provide a different value. Mark the default computed in step 3 as the
    default/recommended option. Let the response be `<vertex_location>`.

    *   If the user selected `Don't use Gemini`: set `<vertex_location>` to an
        empty string (`""`) and set `<use_ai>` to No (false). Store
        `init.vertex_location: ""` in the `<config_path>` YAML file (preserving
        all other sections/keys). Set `<ai_processing_location>` to an empty
        string and go directly to step 7 (skip steps 5 and 6).

5.  Store `<vertex_location>` (`Global`, `US` or `Europe`) as
    `init.vertex_location` in the `<config_path>` YAML file (preserving all
    other sections/keys) so future runs can reuse it.

6.  Compute `<ai_processing_location>` from `<vertex_location>`:

    *   `US` -> `us`
    *   `Europe` -> `eu`
    *   `Global` -> `global`

7.  Returns `<ai_processing_location>` and `<use_ai>`.
