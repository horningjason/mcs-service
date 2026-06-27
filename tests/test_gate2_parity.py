"""
Tests for _parity_ok (§6.2 Step 6) and the Z-parity Gate 2 integration path.
"""

import pytest
import pandas as pd

from src.conversion.gate2 import _parity_ok, run
from src.conversion.models import Gate2Error


# ---------------------------------------------------------------------------
# Unit tests — _parity_ok
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("hno,parity,expected", [
    # O — odd only
    (101, "O", True),
    (100, "O", False),
    (101, "o", True),   # case-insensitive
    # E — even only
    (100, "E", True),
    (101, "E", False),
    (100, "e", True),
    # B — both
    (100, "B", True),
    (101, "B", True),
    # 0 (numeral zero) — treated as B
    (100, "0", True),
    (101, "0", True),
    # blank / None — treated as B
    (100, "",   True),
    (101, "",   True),
    (100, None, True),
    # Z — excluded regardless of HNO, including 0
    (0,   "Z", False),
    (1,   "Z", False),
    (100, "Z", False),
    (101, "Z", False),
    (100, "z", False),  # case-insensitive
])
def test_parity_ok_values(hno, parity, expected):
    assert _parity_ok(hno, parity) == expected


def test_parity_ok_unrecognized_returns_false(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="src.conversion.gate2"):
        result = _parity_ok(100, "X")
    assert result is False
    assert "Unrecognized Parity" in caplog.text


# ---------------------------------------------------------------------------
# Helpers — minimal RCL DataFrame builder
# ---------------------------------------------------------------------------

def _minimal_rcl(
    from_l=1, to_l=199, parity_l="O",
    from_r=2, to_r=200, parity_r="E",
    state="ND",
    community="BISMARCK",
    lst_name="MAIN ST",
) -> pd.DataFrame:
    return pd.DataFrame([{
        "A1_L": state, "A1_R": state,
        "LSt_PreDir": None,
        "LSt_Name": lst_name,
        "LSt_Typ": None,
        "LSt_PosDir": None,
        "FromAddr_L": float(from_l), "ToAddr_L": float(to_l),
        "FromAddr_R": float(from_r), "ToAddr_R": float(to_r),
        "Parity_L": parity_l, "Parity_R": parity_r,
        "MSAGComm_L": community, "MSAGComm_R": community,
        "NGUID": "test-nguid-001",
    }])


# ---------------------------------------------------------------------------
# Integration tests — Z parity via gate2.run()
# ---------------------------------------------------------------------------

class TestZParity:
    """A segment with Parity_L='Z' and Parity_R='Z' must always yield HTTP 468."""

    def _run(self, hno: int) -> None:
        rcl = _minimal_rcl(
            from_l=0, to_l=0, parity_l="Z",
            from_r=0, to_r=0, parity_r="Z",
        )
        run(
            house_number=hno,
            state="ND",
            street="MAIN ST",
            community="BISMARCK",
            rcl=rcl,
        )

    def test_z_parity_hno_zero(self):
        with pytest.raises(Gate2Error):
            self._run(0)

    def test_z_parity_odd(self):
        with pytest.raises(Gate2Error):
            self._run(1)

    def test_z_parity_even(self):
        with pytest.raises(Gate2Error):
            self._run(100)

    def test_z_parity_odd_large(self):
        with pytest.raises(Gate2Error):
            self._run(999)


# ---------------------------------------------------------------------------
# Regression — B/0/blank parity still passes
# ---------------------------------------------------------------------------

class TestPassThroughParity:
    """B, 0, and blank parity values must not exclude valid house numbers."""

    @pytest.mark.parametrize("parity", ["B", "0", "", None])
    def test_pass_through_left_side_only(self, parity):
        # HNO=100 is in L range (1–199) but outside R range (200–300),
        # so only the L side candidate survives and no ambiguity arises.
        rcl = _minimal_rcl(
            from_l=1, to_l=199, parity_l=parity,
            from_r=200, to_r=300, parity_r=parity,
        )
        record, side = run(
            house_number=100,
            state="ND",
            street="MAIN ST",
            community="BISMARCK",
            rcl=rcl,
        )
        assert side == "L"


# ---------------------------------------------------------------------------
# Regression — O/E parity still filters correctly
# ---------------------------------------------------------------------------

class TestOEParity:
    def test_odd_hno_matches_O_left_side(self):
        # L=O, R=E; HNO=101 (odd) → L passes, R fails → only L survives.
        rcl = _minimal_rcl(
            from_l=1, to_l=199, parity_l="O",
            from_r=2, to_r=200, parity_r="E",
        )
        record, side = run(
            house_number=101,
            state="ND",
            street="MAIN ST",
            community="BISMARCK",
            rcl=rcl,
        )
        assert side == "L"

    def test_even_hno_rejected_by_O_parity(self):
        rcl = _minimal_rcl(
            from_l=1, to_l=199, parity_l="O",
            from_r=1, to_r=199, parity_r="O",
        )
        with pytest.raises(Gate2Error):
            run(
                house_number=100,
                state="ND",
                street="MAIN ST",
                community="BISMARCK",
                rcl=rcl,
            )

    def test_even_hno_matches_E_right_side(self):
        # L=O, R=E; HNO=100 (even) → L fails, R passes → only R survives.
        rcl = _minimal_rcl(
            from_l=1, to_l=199, parity_l="O",
            from_r=2, to_r=200, parity_r="E",
        )
        record, side = run(
            house_number=100,
            state="ND",
            street="MAIN ST",
            community="BISMARCK",
            rcl=rcl,
        )
        assert side == "R"

    def test_odd_hno_rejected_by_E_parity(self):
        rcl = _minimal_rcl(
            from_l=2, to_l=200, parity_l="E",
            from_r=2, to_r=200, parity_r="E",
        )
        with pytest.raises(Gate2Error):
            run(
                house_number=101,
                state="ND",
                street="MAIN ST",
                community="BISMARCK",
                rcl=rcl,
            )
