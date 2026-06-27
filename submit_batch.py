#!/usr/bin/env python
"""Standalone CLI client for the MCS /MsagToPidfLoBatch endpoint.

Not part of the FastAPI app; contains no conversion logic. Submits a .dat
file to a running MCS service and saves/extracts the returned results ZIP.
"""

from __future__ import annotations

import argparse
import itertools
import os
import sys
import threading
import time
import zipfile

import requests

MCS_BATCH_URL = "http://localhost:8000/MsagToPidfLoBatch"


def _spinner(stop_event: threading.Event) -> None:
    message = "Processing... "
    for ch in itertools.cycle(["|", "/", "-", "\\"]):
        if stop_event.is_set():
            break
        sys.stdout.write(f"\r{message}{ch}")
        sys.stdout.flush()
        time.sleep(0.1)
    sys.stdout.write("\r" + " " * (len(message) + 1) + "\r")
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Submit a .dat file to the MCS batch conversion endpoint.",
        usage="python submit_batch.py <input_file> <output_dir>",
    )
    parser.add_argument("input_file", help="Path to the .dat file to submit")
    parser.add_argument("output_dir", help="Directory to write results into")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)

    stop_event = threading.Event()
    spinner_thread = threading.Thread(target=_spinner, args=(stop_event,), daemon=True)
    spinner_thread.start()

    try:
        with open(args.input_file, "rb") as f:
            response = requests.post(
                MCS_BATCH_URL,
                files={"file": (os.path.basename(args.input_file), f)},
                timeout=None,
            )
    except requests.exceptions.RequestException as exc:
        stop_event.set()
        spinner_thread.join()
        print(f"Request failed: {exc}", file=sys.stderr)
        return 1
    finally:
        stop_event.set()
        spinner_thread.join()

    if response.status_code != 200:
        print(f"HTTP {response.status_code}", file=sys.stderr)
        print(response.text, file=sys.stderr)
        return 1

    zip_path = os.path.join(args.output_dir, "mcs_batch_results.zip")
    with open(zip_path, "wb") as f:
        f.write(response.content)

    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(args.output_dir)
        summary = zf.read("summary.txt").decode("utf-8")

    print(summary)
    print(os.path.abspath(args.output_dir))

    return 0


if __name__ == "__main__":
    sys.exit(main())
