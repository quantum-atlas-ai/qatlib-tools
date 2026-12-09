"""Resolve non-mathematical public first-parent revisions to a supported snapshot.

The independent release/snapshot operator supplies a trusted Git checkout.
A request never triggers arbitrary Git/network operations in the HTTP gateway.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

SHA = re.compile(r"[0-9a-f]{40}")
MATH_CONFIG = frozenset({"lakefile.toml", "lakefile.lean", "lake-manifest.json",
                         "lean-toolchain", "lake-cache.toml", "qatlib-env.toml", ".gitattributes"})


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def math_path(path: str) -> bool:
    return path.endswith(".lean") or path in MATH_CONFIG


def fingerprint(repo: Path, revision: str) -> str:
    items=[]
    for raw in git(repo,"ls-tree","-rz",revision).split(b"\0"):
        if not raw: continue
        meta,name=raw.split(b"\t",1)
        path=os.fsdecode(name)
        if math_path(path):
            items.append((path,meta.decode()))
    if not any(path=="lean-toolchain" for path,_ in items) or not any(path=="Qatlib.lean" for path,_ in items):
        raise ValueError("not an actual Qatlib mathematical source tree")
    return hashlib.sha256(json.dumps(sorted(items),ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def aliases(repo: Path, active: str, head: str) -> dict:
    if not SHA.fullmatch(active) or not SHA.fullmatch(head):
        raise ValueError("expected exact Public Git revisions")
    if git(repo,"rev-parse",f"{active}^{{commit}}").decode().strip()!=active or git(repo,"rev-parse",f"{head}^{{commit}}").decode().strip()!=head:
        raise ValueError("revision commit identity mismatch")
    base_digest=fingerprint(repo,active)
    history=git(repo,"rev-list","--first-parent",head).decode().splitlines()
    out={"format":1,"active_revision":active,"public_head":head,
         "math_fingerprint":base_digest,"aliases":{},"transitions":[]}
    if active not in history:
        return out
    prev=active
    for rev in reversed(history[:history.index(active)]):
        changed=[os.fsdecode(p) for p in git(repo,"diff","--name-only","--no-renames","-z",prev,rev).split(b"\0") if p]
        math=[p for p in changed if math_path(p)]
        if math or fingerprint(repo,rev)!=base_digest:
            out["stopped_at"]={"revision":rev,"math_paths":sorted(math)}
            break
        out["aliases"][rev]=active
        out["transitions"].append({"from":prev,"to":rev,"changed_paths_count":len(changed),"math_paths":[]})
        prev=rev
    return out


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo",type=Path,required=True);p.add_argument("--active",required=True)
    p.add_argument("--head",required=True);p.add_argument("--out",type=Path,required=True)
    a=p.parse_args(argv);value=aliases(a.repo,a.active,a.head)
    temporary=a.out.with_name(a.out.name+".pending")
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n")
    os.replace(temporary,a.out)
    stop=value.get("stopped_at")
    print(json.dumps({"active":a.active,"head":a.head,"alias_count":len(value["aliases"]),"stopped_at":None if stop is None else {"revision":stop["revision"],"math_paths_count":len(stop["math_paths"])}}))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
