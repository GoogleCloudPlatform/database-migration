ARG PG_VERSION=latest
FROM docker.io/library/postgres:${PG_VERSION}

# Use the image's pre-defined $PG_MAJOR env variable to install matching extension packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-$PG_MAJOR-postgis-3 \
    postgresql-$PG_MAJOR-pgtt \
    postgresql-$PG_MAJOR-plpgsql-check \
    && rm -rf /var/lib/apt/lists/*

# Preload pgtt (global temporary tables) for every session. db_container.py also
# passes `-c session_preload_libraries=pgtt`; this default only applies when the
# data directory is first initialized.
RUN conf="/usr/share/postgresql/$PG_MAJOR/postgresql.conf.sample" \
    && [ -e "$conf" ] || conf="/usr/share/postgresql/postgresql.conf.sample" \
    && echo "session_preload_libraries = 'pgtt'" >> "$conf"

# Converted global temporary tables start with `LOAD '$libdir/plugins/pgtt'`
# (the path a non-superuser may load from on managed PostgreSQL); make the
# library available there too.
RUN libdir="$(pg_config --pkglibdir)" && mkdir -p "$libdir/plugins" \
    && ln -sf ../pgtt.so "$libdir/plugins/pgtt.so"
