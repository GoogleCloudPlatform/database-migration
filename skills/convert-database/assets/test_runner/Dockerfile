# Throwaway runner for generated unit tests (convert-database skill).
#
# Built by scripts/db_container.py when unit test generation is on. The image
# holds only Python and the database drivers: the harness code, the DDLs and
# the tests are sent on stdin for every run (scripts/unit_test_code.py), so code
# changes in the skill never require a rebuild. Containers run with --rm, a
# read-only root file system, no capabilities, a non-root user and an internal
# network that only reaches the database containers.
FROM docker.io/library/python:3.12-slim

# Self-contained wheels: pymssql bundles FreeTDS; oracledb's default thin mode
# needs no Oracle client libraries; psycopg[binary] bundles libpq.
RUN pip install --no-cache-dir "pymssql>=2.3,<3" "oracledb>=2,<4" "psycopg[binary]>=3.2,<4"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /tmp
USER 65534:65534
