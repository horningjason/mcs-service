FROM python:3.12-slim

# Install GDAL system libraries required by geopandas/pyogrio/shapely,
# and git (requirements.txt pulls i3-fe-core from a GitHub tag).
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgdal-dev \
    gdal-bin \
    git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (layer caching — only rebuilds if
# requirements change)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY src/ ./src/
COPY main.py .
COPY prewarm.py .
COPY gunicorn.conf.py .

# MCS has no schemas/ directory yet (no compiled-XSD input validation) — unlike
# lvf-service/gcs-service, there is nothing to COPY here. Add
# `COPY schemas/ ./schemas/` if that gap is closed.

# Create the data/ mount point. Unlike the siblings, MCS does NOT bake a
# GeoPackage into the image: .dockerignore excludes *.gpkg and *.cache.json,
# so this COPY produces an empty directory regardless of what's on disk here.
# Supply data at runtime via a volume mount (see docker-compose.yml); without
# one, the service starts with empty GIS data per the documented
# degraded-start contract (CLAUDE.md / README.md / .env.example) — it does not
# fail to build or refuse to start.
COPY data/ ./data/

# Create a non-root user and transfer ownership of /app before switching.
# The data/ directory is often volume-mounted at runtime; ownership here only
# matters for the baked-in copy. If you mount a host directory over /app/data,
# ensure the host directory is owned/readable by UID 1000 (mcsuser), e.g.:
#   sudo chown -R 1000:1000 ./data
RUN adduser --disabled-password --gecos "" mcsuser \
    && chown -R mcsuser:mcsuser /app
USER mcsuser

# Expose the default service port
EXPOSE 8000

# Pre-warm the GIS cache once, then launch under gunicorn. workers is
# hardcoded to 1 in gunicorn.conf.py — no leader gate exists yet for the SIP
# notifier or the GIS reload watcher (see that file's module docstring) — so
# this is process supervision, not parallelism, until that gap is closed.
CMD ["sh", "-c", "python prewarm.py && exec gunicorn -c gunicorn.conf.py src.server:app"]
