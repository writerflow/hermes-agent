"""Per-PR test executor (plan decision 8, TRD "Test executor").

`DockerExecutor` runs a PR's selected tests in the pin test image through upstream's
`scripts/run_tests.sh`. The container gets no network, no capabilities, no new privileges,
the invoking non-root user, a throwaway home on tmpfs and one bind mount: the export at /work.
The limits are indicative; re-measure them on the first real run.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class TestResult:
    __test__ = False  # not a pytest test class

    exit: int | None
    timed_out: bool
    category: str
    log_path: str


class TestExecutor(Protocol):
    __test__ = False

    def run(self, export_dir, test_paths, timeout, *, log_path, name) -> TestResult: ...


@dataclass(frozen=True)
class Limits:
    memory: str = "8g"
    cpus: str = "2"
    pids: int = 4096
    jobs: int = 2


class DockerExecutor:
    def __init__(self, image: str, limits: Limits = Limits(), *, docker: str = "docker"):
        self.image = image
        self.limits = limits
        self.docker = docker

    def argv(self, export_dir, test_paths, name: str) -> list[str]:
        uid, gid = os.getuid(), os.getgid()
        lim = self.limits
        return [
            self.docker, "run", "--rm", "--name", name,
            "--network", "none",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--user", f"{uid}:{gid}",
            "--tmpfs", "/home/tester:rw,mode=1777",
            "-e", "HOME=/home/tester",
            "-v", f"{Path(export_dir).resolve()}:/work",
            "-w", "/work",
            "--memory", lim.memory, "--cpus", lim.cpus, "--pids-limit", str(lim.pids),
            self.image,
            "bash", "scripts/run_tests.sh", "-j", str(lim.jobs), *test_paths,
        ]

    def _image_present(self) -> bool:
        proc = subprocess.run([self.docker, "image", "inspect", self.image], capture_output=True)
        return proc.returncode == 0

    def run(self, export_dir, test_paths, timeout, *, log_path, name) -> TestResult:
        log_path = Path(log_path)
        if os.getuid() == 0:
            log_path.write_text("refused: the executor runs tests as the invoking non-root account\n")
            return TestResult(exit=None, timed_out=False, category="executor-root", log_path=str(log_path))
        if not self._image_present():
            log_path.write_text(f"image {self.image} is not present; build it with scripts/build_pin_test_image.sh\n")
            return TestResult(exit=None, timed_out=False, category="image-missing", log_path=str(log_path))
        argv = self.argv(export_dir, test_paths, name)
        with open(log_path, "w") as log:
            log.write("$ " + " ".join(argv) + "\n")
            log.flush()
            try:
                proc = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run([self.docker, "kill", name], capture_output=True)
                subprocess.run([self.docker, "rm", "-f", name], capture_output=True)
                log.write(f"\ntimed out after {timeout} s; container {name} killed\n")
                return TestResult(exit=None, timed_out=True, category="timeout", log_path=str(log_path))
        if proc.returncode == 0:
            category = "pass"
        elif proc.returncode in (125, 126, 127):
            category = "executor-error"  # docker could not start the container or the command
        else:
            category = "failed"
        return TestResult(exit=proc.returncode, timed_out=False, category=category, log_path=str(log_path))
