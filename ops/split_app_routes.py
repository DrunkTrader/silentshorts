"""Move one section of ``silentshorts/api/app.py`` into its own router module.

    python ops/split_app_routes.py MODULE START END [--dry-run]

START/END are the first line of the section and the first line after it:
a 1-based line number, or the exact text of that line. END may be ``EOF``.
The section's lines move to ``silentshorts/api/routes/MODULE.py``; ``app.py``
includes the new router at the end.

Rewrites, so behavior does not change:
- ``@app.get(...)`` and friends become ``@router.get(...)``.
- A name the section reads from app.py becomes ``core.NAME`` (``core`` is the
  app module), read at call time, so tests that monkeypatch ``app_module.NAME``
  still reach the moved code. Stdlib and third-party imports are copied.
- A top-level statement of the section whose name app.py (or another kept
  statement) still uses stays in app.py, so shared state has one owner.

Refuses (exit 1) when the section assigns an app.py global, when a rewrite
would not land on the expected text, or when a moved route could now be
shadowed by a route that used to come after it.
"""
import ast
import builtins
import os
import re
import symtable
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "silentshorts", "api", "app.py")
ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "api_route", "websocket"}
INCLUDE_MARK = "# --- Route modules (split out of this file; included last) ---"


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def top_level_names(stmt):
    """Names a top-level statement binds."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {stmt.name}
    names = set()
    targets = []
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        targets = [stmt.target]
    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return {(a.asname or a.name).split(".")[0] for a in stmt.names}
    elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.For)):
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                names |= top_level_names(child)
        for h in getattr(stmt, "handlers", []):
            for child in h.body:
                names |= top_level_names(child)
        return names
    for t in targets:
        for n in ast.walk(t):
            if isinstance(n, ast.Name):
                names.add(n.id)
    return names


def loaded_names(nodes):
    out = set()
    for node in nodes:
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                out.add(n.id)
            elif isinstance(n, (ast.Global, ast.Nonlocal)):
                out.update(n.names)
    return out


def third_party_imports(tree):
    """name -> import line, for app.py's top-level non-first-party imports."""
    out = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                if not a.name.startswith("silentshorts"):
                    bound = a.asname or a.name.split(".")[0]
                    out[bound] = (f"import {a.name} as {a.asname}" if a.asname
                                  else f"import {a.name.split('.')[0]}")
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 \
                and not (stmt.module or "").startswith("silentshorts"):
            for a in stmt.names:
                bound = a.asname or a.name
                out[bound] = (f"from {stmt.module} import {a.name}"
                              + (f" as {a.asname}" if a.asname else ""))
    return out


def scope_tables(table):
    yield table
    for child in table.get_children():
        yield from scope_tables(child)


def global_name_nodes(block_src, block_tree):
    """Every ast.Name in the block that resolves to module scope."""
    top = symtable.symtable(block_src, "<block>", "exec")
    by_key = {}
    for t in scope_tables(top):
        if t is not top:
            by_key.setdefault((t.get_name(), t.get_lineno()), []).append(t)

    found = []

    def table_for(node):
        name = {ast.Lambda: "lambda", ast.ListComp: "listcomp", ast.SetComp: "setcomp",
                ast.DictComp: "dictcomp", ast.GeneratorExp: "genexpr"}.get(type(node))
        name = name or node.name
        cands = by_key.get((name, node.lineno))
        if not cands:
            fail(f"no symbol table for {name} at block line {node.lineno}")
        return cands[0]

    def visit(node, table):
        scoped = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                  ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        if isinstance(node, scoped):
            inner = table_for(node)
            # Parts evaluated in the enclosing scope.
            outer_parts = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                outer_parts += node.decorator_list
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                a = node.args
                outer_parts += a.defaults + [d for d in a.kw_defaults if d is not None]
                if not isinstance(node, ast.Lambda):
                    for arg in a.posonlyargs + a.args + a.kwonlyargs + [a.vararg, a.kwarg]:
                        if arg is not None and arg.annotation is not None:
                            outer_parts.append(arg.annotation)
                    if node.returns is not None:
                        outer_parts.append(node.returns)
            if isinstance(node, ast.ClassDef):
                outer_parts += node.bases + [k.value for k in node.keywords]
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                outer_parts.append(node.generators[0].iter)
            for p in outer_parts:
                visit(p, table)
            skip = {id(p) for p in outer_parts}
            for child in ast.iter_child_nodes(node):
                if id(child) in skip or isinstance(child, ast.arguments):
                    continue
                if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)) \
                        and child is node.generators[0]:
                    visit(child.target, inner)
                    for cond in child.ifs:
                        visit(cond, inner)
                    continue
                visit(child, inner)
            return
        if isinstance(node, ast.Name):
            sym = table.lookup(node.id)
            is_module = table.get_type() == "module"
            if is_module or sym.is_global():
                found.append(node)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, table)

    for stmt in block_tree.body:
        visit(stmt, top)
    return found


def route_decorators(tree):
    """(method, path, lineno) for each @app.<method>("path") in the tree."""
    out = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in stmt.decorator_list:
                if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                        and isinstance(d.func.value, ast.Name) and d.func.value.id == "app"
                        and d.func.attr in ROUTE_METHODS and d.args
                        and isinstance(d.args[0], ast.Constant)):
                    out.append((d.func.attr, d.args[0].value, stmt.lineno))
    return out


def path_regex(path):
    return re.compile("^" + re.sub(r"\{[^}:]+:path\}", ".+",
                                   re.sub(r"\{[^}:]+\}", "[^/]+", path)) + "$")


def sample(path):
    return re.sub(r"\{[^}]+\}", "x", path)


ALIAS_LINE = re.compile(
    r"^(?P<indent>[ \t]*)(?:from silentshorts\.api import (?:app as (?P<a1>\w+)|(?P<a4>app))"
    r"|import silentshorts\.api\.app as (?P<a2>\w+)"
    r"|(?P<a3>\w+) = pytest\.importorskip\([\"']silentshorts\.api\.app[\"']\))\s*$")


FROM_APP = re.compile(r"^(?P<indent>[ \t]*)from silentshorts\.api\.app import (?P<names>[\w, ]+?)\s*$")


def retarget_tests(module, names):
    """Point tests that reach a moved name through the app module at the new one."""
    changed = []
    tests = os.path.join(ROOT, "tests")
    for f in sorted(os.listdir(tests)):
        if not f.endswith(".py"):
            continue
        path = os.path.join(tests, f)
        raw = open(path, encoding="utf-8", newline="").read()
        nl = "\r\n" if "\r\n" in raw else "\n"
        lines = raw.split(nl)
        aliases = {}
        for i, ln in enumerate(lines):
            m = ALIAS_LINE.match(ln)
            if m:
                aliases.setdefault(m.group("a1") or m.group("a2") or m.group("a3") or m.group("a4"), []).append(i)
        new_alias = f"{module}_routes"
        hit = False
        for alias in aliases:
            for n in names:
                pat = re.compile(rf"\b{alias}(\.{n}\b|, *\"{n}\")")
                for i, ln in enumerate(lines):
                    if pat.search(ln):
                        lines[i] = pat.sub(lambda m: new_alias + m.group(1), ln)
                        hit = True
        for i, ln in enumerate(lines):
            m = FROM_APP.match(ln)
            if m:
                parts = [x.strip() for x in m.group("names").split(",")]
                moved = [x for x in parts if x.split(" as ")[0] in names]
                if moved:
                    stay = [x for x in parts if x not in moved]
                    ind = m.group("indent")
                    new = [f"{ind}from silentshorts.api.routes.{module} import {', '.join(moved)}"]
                    if stay:
                        new.insert(0, f"{ind}from silentshorts.api.app import {', '.join(stay)}")
                    lines[i] = nl.join(new)
                    hit = True
        if not hit:
            continue
        for i in sorted((i for idxs in aliases.values() for i in idxs), reverse=True):
            if True:
                m = ALIAS_LINE.match(lines[i])
                ind = m.group("indent")
                imp = (f"{ind}{new_alias} = pytest.importorskip(\"silentshorts.api.routes.{module}\")"
                       if m.group("a3") else
                       f"{ind}from silentshorts.api.routes import {module} as {new_alias}")
                if lines[i + 1:i + 2] != [imp]:
                    lines.insert(i + 1, imp)
        open(path, "w", encoding="utf-8", newline="").write(nl.join(lines))
        changed.append(path)
    return changed


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    if len(args) != 3:
        fail(__doc__)
    module, start_text, end_text = args
    target = os.path.join(ROOT, "silentshorts", "api", "routes", f"{module}.py")
    if os.path.exists(target):
        fail(f"{target} exists")

    raw = open(APP, "rb").read().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.replace("\r\n", "\n").split("\n")
    try:
        s = int(start_text) - 1 if start_text.isdigit() else lines.index(start_text)
        e = (len(lines) if end_text == "EOF" else int(end_text) - 1 if end_text.isdigit()
             else lines.index(end_text, s + 1))
    except ValueError as err:
        fail(f"marker not found: {err}")
    if INCLUDE_MARK in lines[s:e]:
        fail("section overlaps the include block")

    full_tree = ast.parse("\n".join(lines))
    app_names = set().union(*(top_level_names(st) for st in full_tree.body))
    imports3 = third_party_imports(full_tree)

    block_tree = ast.parse("\n".join(lines[s:e]))
    stmts = block_tree.body
    # Line span of each top-level statement in the block (decorators and the
    # comments above it travel with it).
    spans = []
    for i, st in enumerate(stmts):
        first = min([st.lineno] + [d.lineno for d in getattr(st, "decorator_list", [])]) - 1
        last = st.end_lineno - 1
        spans.append([first, last])
    for i in range(len(spans)):
        spans[i][0] = 0 if i == 0 else spans[i - 1][1] + 1
    spans[-1][1] = e - s - 1  # trailing comments/blank lines go with the last one
    stmt_names = [top_level_names(st) for st in stmts]

    rest_nodes = [st for st in full_tree.body
                  if not (s < st.lineno <= e or (s < st.end_lineno <= e))]
    rest_used = loaded_names(rest_nodes)
    # Route modules moved earlier read app.py names as core.NAME: those stay too.
    routes_dir = os.path.join(ROOT, "silentshorts", "api", "routes")
    if os.path.isdir(routes_dir):
        for f in os.listdir(routes_dir):
            if f.endswith(".py"):
                text = open(os.path.join(routes_dir, f), encoding="utf-8").read()
                rest_used |= set(re.findall(r"\bcore\.(\w+)", text))
    # Other files reaching into app.py by attribute: keep those names too.
    external = set()
    for d in ("silentshorts", "tests", "cli"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, d)):
            for f in files:
                if f.endswith(".py") and os.path.join(dirpath, f) != APP \
                        and not f.startswith(module):
                    external.add(open(os.path.join(dirpath, f), encoding="utf-8").read())
    external = "\n".join(external)

    keep = [False] * len(stmts)
    changed = True
    while changed:
        changed = False
        used = set(rest_used)
        for i, st in enumerate(stmts):
            if keep[i]:
                used |= loaded_names([st])
        for i, names in enumerate(stmt_names):
            if not keep[i] and names & used:
                keep[i] = changed = True
    moved_names = set().union(set(), *(n for k, n in zip(keep, stmt_names) if not k))
    reached = sorted(n for n in moved_names
                     if re.search(rf"(app_module|appmod|_app|\bapp)\s*[.,]\s*\"?{re.escape(n)}\b",
                                  external)
                     or re.search(rf"from silentshorts\.api\.app import [\w, ]*\b{re.escape(n)}\b",
                                  external))

    kept_lines, moved_lines = [], []
    for k, (a, b) in zip(keep, spans):
        (kept_lines if k else moved_lines).append((a, b))
    if not moved_lines:
        fail("nothing to move: every statement is still used by app.py")

    block_lines = lines[s:e]
    move_src_lines = []
    for a, b in moved_lines:
        move_src_lines += block_lines[a:b + 1]
    move_src = "\n".join(move_src_lines) + "\n"
    move_tree = ast.parse(move_src)

    for n in ast.walk(move_tree):
        if isinstance(n, ast.Name) and n.id in ("core", "router"):
            fail(f"moved code already uses the name {n.id!r} (line {n.lineno})")
        if isinstance(n, ast.Global) and set(n.names) - moved_names:
            fail(f"moved code declares app.py globals {set(n.names) - moved_names}")

    needed_imports = set()
    edits = []  # (line_idx, col_start, col_end, text)
    src_lines = move_src.split("\n")
    for node in global_name_nodes(move_src, move_tree):
        name = node.id
        if name in moved_names:
            continue
        if not isinstance(node.ctx, ast.Load):
            fail(f"moved code assigns app.py global {name!r} (line {node.lineno})")
        if name not in app_names:
            if not hasattr(builtins, name):
                fail(f"undefined name {name!r} at moved line {node.lineno}")
            continue
        line = src_lines[node.lineno - 1].encode("utf-8")
        if line[node.col_offset:node.end_col_offset].decode("utf-8") != name:
            fail(f"position mismatch for {name!r} at moved line {node.lineno}")
        if name in imports3:
            needed_imports.add(imports3[name])
            continue
        edits.append((node.lineno - 1, node.col_offset, node.end_col_offset, f"core.{name}"))

    # @app.<method>( -> @router.<method>(
    for st in move_tree.body:
        for d in getattr(st, "decorator_list", []):
            if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                    and isinstance(d.func.value, ast.Name) and d.func.value.id == "app"
                    and d.func.attr in ROUTE_METHODS):
                v = d.func.value
                edits = [x for x in edits if (x[0], x[1]) != (v.lineno - 1, v.col_offset)]
                edits.append((v.lineno - 1, v.col_offset, v.end_col_offset, "router"))

    for li, a, b, text in sorted(edits, reverse=True):
        enc = src_lines[li].encode("utf-8")
        src_lines[li] = (enc[:a] + text.encode("utf-8") + enc[b:]).decode("utf-8")
    body = "\n".join(src_lines).strip("\n") + "\n"

    # Moved routes now register after every app.py route. Refuse when one of
    # them could be shadowed by a route that used to come after it.
    moved_routes = route_decorators(move_tree)
    later = [r for r in route_decorators(full_tree) if r[2] > e]
    for m, p, _ in moved_routes:
        for m2, p2, ln in later:
            if m == m2 and path_regex(p2).match(sample(p)):
                fail(f"{m.upper()} {p} would now be shadowed by {p2} (app.py line {ln})")

    title = (module.replace("_", " ").capitalize() + " routes, split out of app.py.")
    header = [f'"""{title}', "",
              "Names shared with the rest of the API are read as ``core.NAME`` (core is",
              "silentshorts.api.app) at call time, so app.py keeps one copy of the state",
              "and tests that patch ``app_module.NAME`` reach this code too.", '"""']
    plain = sorted(i for i in needed_imports if i.startswith("import "))
    froms = {}
    for i in needed_imports | {"from fastapi import APIRouter"}:
        if i.startswith("from "):
            mod, name = i[5:].split(" import ", 1)
            froms.setdefault(mod, []).append(name)
    imps = plain + [f"from {m} import {', '.join(sorted(froms[m]))}" for m in sorted(froms)]
    new_src = "\n".join(header + imps + ["", "from silentshorts.api import app as core", "",
                                         "router = APIRouter()", "", "", ""]) + body

    new_lines = lines[:s]
    for a, b in kept_lines:
        new_lines += block_lines[a:b + 1]
    new_lines += lines[e:]
    while new_lines and new_lines[-1] == "":
        new_lines.pop()
    if INCLUDE_MARK in new_lines:
        mark = new_lines.index(INCLUDE_MARK)
        head = new_lines[:mark]
        while head and head[-1] == "":
            head.pop()
        new_lines = head + ["", ""] + new_lines[mark:]
    else:
        new_lines += ["", "", INCLUDE_MARK]
    squeezed = []
    for ln in new_lines:
        if not (ln == "" and squeezed[-2:] == ["", ""]):
            squeezed.append(ln)
    new_lines = squeezed
    new_lines += [f"from silentshorts.api.routes import {module} as _{module}  # noqa: E402",
                  f"app.include_router(_{module}.router)"]
    new_app = nl.join(new_lines) + nl

    kept_desc = [", ".join(sorted(n)) for k, n in zip(keep, stmt_names) if k]
    print(f"move app.py lines {s + 1}-{e}: {lines[s][:60]!r} .. {lines[e - 1][:60]!r}")
    print(f"move {len(move_src_lines)} lines ({len(moved_routes)} routes) to {module}.py")
    print(f"kept in app.py: {kept_desc or 'nothing'}")
    print(f"core names used: {len({t for *_, t in edits if t.startswith('core.')})}")
    if reached:
        print(f"other files reach these moved names through app: {reached}")
    if dry:
        return
    for path in retarget_tests(module, set(reached)):
        print(f"retargeted {os.path.relpath(path, ROOT)}")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    init = os.path.join(os.path.dirname(target), "__init__.py")
    if not os.path.exists(init):
        with open(init, "w", encoding="utf-8") as f:
            f.write('"""Route groups split out of silentshorts/api/app.py (ops/split_app_routes.py)."""\n')
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_src)
    with open(APP, "wb") as f:
        f.write(new_app.encode("utf-8"))


if __name__ == "__main__":
    main()
