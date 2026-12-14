"""Fail when code reaches a name through the app module that app.py no longer has.

    python ops/check_app_refs.py

Finds ``ALIAS.NAME``, ``setattr(ALIAS, "NAME"`` and
``from silentshorts.api.app import NAME`` in silentshorts/, tests/ and cli/,
where ALIAS is bound to silentshorts.api.app, and checks each NAME exists.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from silentshorts.api import app as app_module  # noqa: E402

ALIAS = re.compile(r"(?:from silentshorts\.api import app as (\w+)|import silentshorts\.api\.app as (\w+)"
                   r"|(\w+) = pytest\.importorskip\([\"']silentshorts\.api\.app[\"']\)"
                   r"|from silentshorts\.api import (app)\b(?! as))")
FROM_APP = re.compile(r"from silentshorts\.api\.app import (?:\(([^)]*)\)|([\w, ]+)$)", re.M)
# "app.py" in a comment and the docstring placeholder are not attribute reads.
NOT_NAMES = {"py", "NAME"}

missing = []
for d in ("silentshorts", "tests", "cli"):
    for dirpath, _, files in os.walk(os.path.join(ROOT, d)):
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(dirpath, f)
            text = open(path, encoding="utf-8").read()
            names = set()
            aliases = {next(g for g in m.groups() if g) for m in ALIAS.finditer(text)}
            if path.endswith(os.path.join("api", "routes", f)):
                aliases.add("core")
            for a in aliases:
                names |= set(re.findall(rf"(?<![\w.]){a}\.([A-Za-z_]\w*)", text))
                names |= set(re.findall(rf"\(\s*{a}\s*,\s*[\"']([A-Za-z_]\w*)[\"']", text))
            for m in FROM_APP.finditer(text):
                body = m.group(1) or m.group(2)
                names |= {n.strip().split(" as ")[0] for n in body.split(",") if n.strip()}
            for n in sorted(names - NOT_NAMES):
                if not hasattr(app_module, n):
                    missing.append(f"{os.path.relpath(path, ROOT)}: {n}")

print("\n".join(missing) or "app refs: ok")
sys.exit(1 if missing else 0)
