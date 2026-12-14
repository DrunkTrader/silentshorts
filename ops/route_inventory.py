"""Print every route the API serves, one per line, sorted.

    python ops/route_inventory.py > routes.txt

Each line is: methods, path, endpoint name, request parameters, dependency
names. Run it before and after moving routes; the two outputs must be equal.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.routing import APIRoute  # noqa: E402

from silentshorts.api import app as app_module  # noqa: E402


def walk(routes):
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            yield from walk(inner.routes)
        else:
            yield r


def dep_names(dependant):
    out = []
    for d in dependant.dependencies:
        call = d.call
        out.append(getattr(call, "__qualname__", repr(call)))
        out += dep_names(d)
    return out


def describe(r):
    if not isinstance(r, APIRoute):
        return f"{type(r).__name__} | {getattr(r, 'path', '')} | {getattr(r, 'name', '')}"
    d = r.dependant
    params = sorted(p.name for p in (d.path_params + d.query_params + d.header_params
                                     + d.body_params + d.cookie_params))
    rc = getattr(r.response_class, "value", r.response_class)
    return " | ".join([",".join(sorted(r.methods)), r.path, r.endpoint.__name__,
                       ",".join(params), ",".join(sorted(dep_names(d))),
                       getattr(rc, "__name__", "?"), str(r.status_code or "")])


for line in sorted(describe(r) for r in walk(app_module.app.routes)):
    print(line)
