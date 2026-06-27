"""
Gate 3 — PIDF-LO Assembly (§4.4 and §7).

Assembles the PIDF-LO civic-address XML document from the NG9-1-1 standardised
fields of the matched RCL record.  Legacy fields were used by Gate 2 to find
the correct record; only NG9-1-1 standardised fields appear in the output.
"""

from __future__ import annotations

import math
from typing import Optional

from lxml import etree

from src.conversion.models import Gate3Error

_NS_PIDF = "urn:ietf:params:xml:ns:pidf"
_NS_GP   = "urn:ietf:params:xml:ns:pidf:geopriv10"
_NS_CA   = "urn:ietf:params:xml:ns:pidf:geopriv10:civicAddr"
_NS_CAE  = "urn:ietf:params:xml:ns:pidf:geopriv10:civicAddr:ext"
_NS_CDX2 = "urn:nena:xml:ns:pidf:nenaCivicAddr2"

# NG9-1-1 fields that must be present in the matched record for assembly to succeed.
_REQUIRED_OUTPUT_FIELDS = ("St_Name",)


def assemble(
    record: dict,
    side: str,
    hno: int,
    house_suffix: Optional[str],
    location: Optional[str],
    server_uri: str = "mcs.example.com",
) -> str:
    """
    Build and return a PIDF-LO XML string from the matched RCL record.

    Args:
        record:       Matched RCL row as a dict (from gate2.run()).
        side:         Determined address side — 'L' or 'R'.
        hno:          Submitted HOUSE NUMBER (passed through to ca:HNO).
        house_suffix: Submitted HOUSE SUFFIX (ca:HNS pass-through, GAP-MCS-001).
        location:     Submitted LOCATION field (ca:LOC pass-through, §5.2).
        server_uri:   MCS server URI used in the PIDF-LO entity attribute (§7.1).

    Raises:
        Gate3Error (→ HTTP 454) when a required NG9-1-1 field is absent or null
        in the matched record, indicating a GIS data quality issue.
    """
    s = side  # 'L' or 'R'

    # Gate 3 check — required NG9-1-1 output fields (§4.4)
    for required in _REQUIRED_OUTPUT_FIELDS:
        val = record.get(required)
        if not val or (isinstance(val, float) and math.isnan(val)) or not str(val).strip():
            raise Gate3Error(
                f"Required NG9-1-1 field '{required}' is absent or null in "
                f"provisioned GIS data for the matched record."
            )

    # ── Build XML tree ────────────────────────────────────────────────────────
    # All three namespace prefixes MUST be declared on the root element (§1.2, §7.1),
    # even when no cae: or cdx2: elements are emitted for a particular record.
    nsmap = {
        None:   _NS_PIDF,
        "gp":   _NS_GP,
        "ca":   _NS_CA,
        "cae":  _NS_CAE,
        "cdx2": _NS_CDX2,
    }
    presence = etree.Element("{%s}presence" % _NS_PIDF, nsmap=nsmap)
    presence.set("entity", "pres:mcs@%s" % server_uri)

    device   = etree.SubElement(presence, "{%s}device"        % _NS_PIDF)
    status   = etree.SubElement(device,   "{%s}status"        % _NS_PIDF)
    geopriv  = etree.SubElement(status,   "{%s}geopriv"       % _NS_GP)
    loc_info = etree.SubElement(geopriv,  "{%s}location-info" % _NS_GP)
    civic    = etree.SubElement(loc_info, "{%s}civicAddress"  % _NS_CA)

    def _add(ns: str, tag: str, value) -> None:
        """Append a child element in the given namespace when value is non-blank."""
        if value is None:
            return
        if isinstance(value, float) and math.isnan(value):
            return
        text = str(value).strip()
        if text:
            etree.SubElement(civic, "{%s}%s" % (ns, tag)).text = text

    def ca(tag: str, value) -> None:
        _add(_NS_CA, tag, value)

    def cae(tag: str, value) -> None:
        _add(_NS_CAE, tag, value)

    def cdx2(tag: str, value) -> None:
        _add(_NS_CDX2, tag, value)

    # Output fields in Table 7-2 order (§7)
    # Civic hierarchy — side-specific
    ca("country", record.get(f"Country_{s}"))
    ca("A1",      record.get(f"A1_{s}"))
    ca("A2",      record.get(f"A2_{s}"))
    ca("A3",      record.get(f"A3_{s}"))
    ca("A4",      record.get(f"A4_{s}"))
    ca("A5",      record.get(f"A5_{s}"))

    # Street name components — single-valued
    ca("RD",       record.get("St_Name"))
    cae("PRM",     record.get("St_PreMod"))
    ca("PRD",      record.get("St_PreDir"))
    cae("STP",     record.get("St_PreTyp"))
    cdx2("STPS",   record.get("St_PreSep"))
    ca("STS",      record.get("St_PosTyp"))
    ca("POD",      record.get("St_PosDir"))
    cae("POM",     record.get("St_PosMod"))

    # House number — always from submitted ALI input (§7.2)
    etree.SubElement(civic, "{%s}HNO" % _NS_CA).text = str(hno)

    # Address number prefix — side-specific
    cae("HNP", record.get(f"AdNumPre_{s}"))

    # House suffix — pass-through, no GIS validation (§7.3, GAP-MCS-001)
    if house_suffix and str(house_suffix).strip():
        etree.SubElement(civic, "{%s}HNS" % _NS_CA).text = str(house_suffix).strip()

    # Postal fields — side-specific
    ca("PCN", record.get(f"PostComm_{s}"))
    ca("PC",  record.get(f"PostCode_{s}"))

    # Additional location info — free-text pass-through (§5.2, §7.6)
    if location and str(location).strip():
        etree.SubElement(civic, "{%s}LOC" % _NS_CA).text = str(location).strip()

    usage = etree.SubElement(geopriv, "{%s}usage-rules" % _NS_GP)
    etree.SubElement(usage, "{%s}retransmission-allowed" % _NS_GP).text = "true"
    etree.SubElement(geopriv, "{%s}method" % _NS_GP).text = "MSAG-Conversion"

    return etree.tostring(
        presence,
        xml_declaration=True,
        encoding="UTF-8",
        pretty_print=True,
    ).decode("utf-8")
