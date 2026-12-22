import hashlib
import unittest
from copy import deepcopy
from dataclasses import replace

from .marker_receipt import verify_marker_receipt
from .test_marker_cut import AMBIENT, EXEC, FACTS, FORK, WIRE


REQUEST = dict(boot="guest-boot", fixture="marker-cohort", nonce="declared-nonce")
RECORDER = dict(boot=REQUEST["boot"], pid=1, birth=60, uid=0)
DAEMON = dict(boot=REQUEST["boot"], pid=2, birth=40, uid=0)
BEFORE = dict(daemon=DAEMON, observed_at=10, complete=True, kernel_loss=0, overflow=False, suspended=False)
AFTER = dict(BEFORE, observed_at=200)
RECEIPT = dict(
    request=REQUEST,
    recorder=RECORDER,
    sealed_at=100,
    events={FACTS.label: {"fork": list(FORK), "exec": list(EXEC)}},
    byte_count=len(WIRE),
    sha256=hashlib.sha256(WIRE).hexdigest(),
)


class HostMarkerReceipt(unittest.TestCase):
    def check(self, *, raw=WIRE, facts=(FACTS,), receipt=RECEIPT, labels=(FACTS.label,), received_at=150,
              receive_deadline=180, before=BEFORE, after=AFTER):
        return verify_marker_receipt(raw, facts, REQUEST, RECORDER, receipt, declared_labels=labels,
                                     received_at=received_at, receive_deadline=receive_deadline,
                                     before=before, after=after, daemon=DAEMON)

    def test_received_marker_receipt_with_matching_capture_and_status_passes(self):
        self.assertTrue(self.check())

    def test_extra_and_partial_bytes_refuse(self):
        self.assertFalse(self.check(raw=WIRE + AMBIENT))
        self.assertFalse(self.check(raw=WIRE[:-1], receipt=dict(
            RECEIPT, byte_count=len(WIRE) - 1, sha256=hashlib.sha256(WIRE[:-1]).hexdigest())))

    def test_wrong_event_key_refuses_even_when_digest_matches(self):
        receipt = deepcopy(RECEIPT)
        receipt["events"][FACTS.label]["exec"][2] += 1
        self.assertFalse(self.check(receipt=receipt))

    def test_a_different_nonce_or_recorder_lifetime_refuses(self):
        self.assertFalse(self.check(receipt=dict(RECEIPT, request=dict(REQUEST, nonce="different"))))
        self.assertFalse(self.check(receipt=dict(RECEIPT, recorder=dict(RECORDER, birth=61))))
        self.assertFalse(self.check(receipt=dict(RECEIPT, recorder=dict(RECORDER, pid=True))))

    def test_missing_receive_or_wrong_order_refuses(self):
        for received_at in (None, True, 99, 200):
            with self.subTest(received_at=received_at):
                self.assertFalse(self.check(received_at=received_at))
        self.assertFalse(self.check(before=dict(BEFORE, observed_at=100)))

    def test_consistent_subset_cannot_satisfy_the_declared_cohort(self):
        self.assertFalse(self.check(labels=(FACTS.label, "required-terminal")))
        self.assertFalse(self.check(labels=("different-marker",)))

    def test_late_receive_between_the_seal_and_after_status_refuses(self):
        self.assertFalse(self.check(received_at=180, receive_deadline=180))
        self.assertFalse(self.check(received_at=181, receive_deadline=180))
        self.assertFalse(self.check(receive_deadline=None))
        self.assertFalse(self.check(receive_deadline=True))

    def test_loss_and_daemon_restart_refuse(self):
        self.assertFalse(self.check(after=dict(AFTER, kernel_loss=1)))
        self.assertFalse(self.check(before=dict(BEFORE, overflow=True)))
        self.assertFalse(self.check(after=dict(AFTER, suspended=True)))
        self.assertFalse(self.check(after=dict(AFTER, daemon=dict(DAEMON, birth=41))))

    def test_incomplete_independent_facts_stay_unverified(self):
        self.assertFalse(self.check(facts=(replace(FACTS, exec=None),)))

    def test_numeric_aliases_do_not_count_as_decoded_path_observations(self):
        path, loader = FACTS.exec.paths
        for altered in (replace(path, uid=False), replace(path, device=(False, 3.0)),
                        replace(path, inode=float(path.inode)), replace(path, mode=float(path.mode))):
            with self.subTest(altered=altered):
                fact = replace(FACTS, exec=replace(FACTS.exec, paths=(altered, loader)))
                self.assertFalse(self.check(facts=(fact,)))
