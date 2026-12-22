import unittest
from dataclasses import replace

from .exec_aux import CWD, EXECVE, PATH, PROCTITLE, SYSCALL, ExecutedFixture, PathFact, matches_exec


EXPECTED = ExecutedFixture(
    parent=225, child=230, executable=b"/cal/bin/python", cwd=b"/cal",
    argv=(b"/cal/bin/python", b"marker", b""),
    paths=(
        PathFact(b"/cal/bin/python", (0, 3), 8431, 0o100755, 0, 0),
        PathFact(b"/lib64/ld.so", (0, 3), 8771, 0o100755, 0, 0),
    ),
    title=b"/cal/bin/python\0marker",
)
ROWS = (
    (SYSCALL, b'arch=c000003e syscall=59 success=yes exit=0 items=2 ppid=225 pid=230 uid=1000 exe="/cal/bin/python" key="calibration"'),
    (EXECVE, b'argc=3 a0="/cal/bin/python" a1="marker" a2=""'),
    (CWD, b'cwd="/cal"'),
    (PATH, b'item=0 name="/cal/bin/python" inode=8431 dev=00:03 mode=0100755 ouid=0 ogid=0 nametype=NORMAL'),
    (PATH, b'item=1 name="/lib64/ld.so" inode=8771 dev=00:03 mode=0100755 ouid=0 ogid=0 nametype=NORMAL'),
    (PROCTITLE, b"proctitle=" + EXPECTED.title.hex().encode()),
)


def replace_row(index, old, new):
    return tuple((kind, body if i != index else body.replace(old, new)) for i, (kind, body) in enumerate(ROWS))


class ExecAuxControls(unittest.TestCase):
    def test_valid_groups_keep_execve_empty_argument_independent_of_proctitle(self):
        self.assertTrue(matches_exec(ROWS, EXPECTED))
        self.assertFalse(matches_exec(ROWS, replace(EXPECTED, argv=EXPECTED.argv[:-1])))

    def test_bad_parent_child_uid_and_audit_key_refuse(self):
        for old, new in ((b"ppid=225", b"ppid=222"), (b"pid=230", b"pid=231"),
                         (b"uid=1000", b"uid=0"), (b'key="calibration"', b'key="other"')):
            with self.subTest(field=old):
                self.assertFalse(matches_exec(replace_row(0, old, new), EXPECTED))

    def test_wrong_path_is_not_accepted_merely_because_it_parses(self):
        for old, new in ((b'/lib64/ld.so', b'/lib64/else.so'),
                         (b'inode=8771', b'inode=8770'), (b'dev=00:03', b'dev=01:03'),
                         (b'mode=0100755', b'mode=0100777'), (b'ogid=0', b'ogid=1000')):
            with self.subTest(field=old):
                self.assertFalse(matches_exec(replace_row(4, old, new), EXPECTED))

    def test_missing_duplicate_misordered_or_unexpected_auxiliary_rows_refuse(self):
        for rows in (ROWS[:4] + ROWS[5:], ROWS + (ROWS[4],),
                     ROWS[:3] + (ROWS[4], ROWS[3]) + ROWS[5:],
                     ROWS + ((998, b"opaque"),), replace_row(4, b"item=1", b"item=0")):
            with self.subTest(groups=rows):
                self.assertFalse(matches_exec(rows, EXPECTED))

    def test_mismatching_cwd_and_path_count_refuse(self):
        self.assertFalse(matches_exec(replace_row(2, b"/cal", b"/other"), EXPECTED))
        self.assertFalse(matches_exec(replace_row(0, b"items=2", b"items=1"), EXPECTED))
        fewer_rows = replace_row(0, b"items=2", b"items=0")
        without_paths = fewer_rows[:3] + fewer_rows[5:]
        self.assertFalse(matches_exec(without_paths, replace(EXPECTED, paths=())))

    def test_duplicate_or_malformed_kv_and_proctitle_refuse(self):
        self.assertFalse(matches_exec(replace_row(4, b"inode=8771", b"inode=2 inode=8771"), EXPECTED))
        self.assertFalse(matches_exec(replace_row(5, b"proctitle=", b"proctitle=ea"), EXPECTED))
        self.assertFalse(matches_exec(replace_row(5, b"proctitle=", b"proctitle=NOT_HEX"), EXPECTED))

    def test_argument_fragments_use_existing_exact_decoder(self):
        split = list(ROWS)
        split[1] = (EXECVE, b'argc=3 a0="/cal/bin/python" a1_len=12 a1[0]=6D6172')
        split.insert(2, (EXECVE, b'a1[1]=6B6572 a2=""'))
        self.assertTrue(matches_exec(split, EXPECTED))
        split[2] = (EXECVE, b'a1[2]=6B6572 a2=""')
        self.assertFalse(matches_exec(split, EXPECTED))

    def test_malformed_native_execve_rows_cannot_reconstruct_as_valid_arguments(self):
        for rows in (ROWS[:1] + ((EXECVE, b""),) + ROWS[1:],
                     ROWS[:2] + ((EXECVE, b""),) + ROWS[2:],
                     replace_row(1, b'a2=""', b"a2="),
                     replace_row(1, b'argc=3', b"argc=3 ")):
            with self.subTest(execve=rows):
                self.assertFalse(matches_exec(rows, EXPECTED))

    def test_fixed_native_scalar_spelling_is_required(self):
        for index, old, new in ((0, b"pid=230", b'pid="230"'),
                                (4, b"inode=8771", b'inode="8771"'),
                                (2, b'cwd="/cal"', b"cwd=/cal")):
            with self.subTest(field=old):
                self.assertFalse(matches_exec(replace_row(index, old, new), EXPECTED))
