"""Hypothesis law tests for sref-reader."""

from __future__ import annotations

import math
import unittest
from fractions import Fraction

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import sref_reader
from sref_reader import rational, registry

CATALOG = sref_reader.unit_registry()
PHYSICAL_BY_DIM: dict[str, list[str]] = {}
NONPHYSICAL_UNITS: list[str] = []
for _uid, _unit in CATALOG.units.items():
    if _unit.physical:
        PHYSICAL_BY_DIM.setdefault(_unit.dimension, []).append(_uid)
    else:
        NONPHYSICAL_UNITS.append(_uid)
NON_TEMP_DIMS = [dim for dim in sorted(PHYSICAL_BY_DIM) if dim != "temperature"]

LAW_SETTINGS = settings(
    max_examples=50,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)

SMALL_POS = st.integers(min_value=1, max_value=10_000)
NONNEG_RAT = st.builds(Fraction, st.integers(min_value=0, max_value=10_000), SMALL_POS)
POS_RAT = st.builds(Fraction, SMALL_POS, SMALL_POS)
SIGNED_RAT = st.builds(Fraction, st.integers(min_value=-10_000, max_value=10_000), SMALL_POS)


class ReaderRationalLaws(unittest.TestCase):
    @LAW_SETTINGS
    @given(SIGNED_RAT)
    def test_format_parse_round_trip(self, value: Fraction) -> None:
        text = rational.to_string(value)
        self.assertEqual(rational.parse(text, signed=True), value)
        self.assertTrue(rational.is_canonical(text, signed=True))

    @LAW_SETTINGS
    @given(
        st.integers(min_value=1, max_value=500),
        st.integers(min_value=1, max_value=500),
        st.integers(min_value=2, max_value=10),
    )
    def test_rejects_noncanonical_forms(self, num: int, den: int, factor: int) -> None:
        self.assertFalse(rational.is_canonical(f"{num * factor}/{den * factor}"))
        self.assertFalse(rational.is_canonical(f"{num}/1"))
        self.assertFalse(rational.is_canonical("-0", signed=True))
        self.assertFalse(rational.is_canonical(str(rational.UINT64_MAX + 1)))
        g = math.gcd(num, den)
        rn, rd = num // g, den // g
        text = str(rn) if rd == 1 else f"{rn}/{rd}"
        self.assertTrue(rational.is_canonical(text))


class ReaderConversionLaws(unittest.TestCase):
    @LAW_SETTINGS
    @given(dim=st.sampled_from(sorted(PHYSICAL_BY_DIM)), approx=st.booleans(), value=NONNEG_RAT)
    def test_same_unit_identity_preserves_exactness(
        self, *, dim: str, approx: bool, value: Fraction
    ) -> None:
        for uid in PHYSICAL_BY_DIM[dim]:
            inp: dict[str, object] = {"value": rational.to_string(value)}
            if approx:
                inp["approximate"] = True
            out = CATALOG.convert_amount(inp, uid, uid)
            self.assertEqual(out["value"], rational.to_string(value))
            self.assertEqual(bool(out.get("approximate", False)), approx)

    @LAW_SETTINGS
    @given(st.sampled_from(sorted(PHYSICAL_BY_DIM)), st.data(), NONNEG_RAT)
    def test_invertibility_and_transitivity(
        self, dim: str, data: st.DataObject, value: Fraction
    ) -> None:
        a = data.draw(st.sampled_from(PHYSICAL_BY_DIM[dim]))
        b = data.draw(st.sampled_from(PHYSICAL_BY_DIM[dim]))
        c = data.draw(st.sampled_from(PHYSICAL_BY_DIM[dim]))
        ab, inexact_ab = CATALOG.convert(value, a, b)
        aba, _ = CATALOG.convert(ab, b, a)
        self.assertEqual(aba, value)
        bc, inexact_bc = CATALOG.convert(ab, b, c)
        ac, inexact_ac = CATALOG.convert(value, a, c)
        self.assertEqual(bc, ac)
        if inexact_ac:
            self.assertTrue(inexact_ab or inexact_bc)

    @LAW_SETTINGS
    @given(st.sampled_from(NON_TEMP_DIMS), st.data(), NONNEG_RAT, POS_RAT)
    def test_linearity_and_negative_rejection(
        self, dim: str, data: st.DataObject, value: Fraction, factor: Fraction
    ) -> None:
        a = data.draw(st.sampled_from(PHYSICAL_BY_DIM[dim]))
        b = data.draw(st.sampled_from(PHYSICAL_BY_DIM[dim]))
        cx, _ = CATALOG.convert(value, a, b)
        ckx, _ = CATALOG.convert(factor * value, a, b)
        self.assertEqual(ckx, factor * cx)
        with self.assertRaises(registry.NegativeAmountError):
            CATALOG.convert(-factor, a, b)


if __name__ == "__main__":
    unittest.main()
