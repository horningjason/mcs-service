# MCS — MSAG Conversion Service

This repository contains an open reference implementation of the MSAG Conversion Service (MCS),
a FastAPI-based service that converts legacy ALI records in NENA STA-015 v2.1 fixed-width format
to PIDF-LO XML for use in NG9-1-1 migration infrastructure. The MCS is positioned as an
ESInet-internal functional element supporting OSPs during Phase 2 ALI-to-LIS compliance migration.

The conversion algorithm is documented in `MCS_Algorithm_Specification.docx`. The MCS accepts
individual address queries via a normative i3-compatible endpoint, and also provides a non-standard
batch processing extension for converting large SOI files in a single operation.

> **Note:** The batch processing endpoint (`POST /MsagToPidfLoBatch`) has no normative basis in
> NENA STA-010.3f, STA-043.1, STA-004.2, or REF-007.1. It is a non-standard extension provided
> as a convenience for OSPs performing bulk ALI-to-LIS migration work and is not intended for use
> in production i3 call processing.

---

## Quick Start — Python

```powershell
# 1. Clone the repository
git clone https://github.com/horningjason/mcs-service
cd mcs-service

# 2. Create and activate a virtual environment
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
copy .env.example .env
# Edit .env as needed — set MCS_GPKG_PATH to your GeoPackage location

# 5. Start the server
python .\main.py
```

**Prerequisites:** Python 3.10 or later.

The server starts on `http://localhost:8000`. Verify with:

```powershell
Invoke-WebRequest http://localhost:8000/health | Select-Object -ExpandProperty Content
```

A healthy response looks like:

```json
{"status":"ok","rcl_records":174540,"input_format":"STA-015 XML-in-JSON-string"}
```

`rcl_records` should be non-zero. If it is zero, check `MCS_GPKG_PATH` in `.env` and review
startup log output.

---

## GIS Data

The MCS requires a GeoPackage containing a Road Center Line (RCL) layer conforming to
NENA STA-006.3 standardized field names. No field mapping is performed — field names must
match exactly.

Place the GeoPackage in the `data/` directory and set `MCS_GPKG_PATH=data` in `.env` (the
service auto-discovers any `.gpkg` file in the specified directory). If the directory contains
zero or multiple `.gpkg` files, an error is logged and GIS data is not loaded.

On first startup, a sibling `<file>.cache.json` is written next to the resolved GeoPackage file
and reused on subsequent startups as long as it is newer than the GeoPackage's modification time.
This cache dramatically reduces startup time for large datasets. Delete the cache file to force a
rebuild from the GeoPackage.

---

## Running the Service

The MCS runs as a single process on Linux, macOS, and Windows:

```powershell
python .\main.py
```

---

## Environment Variables

Copy `.env.example` to `.env` and configure:

| Variable | Required | Default | Description |
|---|---|---|---|
| **GIS Data** | | | |
| `MCS_GPKG_PATH` | Yes | — | Path to the GeoPackage file, or a directory containing exactly one `.gpkg` file (auto-discovered). Required for the service to return real matches — if unset, Gate 1 returns 468 for every query |
| `MCS_RCL_LAYER` | No | `RoadCenterLine` | GeoPackage layer name for the RCL layer |
| **Server Identity** | | | |
| `MCS_SERVER_URI` | No | `mcs.example.com` | Server URI reported in log events, the PIDF-LO `entity` attribute, the ElementState `elementId`, and the SIP notifier's From/Via headers |
| `MCS_AGENCY_ID` | No | — | DNS-style agency identifier (e.g. `nd911.nd.gov`). Populates `agencyId` in `MsagConversionLogEvent` per NENA-STA-010.3.1 §4.12.3.1. A WARNING is logged at startup if unset — the service operates normally but log events are non-conformant |
| `MCS_REFERRAL_URIS` | No | — | JSON object mapping state abbreviation → referral URI for Gate 1 redirects. Example: `{"TX":"https://mcs-tx.example.com/MsagToPidfLo"}` |
| **Logging** | | | |
| `MCS_LOG_LEVEL` | No | `INFO` | Log level for all MCS loggers (`src.*`). Valid values: `DEBUG`, `INFO`, `WARNING`, `ERROR`. `INFO` covers startup progress and GIS load counts; `WARNING` limits output to anomalies only. Set to `WARNING` for batch processing runs to suppress per-record log output |
| `MCS_LOGGING_SERVICE_URI` | No | — | URI of an i3 Logging Service to POST `MsagConversionLogEvent` records to. When unset, log events are emitted to Python standard logging (stdout) only. Not used during batch processing |
| **SIP State Notifications** | | | |
| `MCS_ENABLE_SIP` | No | `true` | Master on/off switch for the SIP notifier |
| `MCS_SIP_HOST` | No | `0.0.0.0` | IP address to bind the SIP listener |
| `MCS_SIP_PORT` | No | `5060` | SIP port for SUBSCRIBE/NOTIFY. Set to `0` to disable |
| `MCS_SIP_ALLOWED_SUBSCRIBERS` | No | — | Comma-separated SIP URIs permitted to subscribe. When unset, all SUBSCRIBE requests are accepted |
| **TLS** | | | |
| `MCS_TLS_MODE` | No | `disabled` | Transport mode: `disabled` (HTTP only), `tls` (HTTPS with server certificate), or `mtls` (HTTPS with mutual TLS) |
| `MCS_TLS_CERT_FILE` | No | — | Path to the server certificate PEM file. Required when `MCS_TLS_MODE` is `tls` or `mtls` |
| `MCS_TLS_KEY_FILE` | No | — | Path to the server private key PEM file. Required when `MCS_TLS_MODE` is `tls` or `mtls` |
| `MCS_TLS_CA_FILE` | No | — | Path to the CA certificate bundle PEM file. Required when `MCS_TLS_MODE` is `mtls` |

---

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/MsagToPidfLo` | Convert a single ALI address to PIDF-LO XML. Normative i3 endpoint per NENA-STA-010.3f-2021 §4.4.2. Accepts `Content-Type: application/json` whose body is a JSON string containing a STA-015 StreetAddressType XML document |
| `POST` | `/MsagToPidfLoBatch` | **Non-standard extension.** Convert a STA-015 v2.1 SOI `.dat` file. Accepts a multipart file upload; returns a ZIP archive containing results. See [Batch Processing](#batch-processing) |
| `GET` | `/health` | Liveness — returns GIS record count and service status. Always `200` while the process is up |

### Single-Record Query

The `/MsagToPidfLo` endpoint accepts a JSON string body containing a STA-015 StreetAddressType
XML document per NENA-STA-010.3f-2021 §4.4.2.

**Response codes:**

| Code | Meaning |
|---|---|
| `200` | Successful conversion — PIDF-LO XML returned |
| `307` | State not found in local GIS data — referral URI returned if configured |
| `454` | Invalid input or Gate 3 failure — address could not be converted |
| `468` | No matching GIS record found |
| `469` | Ambiguous — multiple GIS records match |

---

## Batch Processing

The `/MsagToPidfLoBatch` endpoint is a non-standard extension for converting STA-015 v2.1 SOI
files. It is designed for OSP ALI-to-LIS migration workflows and is not part of any normative
NENA or i3 specification.

`MsagConversionLogEvent` records are suppressed during batch processing. This is intentional —
batch conversion is not a normative i3 function call and per-record i3 logging is not appropriate
for bulk migration work.

### Prerequisites

The server must be running with GIS data loaded (`rcl_records` non-zero in `/health`) before
submitting a batch file. Set `MCS_LOG_LEVEL=WARNING` in `.env` for batch runs to suppress
per-record log output.

### Using submit_batch.py

The included `submit_batch.py` script handles submission and result retrieval in a single command:

```powershell
python submit_batch.py <input_file> <output_dir>
```

**Example:**

```powershell
python submit_batch.py "D:\data\AGENCY_SOI.dat" "D:\data\results"
```

The script displays a progress spinner while the file is processing and prints the conversion
summary on completion. Results are saved to the specified output directory.

### Submitting Manually

If you prefer to submit directly via PowerShell without `submit_batch.py`:

```powershell
Invoke-WebRequest -Uri http://localhost:8000/MsagToPidfLoBatch -Method POST `
    -Form @{ file = Get-Item "D:\data\AGENCY_SOI.dat" } `
    -OutFile "D:\data\mcs_batch_results.zip"
```

### Batch Results

The response is a ZIP archive (`mcs_batch_results.zip`) containing three files:

**`summary.txt`** — record counts. Start here.

**`converted.dat`** — one entry per successful conversion: the original 512-character ALI record
followed by a tab and the PIDF-LO XML. The XML is pretty-printed and spans multiple lines, so
entries are not one-per-line — the next entry's 512-character record starts immediately after
the previous entry's closing `</presence>`.

**`failed.dat`** — one line per failed record: the original 512-character ALI record followed by
a tab, the HTTP status code, a tab, and a diagnostic error message identifying which gate and
field caused the failure.

### Input File Format

The batch endpoint accepts STA-015 v2.1 fixed-width `.dat` files. Records must begin with `I` in
position 1 — header records (UHL), trailer records (UTL), and delete records are skipped
automatically.

### Performance

Batch processing performance depends on the size and geographic distribution of the input file.
On a single-core deployment with a 174,540-record North Dakota RCL dataset, the service processes
approximately 45 records per second. Performance is higher when the input file covers a small
number of communities, as the service builds a community-scoped GIS subset before processing begins.

---

## SIP State Notifications

When `MCS_SIP_PORT` is configured and non-zero, the MCS exposes a SIP endpoint that accepts
SUBSCRIBE requests for the `emergency-ElementState` event package per NENA-STA-010.3f-2021
§4.4.2. The MCS sends SIP NOTIFY to all active subscribers whenever its element state changes.

To enable: set `MCS_SIP_PORT=5060` in `.env`.

To disable: set `MCS_SIP_PORT=0`.

---

## Project Structure

```
src/                        Application source
  server.py                 FastAPI router — app, lifespan, HTTP endpoints
  runtime_state.py          Shared runtime singletons and GIS state
  batch.py                  Batch processing logic (non-standard extension)
  conversion/               Four-gate conversion algorithm
    gate0.py                Gate 0 — structural input validation
    gate1.py                Gate 1 — state coverage check
    gate2.py                Gate 2 — progressive RCL filter
    pidflo.py               Gate 3 — PIDF-LO XML assembly
    models.py               Data models and error types
  app/
    lifecycle.py            FastAPI lifespan — GIS load, SIP notifier startup
  observability/
    logging_events/         MsagConversionLogEvent types and emitter
  notifications/            ElementState SIP notifier
data/                       GeoPackage data files and runtime cache
  state.gpkg                RCL GeoPackage (operator-supplied)
  state.cache.json          JSON cache — rebuilt automatically when GPKG changes
main.py                     Service launcher — `python .\main.py`
submit_batch.py             Client-side batch submission script
tests/
  regression/               Regression test harness (input files and golden outputs
                            are excluded from version control — see .gitignore)
```

---

## Governing Standards

- NENA-STA-006.3 — NG9-1-1 GIS Data Model, layer definitions and field names
- NENA-STA-010.3f-2021 — i3 Standard, MCS functional element requirements
- NENA-STA-015 v2.1 — ALI Data format (fixed-width input records)
- RFC 4119 / RFC 5139 — PIDF-LO civic location format
