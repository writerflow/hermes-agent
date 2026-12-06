from dataclasses import dataclass


@dataclass(frozen=True)
class TestResult:
    exit: int | None
    timed_out: bool
    category: str
    log_path: str
