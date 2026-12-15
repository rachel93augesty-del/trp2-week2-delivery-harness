"""Policy boundaries: day counting, windows, the $250 line, rounding, the change order."""

from datetime import date

import pytest

from harness.desk.examples import EXAMPLES, gate, order
from harness.desk.model import parse_order
from harness.desk.policy import HOLIDAY, POLICY_V1, decide, policy_from_change, prorate
from harness.desk.reader import read

CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 "
    "days for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on "
    "the credit amount, after the label fee. And finance wants to see more of the refunds: the "
    "approval limit drops to $150. Everything else stays the same.")


def one(paid=10000, delivered="2026-11-01", **line):
    return parse_order(order("O", delivered, [{"line_id": "L1", "sku": "S", "name": "Jacket",
                                               "paid": paid, **line}]))


def run(text, o, today, policy=POLICY_V1, returns=0):
    return decide(policy=policy, facts=read(text), order=o, lines=o.item_lines,
                  kit_parts={}, returns_90d=returns, today=today)


def test_examples_pass_v1():
    assert gate(POLICY_V1) == []


def test_examples_pass_holiday():
    assert gate(HOLIDAY, holiday=True) == []


def test_change_order_text_reads_as_holiday_policy():
    p = policy_from_change(CHANGE_TEXT, POLICY_V1)
    assert {k: v for k, v in p.to_json().items() if k != "name"} == \
           {k: v for k, v in HOLIDAY.to_json().items() if k != "name"}


@pytest.mark.parametrize("day,outcome", [(0, "refund"), (30, "refund"), (31, "offer"), (60, "offer"),
                                         (61, "decline")])
def test_day_boundaries(day, outcome):
    o = one(delivered="2026-09-01")
    today = date.fromordinal(date(2026, 9, 1).toordinal() + day)
    assert run("unused, tags on", o, today).outcome == outcome


def test_250_exactly_needs_no_approval():
    d = run("unused", one(paid=25800), date(2026, 11, 5))
    assert d.total == 25000 and not d.needs_approval(POLICY_V1)


def test_250_01_needs_approval():
    d = run("unused", one(paid=25801), date(2026, 11, 5))
    assert d.total == 25001 and d.needs_approval(POLICY_V1)


def test_holiday_150_boundary():
    assert not run("unused", one(paid=15800), date(2026, 11, 5), HOLIDAY).needs_approval(HOLIDAY)
    assert run("unused", one(paid=15801), date(2026, 11, 5), HOLIDAY).needs_approval(HOLIDAY)


def test_holiday_window_only_for_nov15_to_dec31_deliveries():
    inside = one(delivered="2026-11-15")
    outside = one(delivered="2026-11-14")
    assert run("unused", inside, date(2026, 12, 30), HOLIDAY).outcome == "refund"   # day 45
    assert run("unused", inside, date(2026, 12, 31), HOLIDAY).outcome == "offer"    # day 46
    # Delivered Nov 14 is outside the range, so it keeps 30 days: Dec 14 is day 30, Dec 15 day 31.
    assert run("unused", outside, date(2026, 12, 14), HOLIDAY).outcome == "refund"
    assert run("unused", outside, date(2026, 12, 15), HOLIDAY).outcome == "offer"


def test_holiday_outside_range_keeps_30_days():
    o = one(delivered="2026-11-10")
    assert run("unused", o, date(2026, 12, 10), HOLIDAY).outcome == "refund"   # day 30
    assert run("unused", o, date(2026, 12, 11), HOLIDAY).outcome == "offer"    # day 31


def test_three_returns_ok_four_hand_off():
    o = one()
    assert run("unused", o, date(2026, 11, 5), returns=3).outcome == "refund"
    assert run("unused", o, date(2026, 11, 5), returns=4).outcome == "hand_off"


def test_open_dispute_hand_off():
    o = parse_order(order("O", "2026-11-01", [{"line_id": "L1", "sku": "S", "name": "J", "paid": 100}],
                          dispute=True))
    assert run("unused", o, date(2026, 11, 5)).outcome == "hand_off"


def test_legal_threat_hand_off():
    assert run("Refund me or my lawyer will sue.", one(), date(2026, 11, 5)).outcome == "hand_off"


def test_defect_after_a_year_declined():
    assert run("The zipper broke.", one(delivered="2025-11-01"), date(2026, 11, 2)).outcome == "decline"


def test_defect_on_final_sale_still_covered():
    o = one(final_sale=True)
    assert run("It stopped working after a week.", o, date(2026, 11, 20)).outcome == "replacement"


def test_worn_defective_still_covered():
    assert run("I wore the boots twice and the sole came apart, it's defective.", one(),
               date(2026, 12, 20)).outcome == "replacement"


def test_rounding_half_up():
    assert prorate(12000, 6000, 14000) == 5143


def test_reader_negation():
    f = read("The jacket is not damaged and never used, I just don't like the colour.")
    assert not f.defective and not f.used and f.unused_stated


def test_reader_tags_are_not_parts():
    assert not read("Returning it without the tags, unused otherwise").missing_parts
