import unittest
from dataclasses import replace

from .dispatcher_cut import EOE, HEADER
from .exec_aux import PROCTITLE, SYSCALL
from .marker_cut import MarkerFacts, live_cut
from .test_exec_aux import EXPECTED, ROWS


FORK = (15, 1, 40)
EXEC = (15, 2, 41)
FORK_PROGRAM = b"/cal/bin/controller"
FORK_TITLE = FORK_PROGRAM + b"\0marker-parent"
FORK_ROWS = (
    (SYSCALL, b'arch=c000003e syscall=56 success=yes exit=230 items=0 ppid=1 pid=225 uid=1000 exe="/cal/bin/controller" key="calibration"'),
    (PROCTITLE, b"proctitle=" + FORK_TITLE.hex().encode("ascii")),
)
FACTS = MarkerFacts("synthetic-marker", EXPECTED, FORK_PROGRAM, FORK_TITLE,
                    (15_001_000_005, 15_001_789_000), (15_002_000_005, 15_002_789_000))


def packet(kind, payload):
    return HEADER.pack(0, HEADER.size, kind, len(payload)) + payload


def event(key, kind, body=b""):
    second, millisecond, serial = key
    prefix = f"audit({second}.{millisecond:03d}:{serial}):".encode("ascii")
    return packet(kind, prefix + (b" " + body if body else b"") + b"\0")


def rows(key, pairs):
    return b"".join(event(key, kind, body) for kind, body in pairs)


AMBIENT = packet(1999, b"unclassified ambient row")
FORK_DATA = rows(FORK, FORK_ROWS)
EXEC_DATA = rows(EXEC, ROWS)
WIRE = FORK_DATA + EXEC_DATA + event(FORK, EOE) + AMBIENT + event(EXEC, EOE)


class LiveMarkerCut(unittest.TestCase):
    def test_cut_uses_later_end_and_preserves_ambient_bytes(self):
        self.assertEqual(live_cut(WIRE + AMBIENT, (FACTS,)),
                         ({"synthetic-marker": {"fork": list(FORK), "exec": list(EXEC)}}, len(WIRE)))
        self.assertIn(AMBIENT, WIRE[:live_cut(WIRE, (FACTS,))[1]])

    def test_unknown_or_outside_coarse_bracket_refuses(self):
        for fact in (replace(FACTS, exec_window=None),
                     replace(FACTS, exec_window=(15_003_000_000, 15_003_001_000)),
                     replace(FACTS, fork_window=(15_000_900_000, 15_000_999_999))):
            with self.subTest(fact=fact):
                with self.assertRaises(ValueError):
                    live_cut(WIRE, (fact,))

    def test_exact_millisecond_start_overlaps_an_inclusive_clock_reading(self):
        early = replace(FACTS, exec_window=(15_002_000_000, 15_002_000_000))
        self.assertEqual(live_cut(WIRE, (early,))[1], len(WIRE))

    def test_duplicate_or_substituted_controller_facts_are_not_accepted(self):
        for facts in ((FACTS, FACTS), (replace(FACTS, exec=replace(EXPECTED, child=299)),)):
            with self.subTest(facts=facts):
                with self.assertRaises(ValueError):
                    live_cut(WIRE, facts)

    def test_selected_malformed_auxiliary_rows_hold(self):
        malformed = FORK_DATA + rows(EXEC, ROWS[:-2] + ROWS[-1:]) + event(FORK, EOE) + event(EXEC, EOE)
        with self.assertRaises(ValueError):
            live_cut(malformed, (FACTS,))

    def test_duplicate_candidate_cannot_be_hidden_by_its_missing_auxiliary_rows(self):
        duplicate = (15, 2, 42)
        wire = WIRE + rows(duplicate, ROWS[:1]) + event(duplicate, EOE)
        with self.assertRaises(ValueError):
            live_cut(wire, (FACTS,))

    def test_noncanonical_syscall_scalar_cannot_hide_duplicate_cohort_candidate(self):
        duplicate = (15, 2, 42)
        kind, payload = ROWS[0]
        irregular = payload.replace(b"pid=230", b'pid="0230"')
        wire = WIRE + event(duplicate, kind, irregular) + event(duplicate, EOE)
        with self.assertRaises(ValueError):
            live_cut(wire, (FACTS,))

    def test_missing_positive_end_and_truncated_later_input_refuse(self):
        for prefix in (WIRE[: -len(event(EXEC, EOE))], WIRE + AMBIENT[:-1]):
            with self.subTest(prefix=len(prefix)):
                with self.assertRaises(ValueError):
                    live_cut(prefix, (FACTS,))

    def test_disallowed_numeric_equivalents_cannot_hide_a_duplicate_exec(self):
        duplicate = (15, 2, 42)
        kind, payload = ROWS[0]
        for spelling in (b"+230", b'" 230"', b"2_30"):
            with self.subTest(spelling=spelling):
                irregular = payload.replace(b"pid=230", b"pid=" + spelling)
                wire = WIRE + event(duplicate, kind, irregular) + event(duplicate, EOE)
                with self.assertRaises(ValueError):
                    live_cut(wire, (FACTS,))

    def test_definitively_earlier_exec_stamp_cannot_match_its_fork(self):
        early_exec = (15, 1, 41)
        later_fork = (15, 2, 40)
        cohort = replace(FACTS, fork_window=(15_001_000_000, 15_002_999_000),
                         exec_window=(15_001_000_000, 15_002_999_000))
        wire = rows(later_fork, FORK_ROWS) + rows(early_exec, ROWS) + event(later_fork, EOE) + event(early_exec, EOE)
        with self.assertRaises(ValueError):
            live_cut(wire, (cohort,))

    def test_same_printed_millisecond_with_reverse_serial_and_completion_order_is_eligible(self):
        fork = (15, 1, 44)
        executed = (15, 1, 39)
        cohort = replace(FACTS, exec_window=(15_001_000_000, 15_001_789_000))
        wire = rows(executed, ROWS) + rows(fork, FORK_ROWS) + event(executed, EOE) + AMBIENT + event(fork, EOE)
        self.assertEqual(live_cut(wire, (cohort,))[1], len(wire))
