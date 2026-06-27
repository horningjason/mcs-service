"""
Shared runtime singletons and configuration for the MCS.

All module-level config that was previously scattered in server.py lives here.
No business logic — only state and the minimal setup needed to initialize it.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Optional

import pandas as pd
from dotenv import load_dotenv
load_dotenv()

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

_log_level_name = os.environ.get("MCS_LOG_LEVEL", "INFO").upper()
_log_level = getattr(logging, _log_level_name, None)
if not isinstance(_log_level, int):
    logging.warning("MCS_LOG_LEVEL=%r is not a valid level — defaulting to INFO", _log_level_name)
    _log_level = logging.INFO

_src_logger = logging.getLogger("src")
_src_logger.setLevel(_log_level)
if not _src_logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s"))
    _h.setLevel(_log_level)
    _src_logger.addHandler(_h)
    _src_logger.propagate = False  # prevent double-logging with uvicorn's handler

# ---------------------------------------------------------------------------
# Server configuration
# ---------------------------------------------------------------------------

server_uri: str = os.environ.get("MCS_SERVER_URI", "mcs.example.com")

referral_uris: dict[str, str] = {}
_raw = os.environ.get("MCS_REFERRAL_URIS", "")
if _raw:
    try:
        referral_uris = {k.upper(): v for k, v in json.loads(_raw).items()}
    except (json.JSONDecodeError, AttributeError):
        logging.getLogger(__name__).warning(
            "MCS_REFERRAL_URIS is set but could not be parsed as JSON; ignoring"
        )

rcl_layer: str = os.environ.get("MCS_RCL_LAYER", "RoadCenterLine")

# ---------------------------------------------------------------------------
# GIS data store (populated at startup via server.initialize())
# ---------------------------------------------------------------------------

rcl: pd.DataFrame = pd.DataFrame()
rcl_by_state: dict[str, pd.DataFrame] = {}
