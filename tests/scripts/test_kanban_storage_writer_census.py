"""Synthetic behavior contracts for the fail-closed Kanban storage writer census."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]
_CHECK = REPO / "scripts" / "check_kanban_storage_writers.py"
_PYPROJECT = """
[project]
name = "fixture"
version = "0"
[project.scripts]
fixture = "rootmod:main"
[tool.setuptools.packages.find]
include = ["app", "app.*", "plugins", "plugins.*"]
"""


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    source = {
        "pyproject.toml": _PYPROJECT,
        "setup.py": "def _root_py_modules(): ...\n",
        "app/__init__.py": "",
        "plugins/__init__.py": "",
        "rootmod.py": "def main(): pass\n",
        **files,
    }
    for relative, text in source.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, timeout=30)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, timeout=30)
    return tmp_path


def _run(repo: Path, allowlist: Path | None = None) -> tuple[subprocess.CompletedProcess[str], dict]:
    command = [sys.executable, str(_CHECK), "--root", str(repo), "--json"]
    if allowlist is not None:
        command += ["--allowlist", str(allowlist)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    output = result.stdout + result.stderr
    assert "not implemented" not in output
    assert result.stdout.startswith("{")
    return result, json.loads(result.stdout)


def _write_allowlist(path: Path, entries: list[dict]) -> Path:
    path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")
    return path


def test_check_registers_kanban_storage_writer_guard():
    result = subprocess.run(
        [sys.executable, "scripts/check", "--only", "kanban-storage-writers"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    output = result.stdout + result.stderr
    assert "unknown or no check name" not in output
    assert result.returncode == 0, output
    assert "scripts/check: 1 checks, ok" in output
    assert result.returncode != 2


def test_inventory_resolves_alias_wrappers_and_indirect_execute(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": """
SQL = "UPDATE tasks SET status = ? WHERE id = ?"
def wrapper(run, statement):
    run(statement, ("blocked", "t1"))
def write(conn):
    execute = conn.execute
    wrapper(execute, SQL)
""",
    })
    result, report = _run(repo)
    assert result.returncode == 1
    assert len(report["inventory"]) == 1
    item = report["inventory"][0]
    assert item["path"] == "app/writers.py"
    assert item["function"] == "write"
    assert item["sink_ordinal"] == 1
    assert item["effects"] == ["tasks.update.status"]
    assert len(item["statement_hash"]) == 64


@pytest.mark.parametrize("builder", [
    'PREFIX + " status = ? WHERE id = ?"',
    '"UPDATE %s SET status = ? WHERE id = ?" % "tasks"',
    '"UPDATE {} SET status = ? WHERE id = ?".format("tasks")',
    'f"UPDATE {TABLE} SET status = ? WHERE id = ?"',
    '" ".join(["UPDATE", "tasks", "SET status = ? WHERE id = ?"])',
    'statement("tasks")',
])
def test_finite_sql_construction_is_resolved(tmp_path, builder):
    repo = _repo(tmp_path, {
        "app/writers.py": f'''TABLE = "tasks"
PREFIX = "UPDATE tasks SET"
def statement(table):
    return "UPDATE " + table + " SET status = ? WHERE id = ?"
def write(conn):
    sql = {builder}
    conn.execute(sql)
''',
    })
    result, report = _run(repo)
    assert result.returncode == 1
    assert report["inventory"][0]["effects"] == ["tasks.update.status"]
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]


def test_finite_sql_resolves_keyword_format_arguments(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
INDEX_SQL = "CREATE {if_not_exists}INDEX task_status ON tasks(status)"
def write(conn):
    conn.execute(INDEX_SQL.format(if_not_exists="IF NOT EXISTS "))
''',
    })

    result, report = _run(repo)

    assert result.returncode == 0
    assert report["inventory"] == []
    assert report["problems"] == []


@pytest.mark.parametrize("placeholder_builder", [
    '",".join("?" * len(task_ids))',
    '",".join(["?"] * len(task_ids))',
    '", ".join("?" for _ in task_ids)',
])
def test_runtime_placeholder_count_does_not_hide_fixed_protected_effect(tmp_path, placeholder_builder):
    repo = _repo(tmp_path, {
        "app/writers.py": f'''
from hermes_cli import kanban_db
def write(conn, task_ids):
    placeholders = {placeholder_builder}
    conn.execute(f"UPDATE tasks SET status='triage' WHERE id IN ({{placeholders}})", task_ids)
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"][0]["effects"] == ["tasks.update.status"]
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]


def test_random_savepoint_names_do_not_hide_unresolved_or_protected_sql(tmp_path):
    repo = _repo(tmp_path, {
        "app/kanban_txn.py": '''
import secrets

def write(conn, external):
    name = f"hermes_nested_{secrets.token_hex(8)}"
    conn.execute(f"SAVEPOINT {name}")
    conn.execute(f"ROLLBACK TO {name}")
    conn.execute(f"RELEASE {name}")
    conn.execute(f"SAVEPOINT {external}")
    conn.executescript(f"SAVEPOINT {name}; DELETE FROM tasks")
    conn.execute("DELETE FROM tasks")

def write_augmented(conn, external):
    name = f"hermes_nested_{secrets.token_hex(8)}"
    name += external
    conn.execute(f"SAVEPOINT {name}")

def write_global(conn):
    global global_name
    global_name = f"hermes_nested_{secrets.token_hex(8)}"
    conn.execute(f"SAVEPOINT {global_name}")
''',
    })
    result, report = _run(repo)

    assert result.returncode == 1
    assert sorted(problem["kind"] for problem in report["problems"]) == [
        "unallowlisted-writer", "unresolved-sql", "unresolved-sql", "unresolved-sql", "unresolved-sql",
    ]
    assert [item["effects"] for item in report["inventory"]] == [["tasks.delete"]]


@pytest.mark.parametrize("binding", [
    "import other as secrets",
    "from other import opaque as secrets",
    "def secrets(): pass",
    "class secrets: pass",
])
def test_shadowed_secrets_binding_cannot_prove_a_savepoint(tmp_path, binding):
    repo = _repo(tmp_path, {
        "app/kanban_txn.py": f'''
import secrets

def write(conn):
    {binding}
    name = f"hermes_nested_{{secrets.token_hex(8)}}"
    conn.execute(f"SAVEPOINT {{name}}")
''',
    })
    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_finite_list_appends_resolve_all_protected_sql_variants(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
def write(conn, title=None, body=None):
    assignments = ["status = 'todo'"]
    if title is not None:
        assignments.append("title = ?")
    if body is not None:
        assignments.append("body = ?")
    conn.execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE id = ?")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert len(report["inventory"]) == 4
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("tasks.update.status",),
    }
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]


def test_finite_branches_and_cte_dml_are_all_inventoried(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": """
def write(conn, replace):
    sql = ("WITH chosen AS (SELECT 1) UPDATE tasks SET status='blocked'" 
           if replace else 'InSeRt Or RePlAcE INTO "task_events" (task_id) VALUES (?)')
    conn.execute(sql)
""",
    })
    result, report = _run(repo)
    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_events.insert",), ("tasks.update.status",),
    }


def test_insert_upsert_delete_and_trigger_effects_are_classified(tmp_path):
    repo = _repo(tmp_path, {
        "plugins/demo/writers.py": """
def write(conn):
    conn.executescript('''
      INSERT INTO tasks (id, status) VALUES ('t', 'ready')
        ON CONFLICT(id) DO UPDATE SET status='blocked';
      DELETE FROM task_links WHERE child_id='t';
      CREATE TRIGGER task_guard AFTER UPDATE ON tasks
        BEGIN INSERT INTO task_events(task_id) VALUES (NEW.id); END;
    ''')
    conn.executemany("INSERT INTO task_events(task_id) VALUES (?)", [("t",)])
""",
    })
    result, report = _run(repo)
    assert result.returncode == 1
    effects = {effect for item in report["inventory"] for effect in item["effects"]}
    assert {"tasks.insert", "tasks.update.status", "task_links.delete",
            "schema.trigger.tasks", "task_events.insert"} <= effects
    assert {item["path"] for item in report["inventory"]} == {"plugins/demo/writers.py"}


def test_root_modules_and_packaged_plugin_roots_are_scanned_but_untracked_files_are_not(tmp_path):
    repo = _repo(tmp_path, {
        "rootmod.py": "def main(conn): conn.execute(\"UPDATE tasks SET status='blocked'\")\n",
        "plugins/demo/writer.py": "def write(conn): conn.execute(\"DELETE FROM tasks\")\n",
        "outside/writer.py": "def write(conn): conn.execute(\"DELETE FROM tasks\")\n",
    })
    (repo / "app/untracked.py").write_text(
        "def write(conn): conn.execute(\"DELETE FROM tasks\")\n", encoding="utf-8")
    result, report = _run(repo)
    assert result.returncode == 1
    assert {item["path"] for item in report["inventory"]} == {
        "plugins/demo/writer.py", "rootmod.py",
    }


@pytest.mark.parametrize(("source", "kind"), [
    ("def broken(:\n", "parse-error"),
    ("from hermes_cli import kanban_db\ndef write(conn, sql): conn.execute(sql)\n", "unresolved-sql"),
    ("from hermes_cli import kanban_db\ndef write(conn, table): conn.execute(f'UPDATE {table} SET status=1')\n", "unresolved-sql"),
    ("from hermes_cli import kanban_db\ndef write(conn):\n    sink = mystery.execute\n    sink(unknown)\n", "unresolved-alias"),
])
def test_parse_dynamic_identifier_and_alias_fail_closed(tmp_path, source, kind):
    repo = _repo(tmp_path, {"app/writers.py": source})
    result, report = _run(repo)
    assert result.returncode == 1
    assert kind in {problem["kind"] for problem in report["problems"]}


def test_non_sql_execute_receivers_are_not_treated_as_database_sinks(tmp_path):
    repo = _repo(tmp_path, {
        "agent/__init__.py": "",
        "agent/relay_tools.py": "def execute(command): return command\n",
        "app/writers.py": '''
from hermes_cli import kanban_db
from agent import relay_tools
def dispatch(command):
    return relay_tools.execute(command)
''',
    })

    result, report = _run(repo)

    assert result.returncode == 0
    assert report["inventory"] == []
    assert report["problems"] == []


def test_private_sql_wrapper_resolves_only_when_all_call_sites_are_finite(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
def _run(conn, sql):
    conn.execute(sql)
def write(conn):
    _run(conn, "UPDATE tasks SET status='ready' WHERE id='t1'")
    _run(conn, "DELETE FROM task_links WHERE child_id='t1'")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_links.delete",), ("tasks.update.status",),
    }
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]

    source = (repo / "app/writers.py").read_text(encoding="utf-8")
    (repo / "app/writers.py").write_text(
        source + "\ndef unsafe(conn, sql):\n    _run(conn, sql)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, timeout=30)

    result, report = _run(repo)

    assert result.returncode == 1
    assert "unresolved-sql" in {problem["kind"] for problem in report["problems"]}


def test_private_helper_parameters_require_all_call_sites_to_be_finite(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
def _delete(conn, table):
    conn.execute("SELECT 1")
    statement = f"DELETE FROM {table}"
    conn.execute(statement)
def write(conn):
    _delete(conn, "task_links")
    _delete(conn, "task_events")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_events.delete",), ("task_links.delete",),
    }
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]

    source = (repo / "app/writers.py").read_text(encoding="utf-8")
    (repo / "app/writers.py").write_text(
        source + "\ndef unsafe(conn, table):\n    _delete(conn, table)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, timeout=30)

    _, report = _run(repo)

    assert "unresolved-sql" in {problem["kind"] for problem in report["problems"]}


def test_private_keyword_only_parameters_require_all_call_sites_to_be_finite(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
def _delete(conn, table, *, suffix=""):
    statement = f"DELETE FROM {table}{suffix}"
    conn.execute(statement)
def write(conn):
    _delete(conn, "task_links")
    _delete(conn, "task_events", suffix=" WHERE id < 10")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_events.delete",), ("task_links.delete",),
    }
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]


def test_local_class_execute_receiver_is_not_a_database_sink(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
class CommandRunner:
    def execute(self, command):
        return command

def dispatch(conn, sql):
    runner = CommandRunner()
    runner.execute(sql)
    conn.execute(sql)
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_typed_command_execute_receivers_are_not_database_sinks(tmp_path):
    repo = _repo(tmp_path, {
        "agent/__init__.py": "",
        "agent/runner.py": '''
class CommandEnvironment:
    def execute(self, command: str, **kwargs) -> dict:
        raise NotImplementedError
''',
        "app/writers.py": '''
from hermes_cli import kanban_db
from agent.runner import CommandEnvironment

class DockerEnvironment(CommandEnvironment):
    def execute(self, command: str) -> dict:
        return super().execute(command)

def dispatch(env: CommandEnvironment, command, conn, sql):
    env.execute(command)
    conn.execute(sql)
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_imported_finite_constants_resolve_without_evaluating_imports(tmp_path):
    repo = _repo(tmp_path, {
        "agent/fragments.py": '''
SUFFIX = " AND child_id='t1'"
def make_suffix(): return " AND child_id='unsafe'"
UNSAFE = make_suffix()
''',
        "app/writers.py": '''
from hermes_cli import kanban_db
from agent.fragments import SUFFIX as suffix, UNSAFE as unsafe
from agent import fragments

def write(conn):
    conn.execute("DELETE FROM task_links WHERE 1=1" + suffix)
    conn.execute("DELETE FROM task_links WHERE 1=1" + unsafe)
    conn.execute("DELETE FROM task_links WHERE 1=1" + fragments.SUFFIX)
    conn.execute("DELETE FROM task_links WHERE 1=1" + fragments.UNSAFE)
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert [tuple(item["effects"]) for item in report["inventory"]] == [
        ("task_links.delete",), ("task_links.delete",),
    ]
    kinds = [problem["kind"] for problem in report["problems"]]
    assert kinds.count("unresolved-sql") == 2
    assert kinds.count("unallowlisted-writer") == 2


def test_finite_numeric_literals_resolve_without_blessing_dynamic_values(tmp_path):
    repo = _repo(tmp_path, {
        "app/kanban_configure.py": '''
from hermes_cli import kanban_db
LIMIT = 64 * 1024
def configure(conn, dynamic_timeout):
    conn.execute(f"PRAGMA busy_timeout={LIMIT}")
    conn.execute(f"PRAGMA busy_timeout={dynamic_timeout}")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_finite_integer_conversion_resolves_without_blessing_dynamic_values(tmp_path):
    repo = _repo(tmp_path, {
        "app/kanban_configure.py": '''
from hermes_cli import kanban_db
LEVEL = "2"
def configure(conn, dynamic_level):
    conn.execute(f"PRAGMA synchronous={int(LEVEL)}")
    conn.execute(f"PRAGMA synchronous={int(dynamic_level)}")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_finite_string_replacement_resolves_without_blessing_dynamic_values(tmp_path):
    repo = _repo(tmp_path, {
        "app/kanban_configure.py": '''
from hermes_cli import kanban_db
INDEX = 'idx"safe'
def configure(conn, dynamic_name):
    escaped = INDEX.replace('"', '""')
    conn.execute(f'REINDEX "{escaped}"')
    escaped_dynamic = dynamic_name.replace('"', '""')
    conn.execute(f'REINDEX "{escaped_dynamic}"')
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_correlated_dict_item_loops_resolve_only_literal_rows(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
def write(conn, dynamic_mapping):
    for table, column in {"task_links": "child_id", "task_events": "task_id"}.items():
        conn.execute(f"DELETE FROM {table} WHERE {column} = 't1'")
    for table, column in dynamic_mapping.items():
        conn.execute(f"DELETE FROM {table} WHERE {column} = 't1'")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_events.delete",), ("task_links.delete",),
    }
    kinds = [problem["kind"] for problem in report["problems"]]
    assert kinds.count("unresolved-sql") == 1
    assert kinds.count("unallowlisted-writer") == 2


def test_finite_dict_subscripts_resolve_from_correlated_loop_keys(tmp_path):
    repo = _repo(tmp_path, {
        "app/readers.py": '''
from hermes_cli import kanban_db
TIME_COLUMNS = {"task_events": "created_at", "task_runs": "ended_at"}
def read(conn):
    for table in ("task_events", "task_runs"):
        column = TIME_COLUMNS[table]
        conn.execute(f"SELECT {column} FROM {table}")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 0
    assert report["inventory"] == []
    assert report["problems"] == []


def test_finite_list_comprehensions_over_dictionary_keys_resolve_conservatively(tmp_path):
    repo = _repo(tmp_path, {
        "app/readers.py": '''
from hermes_cli import kanban_db
TABLES = {"task_events": "created_at", "task_runs": "ended_at"}
def read(conn, include, dynamic_tables):
    selected = [table for table in TABLES if include(table)]
    for table in selected:
        conn.execute(f"SELECT COUNT(*) FROM {table}")
    dynamic = [table for table in dynamic_tables if include(table)]
    for table in dynamic:
        conn.execute(f"SELECT COUNT(*) FROM {table}")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"] == []
    assert [problem["kind"] for problem in report["problems"]] == ["unresolved-sql"]


def test_finite_collection_constructors_resolve_scalar_loops(tmp_path):
    repo = _repo(tmp_path, {
        "app/readers.py": '''
from hermes_cli import kanban_db
TABLES = frozenset(("task_events", "task_runs"))
def read(conn):
    for table in TABLES:
        conn.execute(f"SELECT COUNT(*) FROM {table}")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 0
    assert report["inventory"] == []
    assert report["problems"] == []


def test_correlated_tuple_loops_preserve_finite_fields_when_siblings_are_dynamic(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
def write(conn, dynamic_value):
    for column, value in (("status", dynamic_value), ("priority", dynamic_value)):
        conn.execute(f"UPDATE tasks SET {column} = ?", (value,))
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert len(report["inventory"]) == 1
    assert report["inventory"][0]["effects"] == ["tasks.update.status"]
    assert not [problem for problem in report["problems"] if problem["kind"] == "unresolved-sql"]


def test_correlated_tuple_loop_targets_resolve_without_cross_products(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
PAIRS = (("task_links", "child_id"), ("task_events", "task_id"))
def write(conn, dynamic_pairs):
    for table, column in PAIRS:
        conn.execute(f"DELETE FROM {table} WHERE {column} = 't1'")
    for table, column in dynamic_pairs:
        conn.execute(f"DELETE FROM {table} WHERE {column} = 't1'")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_events.delete",), ("task_links.delete",),
    }
    kinds = [problem["kind"] for problem in report["problems"]]
    assert kinds.count("unresolved-sql") == 1
    assert kinds.count("unallowlisted-writer") == 2


def test_finite_scalar_loop_targets_resolve_without_blessing_dynamic_loops(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": '''
from hermes_cli import kanban_db
TABLES = ("task_links", "task_events")
def write(conn, dynamic_tables):
    for table in TABLES:
        conn.execute(f"DELETE FROM {table}")
    for table in dynamic_tables:
        conn.execute(f"DELETE FROM {table}")
''',
    })

    result, report = _run(repo)

    assert result.returncode == 1
    assert {tuple(item["effects"]) for item in report["inventory"]} == {
        ("task_events.delete",), ("task_links.delete",),
    }
    kinds = [problem["kind"] for problem in report["problems"]]
    assert kinds.count("unresolved-sql") == 1
    assert kinds.count("unallowlisted-writer") == 2


def test_variant_overflow_fails_closed(tmp_path):
    choices = ", ".join(repr(f"UPDATE tasks SET status='{index}'") for index in range(70))
    repo = _repo(tmp_path, {
        "app/writers.py": f"def write(conn, i):\n    sql = [{choices}][i]\n    conn.execute(sql)\n",
    })
    result, report = _run(repo)
    assert result.returncode == 1
    assert "variant-overflow" in {problem["kind"] for problem in report["problems"]}


def test_raw_writable_connect_and_protected_factory_import_are_refused(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": """
import sqlite3 as sql
from hermes_cli.kanban_db_connect import _protected_connection as privileged
def write(path):
    return sql.connect(path / "kanban.db"), privileged
""",
    })
    result, report = _run(repo)
    assert result.returncode == 1
    assert {problem["kind"] for problem in report["problems"]} >= {
        "raw-writable-connect", "protected-factory-import",
    }


def test_exact_allowlist_accepts_only_matching_inventory_and_rejects_stale_or_duplicate(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": "def write(conn): conn.execute(\"UPDATE tasks SET status='blocked'\")\n",
    })
    _, first = _run(repo)
    entry = first["inventory"][0]

    allowed = _write_allowlist(tmp_path / "allowed.json", [entry])
    result, report = _run(repo, allowed)
    assert result.returncode == 0
    assert report["problems"] == []

    stale_entry = {**entry, "statement_hash": "0" * 64}
    stale = _write_allowlist(tmp_path / "stale.json", [stale_entry])
    result, report = _run(repo, stale)
    assert result.returncode == 1
    assert {problem["kind"] for problem in report["problems"]} >= {
        "unallowlisted-writer", "stale-allowlist",
    }

    duplicate = _write_allowlist(tmp_path / "duplicate.json", [entry, entry])
    result, report = _run(repo, duplicate)
    assert result.returncode == 1
    assert "duplicate-allowlist" in {problem["kind"] for problem in report["problems"]}


def test_utf8_bom_in_pyproject_does_not_hide_production_writers(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": "def write(conn): conn.execute(\"UPDATE tasks SET status='blocked'\")\n",
    })
    (repo / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8-sig")

    result, report = _run(repo)

    assert result.returncode == 1
    assert report["inventory"][0]["path"] == "app/writers.py"
    assert not [problem for problem in report["problems"] if problem["kind"] == "discovery-error"]


def test_utf8_bom_in_exact_allowlist_is_accepted(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": "def write(conn): conn.execute(\"UPDATE tasks SET status='blocked'\")\n",
    })
    _, first = _run(repo)
    allowlist = tmp_path / "allowed.json"
    allowlist.write_text(
        json.dumps({"version": 1, "entries": first["inventory"]}),
        encoding="utf-8-sig",
    )

    result, report = _run(repo, allowlist)

    assert result.returncode == 0
    assert report["problems"] == []


def test_non_target_write_requires_a_closed_table_and_column_enum(tmp_path):
    repo = _repo(tmp_path, {
        "app/writers.py": """
from hermes_cli import kanban_db
TABLES = {"settings": {"value"}}
def set_value(conn, table, column):
    if table not in TABLES or column not in TABLES[table]:
        raise ValueError
    conn.execute(f"UPDATE {table} SET {column} = ?", ("x",))
""",
    })
    result, report = _run(repo)
    assert result.returncode == 0
    assert report["inventory"] == []
    assert report["problems"] == []


def test_inventory_is_deterministic(tmp_path):
    repo = _repo(tmp_path, {
        "app/z.py": "def z(conn): conn.execute(\"DELETE FROM tasks\")\n",
        "app/a.py": "def a(conn): conn.execute(\"UPDATE tasks SET status='ready'\")\n",
    })
    first_result, first = _run(repo)
    second_result, second = _run(repo)
    assert first_result.returncode == second_result.returncode == 1
    assert first == second
    assert [(row["path"], row["sink_ordinal"]) for row in first["inventory"]] == [
        ("app/a.py", 1), ("app/z.py", 1),
    ]


@pytest.mark.parametrize(("body", "expected"), [
    ("with authorize_hosted_work(conn):\n    conn.execute(sql).fetchall()", []),
    ("conn.execute(sql)", ["unresolved-sql"]),
    ("with authorize_hosted_work(other):\n    conn.execute(sql)", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    other.execute(sql)", ["unresolved-sql"]),
    ("with other_guard(conn):\n    conn.execute(sql)", ["unresolved-sql"]),
    ("authorize_hosted_work = other_guard\nwith authorize_hosted_work(conn):\n    conn.execute(sql)", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    conn = other\n    conn.execute(sql)", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    run = conn.execute\n    run(sql)", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    send(conn)\n    conn.execute(sql)", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    run = lambda: conn.execute(sql).fetchall()", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    rows = (conn.execute(sql).fetchall() for sql in statements)", ["unresolved-sql"]),
    ("with authorize_hosted_work(conn):\n    conn.execute('DELETE FROM tasks')", ["unallowlisted-writer"]),
])
def test_hosted_guard_census_requires_the_genuine_lexical_receiver(tmp_path, body, expected):
    repo = _repo(tmp_path, {
        "app/kanban_hosted.py": (
            "from persistence.sqlite.gateway._hosted_work_sql import authorize_hosted_work\n"
            "def write(conn, other, sql):\n"
            + "\n".join(f"    {line}" for line in body.splitlines()) + "\n"
        ),
        "persistence/sqlite/gateway/_hosted_work_sql.py": "def authorize_hosted_work(conn): ...\n",
    })
    result, report = _run(repo)
    assert result.returncode == int(bool(expected))
    assert [p["kind"] for p in report["problems"]] == expected
    assert [i["effects"] for i in report["inventory"]] == (
        [["tasks.delete"]] if expected == ["unallowlisted-writer"] else []
    )
