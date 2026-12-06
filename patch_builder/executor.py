from dataclasses import dataclass


@dataclass(frozen=True)
class TestResult:
    exit: int | None
    timed_out: bool
    category: str
    log_path: str


import subprocess
from pathlib import Path


class DockerExecutor:
    """Runs a PR's selected tests in the pin test image (minimal: options added under test)."""

    def __init__(self, image: str, *, docker: str = "docker"):
        self.image = image
        self.docker = docker

    def run(self, export_dir, test_paths, timeout, *, log_path, name):
        argv = [self.docker, "run", "--rm", "--name", name, "-v", f"{Path(export_dir)}:/work", "-w", "/work",
                self.image, "bash", "scripts/run_tests.sh", "-j", "2", *test_paths]
        with open(log_path, "w") as log:
            proc = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT)
        return TestResult(exit=proc.returncode, timed_out=False,
                          category="pass" if proc.returncode == 0 else "failed", log_path=str(log_path))
