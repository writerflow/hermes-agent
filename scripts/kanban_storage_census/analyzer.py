"""AST census engine for Kanban storage writers."""

from __future__ import annotations

import ast
import itertools
import json
import re
from collections import defaultdict
from pathlib import Path

from .discovery import production_python_files
from .evaluator import MAX_VARIANTS, FiniteEvaluator, Values
from .model import InventoryItem, Problem
from .sql import protected_effects, statement_hash


_SINK_NAMES = {"execute", "executemany", "executescript"}
_PROTECTED_FACTORY = "_protected_connection"
_PROTECTED_FACTORY_OWNERS = frozenset({
    "hermes_cli/kanban_db_task_state.py",
    "hermes_cli/kanban_state_operations/dashboard_triage_release.py",
})


def _function_name(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    names: list[str] = []
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(current.name)
        current = parents.get(current)
    return ".".join(reversed(names)) or "<module>"


def _assignments(scope: ast.Module | ast.FunctionDef, parents: dict[ast.AST, ast.AST]) -> dict[str, list[ast.AST]]:
    result: dict[str, list[ast.AST]] = defaultdict(list)
    for node in ast.walk(scope):
        owner = parents.get(node)
        while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = parents.get(owner)
        if owner is not (scope if isinstance(scope, ast.FunctionDef) else None):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if value is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    result[target.id].append(value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "append" and len(node.args) == 1 \
                and isinstance(node.func.value, ast.Name):
            # Mark list growth distinctly so the evaluator can enumerate the
            # finite include/exclude variants without treating it as scalar
            # reassignment. Conditionality is intentionally conservative: an
            # append may be absent, so both paths are retained.
            result[node.func.value.id].append(ast.Starred(value=node.args[0], ctx=ast.Load()))
    return dict(result)


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def _local_execute_receivers(scope: ast.Module | ast.FunctionDef, tree: ast.Module,
                             parents: dict[ast.AST, ast.AST]) -> set[str]:
    """Return receivers proven to be instances of local classes defining execute."""
    classes = {
        node.name for node in tree.body if isinstance(node, ast.ClassDef)
        and any(isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "execute"
                for item in node.body)
    }
    if not classes:
        return set()
    assignments = _assignments(scope, parents)
    return {
        name for name, values in assignments.items()
        if values and all(
            isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in classes
            for value in values
        )
    }


def _annotation_name(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _annotation_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return None


def _typed_command_execute_class(node: ast.ClassDef) -> bool:
    """Whether a class declares the typed command-executor contract.

    SQL execute methods conventionally accept ``sql`` and return a cursor. A
    ``command: str -> dict`` contract is instead the repository's terminal
    environment boundary. Require every part so an untyped or cursor-returning
    execute method remains fail-closed.
    """
    execute = next((item for item in node.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == "execute"), None)
    if execute is None or len(execute.args.args) < 2:
        return False
    command = execute.args.args[1]
    return command.arg == "command" \
        and _annotation_name(command.annotation) == "str" \
        and _annotation_name(execute.returns) == "dict"


def _typed_command_execute_classes(tree: ast.Module, root: Path) -> set[str]:
    """Resolve imported command-executor contracts and local subclasses."""
    classes = {
        node.name for node in tree.body
        if isinstance(node, ast.ClassDef) and _typed_command_execute_class(node)
    }
    for imported in (node for node in tree.body
                     if isinstance(node, ast.ImportFrom) and node.module):
        path = _module_path(root, imported.module)
        if path is None:
            continue
        try:
            imported_tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=path.as_posix())
        except (OSError, SyntaxError):
            continue
        definitions = {
            node.name: node for node in imported_tree.body if isinstance(node, ast.ClassDef)
        }
        classes.update(
            alias.asname or alias.name for alias in imported.names
            if alias.name in definitions and _typed_command_execute_class(definitions[alias.name])
        )

    changed = True
    while changed:
        changed = False
        for node in (item for item in tree.body if isinstance(item, ast.ClassDef)):
            if node.name in classes:
                continue
            if any(_annotation_name(base) in classes for base in node.bases):
                classes.add(node.name)
                changed = True
    return classes


def _typed_command_execute_receivers(scope: ast.Module | ast.FunctionDef,
                                     classes: set[str],
                                     parents: dict[ast.AST, ast.AST]) -> set[str]:
    if not isinstance(scope, ast.FunctionDef) or not classes:
        return set()
    receivers = {
        argument.arg for argument in scope.args.args
        if _annotation_name(argument.annotation) in classes
    }
    owner = parents.get(scope)
    if isinstance(owner, ast.ClassDef) and owner.name in classes:
        receivers.update(("self", "super()"))
    return receivers


def _imported_module_aliases(tree: ast.Module, root: Path) -> set[str]:
    """Names proven to refer to modules rather than connection-like objects."""
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            base = root.joinpath(*node.module.split("."))
            for alias in node.names:
                if (base / f"{alias.name}.py").is_file() or (base / alias.name / "__init__.py").is_file():
                    aliases.add(alias.asname or alias.name)
    return aliases


def _module_path(root: Path, module: str) -> Path | None:
    candidate = root.joinpath(*module.split("."))
    for path in (candidate.with_suffix(".py"), candidate / "__init__.py"):
        if path.is_file():
            return path
    return None


def _static_imported_values(root: Path, path: Path, name: str,
                            stack: tuple[Path, ...] = ()) -> list[ast.AST] | None:
    if path in stack:
        return None
    try:
        imported_tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=path.as_posix())
    except (OSError, SyntaxError):
        return None
    imported_parents = {
        child: parent for parent in ast.walk(imported_tree) for child in ast.iter_child_nodes(parent)
    }
    assignments = _assignments(imported_tree, imported_parents)
    choices = assignments.get(name, [])
    if not choices or any(isinstance(item, ast.Call) for choice in choices for item in ast.walk(choice)):
        return None
    needed = {
        item.id for choice in choices for item in ast.walk(choice)
        if isinstance(item, ast.Name) and item.id not in assignments
    }
    for imported in (item for item in ast.walk(imported_tree) if isinstance(item, ast.ImportFrom) and item.module):
        module = imported.module
        if module is None:
            continue
        imported_path = _module_path(root, module)
        if imported_path is None:
            continue
        for alias in imported.names:
            local = alias.asname or alias.name
            if local not in needed:
                continue
            values = _static_imported_values(root, imported_path, alias.name, stack + (path,))
            if values is not None:
                assignments[local] = values
    evaluator = FiniteEvaluator(assignments, _functions(imported_tree))
    strings: set[str] = set()
    for choice in choices:
        try:
            value = evaluator.evaluate(choice)
        except RecursionError:
            return None
        if not value.resolved:
            return None
        strings.update(value.strings)
        if len(strings) > MAX_VARIANTS:
            return None
    return [ast.Constant(value=string) for string in strings]


def _imported_constant_assignments(tree: ast.Module, root: Path,
                                   parents: dict[ast.AST, ast.AST]) -> dict[str, dict[str, list[ast.AST]]]:
    """Materialize finite imported constants without importing or executing modules."""
    result: dict[str, dict[str, list[ast.AST]]] = defaultdict(dict)
    sql_names = {
        name.id
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        and call.func.attr in _SINK_NAMES and call.args
        for name in ast.walk(call.args[0]) if isinstance(name, ast.Name)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        selected = [
            alias for alias in node.names
            if alias.name.isupper() and (alias.asname or alias.name) in sql_names
        ]
        if not selected:
            continue
        path = _module_path(root, node.module)
        if path is None:
            continue
        for alias in selected:
            values = _static_imported_values(root, path, alias.name)
            if values is not None:
                result[_function_name(node, parents)][alias.asname or alias.name] = values

    module_aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            module_aliases.update((alias.asname or alias.name.split(".")[0], alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                module = f"{node.module}.{alias.name}"
                if _module_path(root, module) is not None:
                    module_aliases[alias.asname or alias.name] = module
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) \
                or call.func.attr not in _SINK_NAMES or not call.args:
            continue
        for attribute in (item for item in ast.walk(call.args[0]) if isinstance(item, ast.Attribute)):
            if not isinstance(attribute.value, ast.Name) or not attribute.attr.isupper():
                continue
            alias, module = attribute.value.id, module_aliases.get(attribute.value.id)
            if module is None or any(
                isinstance(item, ast.Name) and item.id == alias and isinstance(item.ctx, ast.Store)
                for item in ast.walk(tree)
            ):
                continue
            path = _module_path(root, module)
            values = _static_imported_values(root, path, attribute.attr) if path is not None else None
            if values is not None:
                result["<module>"][f"{alias}.{attribute.attr}"] = values
    return dict(result)


def _wrapper_summary(function: ast.FunctionDef) -> tuple[int, ast.AST] | None:
    parameters = [arg.arg for arg in function.args.args]
    for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
        if isinstance(call.func, ast.Name) and call.func.id in parameters and call.args:
            return parameters.index(call.func.id), call.args[0]
        if isinstance(call.func, ast.Attribute) and call.func.attr in _SINK_NAMES and call.args:
            return -1, call.args[0]
    return None


def _closed_private_wrapper(function: ast.FunctionDef, tree: ast.Module,
                            parents: dict[ast.AST, ast.AST], evaluator: FiniteEvaluator,
                            name_uses: dict[str, list[ast.Name]]) -> ast.AST | None:
    """Return the forwarded SQL node when every use is a finite local call."""
    if not function.name.startswith("_"):
        return None
    summary = _wrapper_summary(function)
    if summary is None:
        return None
    _, wrapped_sql = summary
    if not isinstance(wrapped_sql, ast.Name):
        return None
    parameters = [arg.arg for arg in function.args.args]
    try:
        sql_index = parameters.index(wrapped_sql.id)
    except ValueError:
        return None
    uses = name_uses.get(function.name, [])
    if not uses:
        return None
    for use in uses:
        call = parents.get(use)
        if not isinstance(call, ast.Call) or call.func is not use:
            return None
        argument = call.args[sql_index] if sql_index < len(call.args) else next(
            (keyword.value for keyword in call.keywords if keyword.arg == wrapped_sql.id), None,
        )
        if argument is None:
            return None
        try:
            resolved = evaluator.evaluate(argument).resolved
        except RecursionError:
            return None
        if not resolved:
            return None
    return wrapped_sql


def _parameter_dependencies(node: ast.AST, parameters: set[str],
                            assignments: dict[str, list[ast.AST]],
                            seen: frozenset[str] = frozenset()) -> set[str]:
    """Trace SQL-local aliases back to the parameters that construct them."""
    relevant: set[str] = set()
    children = (*ast.iter_child_nodes(node.body), *ast.iter_child_nodes(node.orelse)) \
        if isinstance(node, ast.IfExp) else ast.iter_child_nodes(node)
    if isinstance(node, ast.Name):
        name = node.id
        if name in parameters:
            relevant.add(name)
        elif name not in seen:
            for choice in assignments.get(name, []):
                relevant.update(_parameter_dependencies(
                    choice, parameters, assignments, seen | {name},
                ))
        return relevant
    for child in children:
        relevant.update(_parameter_dependencies(child, parameters, assignments, seen))
    return relevant


def _private_call_environment(function: ast.FunctionDef, tree: ast.Module,
                              parents: dict[ast.AST, ast.AST],
                              evaluator: FiniteEvaluator,
                              name_uses: dict[str, list[ast.Name]]) -> dict[str, Values]:
    """Infer private parameters only from complete, finite local call sites."""
    positional = [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)]
    keyword_only = [arg.arg for arg in function.args.kwonlyargs]
    parameters = [*positional, *keyword_only]
    summary = _wrapper_summary(function)
    if not function.name.startswith("_") or not parameters or summary is None:
        return {}
    sql_nodes: list[ast.AST] = [
        call.args[0] for call in ast.walk(function)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        and call.func.attr in _SINK_NAMES and call.args
    ]
    if summary[1] not in sql_nodes:
        sql_nodes.append(summary[1])
    relevant: set[str] = set()
    for sql_node in sql_nodes:
        relevant.update(_parameter_dependencies(sql_node, set(parameters), evaluator.assignments))
    if not relevant:
        return {}
    uses = name_uses.get(function.name, [])
    if not uses:
        return {}
    collected: dict[str, set[str]] = {parameter: set() for parameter in relevant}
    reasons: dict[str, str] = {}
    defaults = dict(zip(positional[-len(function.args.defaults):], function.args.defaults, strict=False)) \
        if function.args.defaults else {}
    defaults.update({
        name: value for name, value in zip(keyword_only, function.args.kw_defaults, strict=True)
        if value is not None
    })
    for use in uses:
        call = parents.get(use)
        if not isinstance(call, ast.Call) or call.func is not use:
            return {parameter: Values(reason=f"escaped private helper {function.name}") for parameter in relevant}
        keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None}
        for parameter in relevant:
            if parameter in positional:
                index = positional.index(parameter)
                argument = call.args[index] if index < len(call.args) else keywords.get(parameter, defaults.get(parameter))
            else:
                argument = keywords.get(parameter, defaults.get(parameter))
            if argument is None:
                reasons[parameter] = f"unbound private parameter {parameter}"
                continue
            try:
                value = evaluator.evaluate(argument)
            except RecursionError:
                value = Values(reason="recursive finite evaluation")
            if not value.resolved:
                reasons[parameter] = value.reason or "unresolved private parameter"
                continue
            collected[parameter].update(value.strings)
            if len(collected[parameter]) > MAX_VARIANTS:
                reasons[parameter] = "variant-overflow"
    return {
        parameter: Values(reason=reasons[parameter]) if parameter in reasons else Values(frozenset(values))
        for parameter, values in collected.items()
    }


def _closed_enum_environment(function: ast.FunctionDef, tree: ast.Module) -> dict[str, Values]:
    """Resolve identifier parameters only when code proves a closed table/column enum."""
    source = ast.unparse(function)
    if " not in TABLES" not in source:
        return {}
    tables: dict[str, set[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not any(isinstance(t, ast.Name) and t.id == "TABLES" for t in node.targets):
            continue
        if not isinstance(node.value, ast.Dict):
            continue
        for key, value in zip(node.value.keys, node.value.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                return {}
            if not isinstance(value, (ast.Set, ast.List, ast.Tuple)):
                return {}
            columns = {item.value for item in value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)}
            if len(columns) != len(value.elts):
                return {}
            tables[key.value] = columns
    if not tables:
        return {}
    environment: dict[str, Values] = {}
    parameters = {arg.arg for arg in function.args.args}
    if "table" in parameters:
        environment["table"] = Values(frozenset(tables))
    if "column" in parameters:
        environment["column"] = Values(frozenset(column for columns in tables.values() for column in columns))
    return environment


def _tuple_row_variants(row: ast.Tuple | ast.List, targets: ast.Tuple | ast.List,
                        environment: dict[str, Values],
                        evaluator: FiniteEvaluator) -> list[dict[str, Values]]:
    values = [evaluator.evaluate(item, environment) for item in row.elts]
    choices = [
        [Values(frozenset({item})) for item in value.strings]
        if value.resolved else [value]
        for value in values
    ]
    variants: list[dict[str, Values]] = []
    for combination in itertools.product(*choices):
        variant = dict(environment)
        for target, value in zip(targets.elts, combination, strict=True):
            assert isinstance(target, ast.Name)
            variant[target.id] = value
        variants.append(variant)
    return variants


def _loop_environments(node: ast.AST, parents: dict[ast.AST, ast.AST],
                       evaluator: FiniteEvaluator, base: dict[str, Values]) -> list[dict[str, Values]]:
    """Bind enclosing loop targets while preserving tuple-row correlation."""
    loops: list[ast.For] = []
    current = parents.get(node)
    while current is not None and not isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if isinstance(current, ast.For):
            loops.append(current)
        current = parents.get(current)
    environments = [dict(base)]
    for loop in reversed(loops):
        if isinstance(loop.target, ast.Name):
            for environment in environments:
                environment[loop.target.id] = evaluator.evaluate(loop.iter, environment)
            continue
        if not isinstance(loop.target, (ast.Tuple, ast.List)) or not all(
            isinstance(target, ast.Name) for target in loop.target.elts
        ):
            continue
        dict_items = isinstance(loop.iter, ast.Call) and isinstance(loop.iter.func, ast.Attribute) \
            and loop.iter.func.attr == "items" and not loop.iter.args \
            and isinstance(loop.iter.func.value, (ast.Name, ast.Dict))
        if dict_items:
            assert isinstance(loop.iter, ast.Call) and isinstance(loop.iter.func, ast.Attribute) \
                and isinstance(loop.iter.func.value, (ast.Name, ast.Dict))
            sources = evaluator.assignments.get(loop.iter.func.value.id, []) \
                if isinstance(loop.iter.func.value, ast.Name) else [loop.iter.func.value]
            rows = [
                ast.Tuple(elts=[key, value], ctx=ast.Load())
                for source in sources if isinstance(source, ast.Dict)
                for key, value in zip(source.keys, source.values, strict=True)
                if key is not None
            ]
            valid_sources = bool(sources) and all(
                isinstance(source, ast.Dict) and all(key is not None for key in source.keys)
                for source in sources
            )
        else:
            sources = evaluator.assignments.get(loop.iter.id, []) if isinstance(loop.iter, ast.Name) else [loop.iter]
            rows = [row for source in sources if isinstance(source, (ast.Tuple, ast.List)) for row in source.elts]
            valid_sources = bool(sources) and all(isinstance(source, (ast.Tuple, ast.List)) for source in sources)
        valid = valid_sources and all(
            isinstance(row, (ast.Tuple, ast.List)) and len(row.elts) == len(loop.target.elts) for row in rows
        )
        if not valid:
            for environment in environments:
                for target in loop.target.elts:
                    assert isinstance(target, ast.Name)
                    environment[target.id] = Values(reason="unresolved tuple loop")
            continue
        expanded: list[dict[str, Values]] = []
        for environment in environments:
            for row in rows:
                assert isinstance(row, (ast.Tuple, ast.List))
                expanded.extend(_tuple_row_variants(row, loop.target, environment, evaluator))
                if len(expanded) > MAX_VARIANTS:
                    overflow = dict(base)
                    for target in loop.target.elts:
                        assert isinstance(target, ast.Name)
                        overflow[target.id] = Values(reason="variant-overflow")
                    return [overflow]
        environments = expanded
    return environments


def _evaluate_in_loops(node: ast.AST, call: ast.Call, parents: dict[ast.AST, ast.AST],
                       evaluator: FiniteEvaluator, base: dict[str, Values]) -> Values:
    output: set[str] = set()
    for environment in _loop_environments(call, parents, evaluator, base):
        value = evaluator.evaluate(node, environment)
        if not value.resolved:
            return value
        output.update(value.strings)
        if len(output) > MAX_VARIANTS:
            return Values(reason="variant-overflow")
    return Values(frozenset(output))


def _import_problems(tree: ast.Module, relative: str) -> list[Problem]:
    problems: list[Problem] = []
    if relative not in _PROTECTED_FACTORY_OWNERS:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "hermes_cli.kanban_db_connect":
                if any(alias.name == _PROTECTED_FACTORY for alias in node.names):
                    problems.append(Problem(relative, node.lineno, "protected-factory-import",
                                            "private protected connection factory imported outside typed operation owners"))
    return problems


def _raw_connect_problems(tree: ast.Module, source: str, relative: str) -> list[Problem]:
    module_aliases = {"sqlite3"}
    direct_aliases: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sqlite3":
                    module_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
            direct_aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "connect")
    problems: list[Problem] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        raw = (isinstance(node.func, ast.Name) and node.func.id in direct_aliases) or (
            isinstance(node.func, ast.Attribute) and node.func.attr == "connect"
            and isinstance(node.func.value, ast.Name) and node.func.value.id in module_aliases
        )
        if not raw:
            continue
        segment = ast.get_source_segment(source, node) or ""
        read_only = "mode=ro" in segment and any(
            keyword.arg == "uri" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            for keyword in node.keywords
        )
        if not read_only and ("kanban" in relative.lower() or "kanban" in segment.lower()):
            problems.append(Problem(relative, node.lineno, "raw-writable-connect",
                                    "raw writable sqlite connection can bypass the Kanban boundary"))
    return problems


def _sink_argument(call: ast.Call, aliases: dict[str, tuple[bool, bool]],
                   functions: dict[str, ast.FunctionDef], parameters: set[str]) -> tuple[ast.AST, bool] | None:
    if isinstance(call.func, ast.Attribute) and call.func.attr in _SINK_NAMES and call.args:
        return call.args[0], False
    if isinstance(call.func, ast.Name) and call.func.id in aliases and call.args:
        return call.args[0], aliases[call.func.id][1]
    if not isinstance(call.func, ast.Name) or call.func.id not in functions:
        return None
    summary = _wrapper_summary(functions[call.func.id])
    if summary is None:
        return None
    executor_index, wrapped_sql = summary
    callee_parameters = [arg.arg for arg in functions[call.func.id].args.args]
    if executor_index >= 0 and executor_index < len(call.args):
        executor = call.args[executor_index]
        is_executor = (isinstance(executor, ast.Attribute) and executor.attr in _SINK_NAMES) or (
            isinstance(executor, ast.Name) and executor.id in aliases)
        if not is_executor:
            return None
    if isinstance(wrapped_sql, ast.Name) and wrapped_sql.id in callee_parameters:
        index = callee_parameters.index(wrapped_sql.id)
        if index < len(call.args):
            return call.args[index], False
    return None


def _two_part_fstring(node: ast.AST) -> tuple[str, ast.AST] | None:
    if not isinstance(node, ast.JoinedStr) or len(node.values) != 2:
        return None
    prefix, interpolation = node.values
    if not (isinstance(prefix, ast.Constant) and isinstance(prefix.value, str)
            and isinstance(interpolation, ast.FormattedValue)
            and interpolation.conversion == -1 and interpolation.format_spec is None):
        return None
    return prefix.value, interpolation.value


def _bound_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, ast.alias):
        return node.asname or node.name.split(".")[0]
    if isinstance(node, ast.MatchMapping):
        return node.rest
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                         ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    return None


def _random_savepoint_boundary(sql: ast.AST, assignments: dict[str, list[ast.AST]],
                               scope: ast.AST, tree: ast.Module, root: Path,
                               parents: dict[ast.AST, ast.AST]) -> bool:
    parts = _two_part_fstring(sql)
    if parts is None:
        return False
    operation, name = parts
    if operation not in {"SAVEPOINT ", "ROLLBACK TO ", "RELEASE "} or not isinstance(name, ast.Name):
        return False
    definitions = assignments.get(name.id, [])
    if len(definitions) != 1 or sum(_bound_name(node) == name.id for node in ast.walk(scope)) != 1:
        return False
    if any(isinstance(node, (ast.Global, ast.Nonlocal)) and name.id in node.names
           for node in ast.walk(scope)):
        return False
    identifier = _two_part_fstring(definitions[0])
    if identifier is None:
        return False
    prefix, token = identifier
    if not (re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", prefix) and isinstance(token, ast.Call)
            and ast.unparse(token.func) == "secrets.token_hex" and len(token.args) == 1
            and not token.keywords and isinstance(token.args[0], ast.Constant)
            and type(token.args[0].value) is int and token.args[0].value > 0):
        return False
    imports = [alias for stmt in tree.body if isinstance(stmt, ast.Import)
               for alias in stmt.names if (alias.asname or alias.name.split(".")[0]) == "secrets"]
    if len(imports) != 1 or imports[0].name != "secrets" or _module_path(root, "secrets") is not None:
        return False
    # The imported module must be used only to call the hex generator.
    # Refuse shadowed bindings, reassignment and letting the module escape.
    for node in ast.walk(tree):
        if node is not imports[0] and _bound_name(node) in {"secrets", "*"}:
            return False
        if not isinstance(node, ast.Name) or node.id != "secrets":
            continue
        attribute = parents.get(node)
        if not (isinstance(attribute, ast.Attribute) and attribute.attr == "token_hex"
                and isinstance(attribute.ctx, ast.Load)):
            return False
        call = parents.get(attribute)
        if not isinstance(call, ast.Call) or call.func is not attribute:
            return False
    return True


def _hosted_guard_bindings(tree: ast.Module, root: Path) -> set[str]:
    module = "persistence.sqlite.gateway._hosted_work_sql"
    if _module_path(root, module) is None:
        return set()
    bindings = [_bound_name(node) for node in ast.walk(tree)]
    if "*" in bindings:
        return set()
    return {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module
        for alias in node.names
        if alias.name == "authorize_hosted_work" and bindings.count(alias.asname or alias.name) == 1
    }


def _consumes_sql_result(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    parent = parents.get(call)
    if isinstance(parent, ast.Expr):
        return True
    if isinstance(parent, ast.comprehension) and parent.iter is call:
        return isinstance(parents.get(parent), (ast.ListComp, ast.SetComp, ast.DictComp))
    consumer = parents.get(parent)
    return (isinstance(parent, ast.Attribute) and parent.value is call
            and parent.attr in {"fetchall", "fetchone"}
            and isinstance(consumer, ast.Call) and consumer.func is parent)


def _direct_hosted_receiver(node: ast.Name, parents: dict[ast.AST, ast.AST]) -> bool:
    method = parents.get(node)
    call = parents.get(method)
    return (isinstance(method, ast.Attribute) and method.value is node and method.attr == "execute"
            and isinstance(call, ast.Call) and call.func is method and _consumes_sql_result(call, parents))


def _scoped_hosted_execute(call: ast.Call, scope: ast.Module | ast.FunctionDef,
                           parents: dict[ast.AST, ast.AST], guard_names: set[str]) -> bool:
    if not (guard_names and isinstance(scope, ast.FunctionDef) and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name) and call.func.attr == "execute"):
        return False
    name = call.func.value.id
    parameters = (*scope.args.posonlyargs, *scope.args.args, *scope.args.kwonlyargs)
    if not any(parameter.arg == name for parameter in parameters):
        return False
    if sum(_bound_name(node) == name for node in ast.walk(scope)) != 1:
        return False
    child: ast.AST = call
    while (parent := parents.get(child)) is not None and parent is not scope:
        if isinstance(parent, (ast.Lambda, ast.GeneratorExp)):
            return False
        if isinstance(parent, ast.With) and child in parent.body and len(parent.items) == 1:
            item = parent.items[0]
            guard = item.context_expr
            if (item.optional_vars is None and isinstance(guard, ast.Call)
                    and isinstance(guard.func, ast.Name) and guard.func.id in guard_names
                    and not guard.keywords and len(guard.args) == 1
                    and isinstance(guard.args[0], ast.Name) and guard.args[0].id == name):
                return all(
                    _direct_hosted_receiver(node, parents)
                    for statement in parent.body for node in ast.walk(statement)
                    if isinstance(node, ast.Name) and node.id == name
                )
        child = parent
    return False


def _scan_scope(scope: ast.Module | ast.FunctionDef, tree: ast.Module, root: Path,
                parents: dict[ast.AST, ast.AST], functions: dict[str, ast.FunctionDef],
                module_assignments: dict[str, list[ast.AST]], relative: str,
                kanban_relevant: bool, module_aliases: set[str],
                imported_assignments: dict[str, dict[str, list[ast.AST]]],
                name_uses: dict[str, list[ast.Name]],
                typed_command_classes: set[str],
                hosted_guard_names: set[str]) -> tuple[list[InventoryItem], list[Problem]]:
    function = scope if isinstance(scope, ast.FunctionDef) else None
    owner = _function_name(scope, parents) if function else "<module>"
    assignments = {name: list(values) for name, values in module_assignments.items()}
    if function:
        for name, values in _assignments(function, parents).items():
            assignments.setdefault(name, []).extend(values)
        for name, values in imported_assignments.get(owner, {}).items():
            assignments.setdefault(name, values)
    evaluator = FiniteEvaluator(assignments, functions)
    parameters = {arg.arg for arg in function.args.args} if function else set()
    environment = _closed_enum_environment(function, tree) if function else {}
    if function:
        environment.update(_private_call_environment(
            function, tree, parents, evaluator, name_uses,
        ))
    closed_wrapper_sql = _closed_private_wrapper(
        function, tree, parents, evaluator, name_uses,
    ) if function else None
    local_execute_receivers = _local_execute_receivers(scope, tree, parents)
    typed_command_receivers = _typed_command_execute_receivers(
        scope, typed_command_classes, parents,
    )
    aliases: dict[str, tuple[bool, bool]] = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute) \
                and node.value.attr in _SINK_NAMES:
            uncertain = isinstance(node.value.value, ast.Name) and node.value.value.id not in parameters
            aliases.update((target.id, (True, uncertain)) for target in node.targets if isinstance(target, ast.Name))
    calls = [node for node in ast.walk(scope) if isinstance(node, ast.Call)
             and _function_name(node, parents) == owner]
    inventory: list[InventoryItem] = []
    problems: list[Problem] = []
    ordinal = 0
    for call in sorted(calls, key=lambda item: (item.lineno, item.col_offset)):
        if isinstance(call.func, ast.Name) and call.func.id in parameters:
            continue
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) \
                and call.func.value.id in module_aliases:
            continue
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) \
                and call.func.value.id in local_execute_receivers:
            continue
        if isinstance(call.func, ast.Attribute) and (
            isinstance(call.func.value, ast.Name) and call.func.value.id in typed_command_receivers
            or isinstance(call.func.value, ast.Call)
            and isinstance(call.func.value.func, ast.Name) and call.func.value.func.id == "super"
            and "super()" in typed_command_receivers
        ):
            continue
        sink = _sink_argument(call, aliases, functions, parameters)
        if sink is None:
            continue
        sql_node, uncertain_alias = sink
        if sql_node is closed_wrapper_sql:
            continue
        ordinal += 1
        if uncertain_alias:
            problems.append(Problem(relative, call.lineno, "unresolved-alias",
                                    "execute alias receiver is not a function parameter"))
            continue
        values = _evaluate_in_loops(sql_node, call, parents, evaluator, environment)
        if not values.resolved:
            if values.reason == "unsupported call secrets.token_hex" \
                    and _random_savepoint_boundary(sql_node, assignments, scope, tree, root, parents):
                continue
            if values.reason != "variant-overflow" and _scoped_hosted_execute(call, scope, parents, hosted_guard_names):
                continue
            if kanban_relevant:
                kind = "variant-overflow" if values.reason == "variant-overflow" else "unresolved-sql"
                problems.append(Problem(relative, call.lineno, kind, values.reason or "unresolved SQL"))
            continue
        for statement in sorted(values.strings):
            effects = protected_effects(statement)
            if effects:
                inventory.append(InventoryItem(
                    relative, _function_name(call, parents), ordinal,
                    statement_hash(statement), effects, "finite SQL reaches protected Kanban effects",
                ))
    return inventory, problems


def _scan_file(root: Path, path: Path) -> tuple[list[InventoryItem], list[Problem]]:
    relative = path.relative_to(root).as_posix()
    try:
        source = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=relative)
    except (OSError, SyntaxError) as exc:
        line = exc.lineno if isinstance(exc, SyntaxError) and exc.lineno else 0
        return [], [Problem(relative, line, "parse-error", str(exc))]
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    functions = _functions(tree)
    problems = _import_problems(tree, relative) + _raw_connect_problems(tree, source, relative)
    inventory: list[InventoryItem] = []
    kanban_relevant = "kanban" in relative.lower() or bool(re.search(
        r"hermes_cli(?:[ ]+import[ ]+|[.])kanban|(?:^|[^A-Za-z0-9_])(?:tasks|task_runs|task_links|task_events|task_transition_receipts)(?:$|[^A-Za-z0-9_])",
        source,
    ))

    module_assignments = _assignments(tree, parents)
    imported_assignments = _imported_constant_assignments(tree, root, parents)
    for name, values in imported_assignments.get("<module>", {}).items():
        module_assignments.setdefault(name, values)
    module_aliases = _imported_module_aliases(tree, root)
    name_uses: dict[str, list[ast.Name]] = defaultdict(list)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            name_uses[node.id].append(node)
    typed_command_classes = (
        _typed_command_execute_classes(tree, root)
        if kanban_relevant and ".execute" in source else set()
    )
    hosted_guard_names = _hosted_guard_bindings(tree, root) if kanban_relevant else set()
    for scope in [tree, *functions.values()]:
        found, refused = _scan_scope(
            scope, tree, root, parents, functions, module_assignments, relative, kanban_relevant,
            module_aliases, imported_assignments, name_uses, typed_command_classes, hosted_guard_names,
        )
        inventory.extend(found)
        problems.extend(refused)
    return inventory, problems


def _load_allowlist(path: Path | None) -> tuple[list[dict[str, object]], list[Problem]]:
    if path is None:
        return [], []
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [Problem(path.as_posix(), 0, "invalid-allowlist", str(exc))]
    if not isinstance(document, dict) or document.get("version") != 1 or not isinstance(document.get("entries"), list):
        return [], [Problem(path.as_posix(), 0, "invalid-allowlist", "expected version 1 and entries list")]
    entries = document["entries"]
    if not all(isinstance(entry, dict) for entry in entries):
        return [], [Problem(path.as_posix(), 0, "invalid-allowlist", "every entry must be an object")]
    return entries, []


def _entry_key(entry: dict[str, object]) -> str:
    selected = {key: entry.get(key) for key in (
        "path", "function", "sink_ordinal", "statement_hash", "effects", "rationale",
    )}
    return json.dumps(selected, sort_keys=True, separators=(",", ":"))


def analyze_repository(root: Path, allowlist_path: Path | None = None) -> dict[str, list[dict[str, object]]]:
    files, discovery_errors = production_python_files(root)
    inventory: list[InventoryItem] = []
    problems = [Problem("pyproject.toml", 0, "discovery-error", error) for error in discovery_errors]
    for path in files:
        found, refused = _scan_file(root, path)
        inventory.extend(found)
        problems.extend(refused)
    inventory.sort()

    allowlist, allowlist_problems = _load_allowlist(allowlist_path)
    problems.extend(allowlist_problems)
    inventory_dicts = [item.as_dict() for item in inventory]
    actual = {_entry_key(item): item for item in inventory_dicts}
    allowed: dict[str, dict[str, object]] = {}
    for entry in allowlist:
        key = _entry_key(entry)
        if key in allowed:
            problems.append(Problem(str(allowlist_path), 0, "duplicate-allowlist", key))
        allowed[key] = entry
    for key, item in actual.items():
        if key not in allowed:
            problems.append(Problem(str(item["path"]), 0, "unallowlisted-writer", key))
    for key, entry in allowed.items():
        if key not in actual:
            problems.append(Problem(str(entry.get("path", allowlist_path)), 0, "stale-allowlist", key))
    problems.sort()
    return {"inventory": inventory_dicts, "problems": [problem.as_dict() for problem in problems]}
