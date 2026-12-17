# Prerequisites: Verification and Installation

This file is used by the `convert-database` skill (see [SKILL.md](../SKILL.md))
to verify that the tools and Python packages the skill needs are installed, and
to install or update them **with the user's explicit approval** when they are
not.

It covers python3, the Python packages (`pyyaml`, `psycopg`, `jinja2`) and the
gcloud version. The gcloud login and the container engine (Docker or Podman) are
checked later by the bootstrapper. The source-database drivers needed for unit
test generation (`conversion.generate_tests`) are not installed on the host:
they live in the `dms-test-runner` container image that runs the generated
tests.

**Result:** either *all prerequisites are met* (the skill continues from where
it was), or the skill is **stopped**.

**Entry points:**

*   From "Step 2: Verify Prerequisites" of the skill: start at
    [1. Verify Prerequisites](#1-verify-prerequisites).
*   When a command (yours, or one reported by a sub-agent) fails later with
    `command not found` (for `gcloud` or `python3`) or
    `ModuleNotFoundError: No module named '<x>'`: start at
    [2. Fix Prerequisites](#2-fix-prerequisites) with that single problem (use
    the module-to-package table in [3. Fix Commands](#3-fix-commands)).

## Rules

All rules of [SKILL.md](../SKILL.md) apply. In addition:

*   Run **only** the commands written in this file, exactly as written; only
    fill in the placeholders. Never improvise other commands.
*   Run an install or update command (anything in
    [3. Fix Commands](#3-fix-commands)) **only after the user explicitly
    approved it** in the current session. Follow-up commands need their own
    approval.
*   Never ask for the user's `sudo` (or any other) password.
*   In [1. Verify Prerequisites](#1-verify-prerequisites), the failures and
    non-zero exit codes described there (e.g., `command not found`,
    `No module named pip`, or `pip show` failing because packages are not found)
    are **expected findings, not errors**: record the problem and continue the
    checks. Do not stop the skill because of them.

## 1. Verify Prerequisites

Run all checks below and collect **all** problems found, so they can be handled
together.

1.  **gcloud**: Run:

    ```bash
    gcloud --version
    ```

    *   If the command is not found, gcloud is **missing**.
    *   Otherwise, read the version from the first line of the output
        (`Google Cloud SDK <version>`). If the major version (the number before
        the first `.`) is lower than `596`, gcloud is **outdated**. Tell the
        user the detected version and that this skill requires gcloud version
        596.0.0 or later.

2.  **python3**: Run:

    ```bash
    python3 --version
    ```

    *   If the command is not found, python3 is **missing**. Skip check 3 (it is
        done after python3 is installed).
    *   Otherwise, read the version from the output (`Python <version>`). If it
        is lower than 3.10, python3 is **outdated**. Skip check 3.

3.  **Python packages**: Run:

    ```bash
    python3 -m pip show PyYAML psycopg Jinja2
    ```

    *   If the output contains a line like
        `WARNING: Package(s) not found: <packages>`, the listed packages are
        **missing**.
    *   If the command fails with `No module named pip`, pip is **missing** (the
        packages are checked again after pip is installed).
    *   Otherwise, all packages are installed.

If no problems were found, all prerequisites are met: return to the skill.
Otherwise, continue to [2. Fix Prerequisites](#2-fix-prerequisites) with the
full list of problems.

## 2. Fix Prerequisites

1.  For each problem, select the fix command(s) from
    [3. Fix Commands](#3-fix-commands). If a command depends on the operating
    system, determine it first: run `uname -s`; if it prints `Linux`, read
    `/etc/os-release` and use its `ID` and `ID_LIKE` values (`debian`/`ubuntu`
    -> Debian/Ubuntu commands; `rhel`/`fedora`/`centos` -> RHEL/Fedora
    commands); `Darwin` -> macOS commands. If there is no command for the OS, or
    the problem is marked "Manual only", treat the problem as manual (see step
    3).

2.  Show the user, in a single message, every problem found and the exact
    command(s) that would fix it, noting which commands need administrator
    rights (`sudo`; if a password is needed, the user will be asked to run that
    command themselves) or download software from the internet. Then ask: "Do
    you approve running these commands now?" with the options:

    *   `Yes, run them`
    *   `No, I will fix it myself`

    If every problem is manual, skip the question and go to step 3.

3.  If the user answers `No` (or a problem is manual): show the commands (or the
    manual alternatives from [3. Fix Commands](#3-fix-commands)) so they can run
    them in their own terminal, tell them to re-run the skill afterwards, and
    **stop the skill**. If only some problems are manual, ask about the others
    first, run the approved commands, and stop afterwards.

4.  If the user answers `Yes`: run the approved commands one at a time, in this
    order: python3, pip, Python packages, gcloud. Briefly report the result of
    each command. Handle failures as follows:

    *   `sudo: a password is required`: the command needs the user's password,
        which you must never ask for. Ask the user to run that exact command
        (without `-n`) in their own terminal and tell you when it is done (or to
        stop). Wait for their answer; if they stop, **stop the skill**.
    *   A failure that has a documented follow-up in
        [3. Fix Commands](#3-fix-commands) (e.g., the gcloud component manager
        is disabled, or pip reports `externally-managed-environment`): go back
        to step 2 with the follow-up command(s) and ask for approval again.
        **Never run a follow-up command without asking.**
    *   Any other failure: report the error, show the manual alternative for
        that problem, and **stop the skill**. Do not retry or improvise other
        commands.

5.  If a fix is marked "Then stop" in [3. Fix Commands](#3-fix-commands) (it
    requires restarting the agent), give the user the listed instructions and
    **stop the skill**.

6.  Run [1. Verify Prerequisites](#1-verify-prerequisites) again:

    *   If no problems are found, tell the user that all prerequisites are met
        and return to the skill, which continues from where it was.
    *   If a problem that was already attempted is still there, report it and
        **stop the skill**. Do not loop.
    *   If only new problems are found (e.g., missing packages that could not be
        checked before python3 or pip was installed), go back to step 1 for
        them.

## 3. Fix Commands

`sudo -n` makes `sudo` fail immediately (instead of hanging) when a password is
needed; in that case, the user runs the command themselves (see step 4 above).

### gcloud is older than 596.0.0

```bash
gcloud components update --quiet
```

**Follow-up:** if this fails with `You cannot perform this action because the
Google Cloud CLI component manager is disabled for this installation`, gcloud
was installed by a system package manager. Ask for approval to run the command
for the user's OS instead:

*   Debian/Ubuntu:

    ```bash
    sudo -n apt-get update && sudo -n apt-get install -y --only-upgrade google-cloud-cli
    ```

*   RHEL/Fedora:

    ```bash
    sudo -n dnf upgrade -y google-cloud-cli
    ```

*   macOS:

    ```bash
    brew upgrade --cask gcloud-cli
    ```

### gcloud is missing

Downloads the official installer to the user's temporary directory and installs
the Google Cloud CLI into `$HOME/google-cloud-sdk`:

```bash
curl -fsSL -o "${TMPDIR:-/tmp}/install_google_cloud_sdk.bash" https://sdk.cloud.google.com && bash "${TMPDIR:-/tmp}/install_google_cloud_sdk.bash" --disable-prompts --install-dir="$HOME"
```

**Then stop:** tell the user to add gcloud to their `PATH` (e.g., add
`source "$HOME/google-cloud-sdk/path.bash.inc"` to `~/.bashrc`, or
`path.zsh.inc` to `~/.zshrc`), authenticate with `gcloud auth login`, restart
the agent from a new shell, and re-run the skill.

**Manual alternative:** https://cloud.google.com/sdk/docs/install

### python3 is missing

*   Debian/Ubuntu:

    ```bash
    sudo -n apt-get update && sudo -n apt-get install -y python3 python3-pip python3-venv
    ```

*   RHEL/Fedora:

    ```bash
    sudo -n dnf install -y python3 python3-pip
    ```

*   macOS:

    ```bash
    brew install python
    ```

**Manual alternative:** https://www.python.org/downloads/

### python3 is older than 3.10

**Manual only:** tell the user the detected version, that this skill requires
Python 3.10 or later, and that they need to install a newer Python and make it
the `python3` on their `PATH` (see https://www.python.org/downloads/), then
restart the agent from a new shell and re-run the skill.

### pip is missing

```bash
python3 -m ensurepip --upgrade --user
```

**Follow-up:** if this fails (e.g., `No module named ensurepip`), ask for
approval to run the command for the user's OS instead:

*   Debian/Ubuntu:

    ```bash
    sudo -n apt-get update && sudo -n apt-get install -y python3-pip
    ```

*   RHEL/Fedora:

    ```bash
    sudo -n dnf install -y python3-pip
    ```

### Python packages are missing

Install only the missing ones (space separated):

```bash
python3 -m pip install <missing_packages>
```

Package to install for each module/package name:

Module or package in error | Package to install
-------------------------- | -------------------
`yaml` / `PyYAML`          | `pyyaml`
`psycopg`                  | `"psycopg[binary]"`
`jinja2` / `Jinja2`        | `jinja2`

`"psycopg[binary]"` includes the PostgreSQL client library (libpq), so nothing
else needs to be installed on the system.

**Follow-up:** if pip refuses with `error: externally-managed-environment`, the
system Python is managed by the OS. Ask the user to choose one of these options
(recommend the first) and get their approval before running it:

1.  **Install for the current user only** (the skill can continue right away):

    ```bash
    python3 -m pip install --user --break-system-packages <missing_packages>
    ```

2.  **Install into a virtual environment** (isolated, but the agent must be
    restarted from a shell where it is activated):

    ```bash
    python3 -m venv "$HOME/.venvs/dms" && "$HOME/.venvs/dms/bin/python3" -m pip install pyyaml "psycopg[binary]" jinja2
    ```

    **Then stop:** tell the user to run
    `source "$HOME/.venvs/dms/bin/activate"`, restart the agent from that shell,
    and re-run the skill.
