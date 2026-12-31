"""
extract_api_docs.py — python-native API reference extraction (residual 19).

NOT a copy of the TypeScript TypeDoc machinery: TypeDoc is static type
analysis; this is runtime introspection with the stdlib `inspect` module —
a design the language itself makes possible. Zero new dependencies.

Walks the package source tree, extracts every public symbol (classes with
their public methods, functions) per module — respecting module-level
__all__ when present — and emits two artifacts:

  docs/dev-guide/_extracted/api.json   machine-readable extraction
  docs/dev-guide/api-reference.mdx     rendered reference, MDX-safe

Usage:
  python tools/extract_api_docs.py           regenerate the artifacts
  python tools/extract_api_docs.py --check   oracle mode: exit 1 if the
                                             committed artifacts differ
                                             from a fresh regeneration
"""

import importlib
import inspect
import json
import pkgutil
import re
import sys
from pathlib import Path

PACKAGE = "primebrick_dal"
PRETTY = "primebrick-dal"

ROOT = Path(__file__).resolve().parent.parent
OUT_JSON = ROOT / "docs" / "dev-guide" / "_extracted" / "api.json"
OUT_MDX = ROOT / "docs" / "dev-guide" / "api-reference.mdx"


def is_public(name: str, module_all) -> bool:
    if module_all is not None:
        return name in module_all
    return not name.startswith("_")


def safe_signature(obj) -> str:
    try:
        sig = str(inspect.signature(obj))
    except (ValueError, TypeError):
        return ""
    # default values that are objects (functions, sentinels) repr with memory
    # addresses — non-deterministic across processes, pure noise for a reader.
    # Normalize the address away: the oracle property requires byte-stability.
    return re.sub(r" at 0x[0-9a-fA-F]+", "", sig)


def doc_of(obj) -> str:
    return inspect.getdoc(obj) or ""


def extract_module(mod) -> dict:
    """Extract the public symbols DEFINED in this module. Re-exports whose
    __module__ points elsewhere are omitted — each symbol is documented in
    its defining module exactly once."""
    module_all = getattr(mod, "__all__", None)
    all_set = set(module_all) if module_all else None
    symbols = []
    for name in sorted(dir(mod)):
        if not is_public(name, all_set):
            continue
        obj = getattr(mod, name)
        if inspect.isclass(obj):
            if obj.__module__ != mod.__name__:
                continue
            methods = []
            for mname in sorted(dir(obj)):
                if mname.startswith("_"):
                    continue
                try:
                    member = inspect.getattr_static(obj, mname)
                except AttributeError:
                    continue
                if isinstance(member, (staticmethod, classmethod)):
                    fn = member.__func__
                    kind = "method"
                elif isinstance(member, property):
                    methods.append({
                        "name": mname,
                        "kind": "property",
                        "signature": "",
                        "docstring": doc_of(member.fget) if member.fget else "",
                    })
                    continue
                elif inspect.isfunction(member):
                    fn = member
                    kind = "method"
                else:
                    continue
                if fn.__module__ != mod.__name__:
                    continue
                methods.append({
                    "name": mname,
                    "kind": kind,
                    "signature": safe_signature(fn),
                    "docstring": doc_of(fn),
                })
            symbols.append({
                "name": name,
                "kind": "class",
                "signature": safe_signature(obj),
                "docstring": doc_of(obj),
                "members": methods,
            })
        elif inspect.isfunction(obj) or inspect.isbuiltin(obj):
            if obj.__module__ != mod.__name__:
                continue
            symbols.append({
                "name": name,
                "kind": "function",
                "signature": safe_signature(obj),
                "docstring": doc_of(obj),
                "members": [],
            })
    return {
        "name": mod.__name__,
        "docstring": doc_of(mod),
        "symbols": symbols,
    }


def extract() -> dict:
    sys.path.insert(0, str(ROOT / "src"))
    pkg = importlib.import_module(PACKAGE)
    modules = [extract_module(pkg)]
    failures: list[tuple[str, str]] = []
    pkg_path = Path(pkg.__file__).parent
    for info in sorted(pkgutil.walk_packages([str(pkg_path)], prefix=f"{PACKAGE}."), key=lambda i: i.name):
        try:
            mod = importlib.import_module(info.name)
        except Exception as exc:
            failures.append((info.name, f"{type(exc).__name__}: {exc}"))
            continue
        modules.append(extract_module(mod))
    if failures:
        detail = "; ".join(f"{name} ({err})" for name, err in failures)
        raise SystemExit(
            f"extraction FAIL-CLOSED: {len(failures)} module(s) not importable in this environment: "
            f"{detail} — a silently partial artifact is worse than no artifact: run the extraction "
            "in the governed dev container with the full sibling geometry (PYTHONPATH spanning the family)."
        )
    version = getattr(pkg, "__version__", "0.0.0")
    return {
        "extractor": "tools/extract_api_docs.py — stdlib inspect runtime introspection",
        "package": PRETTY,
        "version": version,
        "modules": modules,
    }


def mdx_safe(s: str) -> str:
    """Escape { } < > outside inline code spans as HTML numeric entities —
    same escaping contract as the TS renderer: MDX parses them as JS/JSX
    otherwise and the zudoku build breaks."""
    out = []
    i = 0
    in_code = False
    while i < len(s):
        ch = s[i]
        if ch == "`":
            in_code = not in_code
            out.append(ch)
        elif not in_code and ch in "{}<>":
            out.append(f"&#{ord(ch)};")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def render_sig(sig: str) -> str:
    """Stringified annotations (from __future__ import annotations) render with
    literal quotes — noise for a reader. Strip them in annotation positions
    only: after ': ' and after '-> '. Defaults keep their quotes."""
    sig = re.sub(r"(?<=: )'([^']*)'", r"\1", sig)
    sig = re.sub(r"(?<=-> )'([^']*)'", r"\1", sig)
    return sig


def inline(text: str) -> str:
    """Collapse a docstring to one safe prose line for table cells."""
    return mdx_safe(" ".join(text.split()))


def cell(text: str) -> str:
    """Table-cell safety: a raw pipe inside a cell terminates it at the GFM
    parser level regardless of backtick spans — the cell count shifts and the
    displaced content breaks the MDX build (measured by the zudoku prova del 9
    on union-type signatures: `X | None` inside a signature cell). The escape
    is backslash-pipe — the GFM canonical mechanism, same as the TS renderer
    contract (render-api-reference.mjs esc()); HTML entities do NOT decode
    inside code spans and render as visible noise (measured)."""
    return text.replace("|", "\\|")


def render(data: dict) -> str:
    lines = [
        "---",
        "title: API Reference",
        f"description: Complete API reference for {data['package']} — every public symbol.",
        "---",
        "<!-- AUTO-GENERATED:reference -->",
        "",
        "# API Reference",
        "",
        f"Every public symbol from `{data['package']}` (v{data['version']}), rendered mechanically",
        "from the stdlib-inspect extraction. This page is regenerated from",
        "`docs/dev-guide/_extracted/api.json` by `python tools/extract_api_docs.py` —",
        "do not edit by hand.",
        "",
    ]
    for mod in data["modules"]:
        if not mod["symbols"]:
            continue
        lines.append(f"## `{mod['name']}`")
        lines.append("")
        if mod["docstring"]:
            lines.append(mdx_safe(mod["docstring"].split("\n")[0]))
            lines.append("")
        classes = [s for s in mod["symbols"] if s["kind"] == "class"]
        functions = [s for s in mod["symbols"] if s["kind"] == "function"]
        for sym in classes:
            sig = sym["signature"]
            lines.append(f"### `{sym['name']}{render_sig(sig)}`")
            lines.append("")
            # dataclass auto-docstrings are the constructor signature itself —
            # pure duplication under the heading; suppress them in render
            # (api.json keeps the faithful extraction).
            cls_doc = sym["docstring"]
            if cls_doc.startswith(f"{sym['name']}("):
                cls_doc = ""
            if cls_doc:
                lines.append(mdx_safe(cls_doc.split("\n\n")[0].replace("\n", " ")))
                lines.append("")
            members = sym["members"]
            if members:
                lines.append("| Member | Signature | Description |")
                lines.append("|--------|-----------|-------------|")
                for m in members:
                    desc = inline(m["docstring"].split("\n")[0]) if m["docstring"] else ""
                    m_sig = render_sig(m["signature"]) if m["signature"] else m["kind"]
                    lines.append(f"| `{m['name']}` | `{cell(m_sig)}` | {cell(desc)} |")
                lines.append("")
        if functions:
            lines.append("| Function | Signature | Description |")
            lines.append("|----------|-----------|-------------|")
            for sym in functions:
                desc = inline(sym["docstring"].split("\n")[0]) if sym["docstring"] else ""
                lines.append(f"| `{sym['name']}` | `{cell(render_sig(sym['signature']))}` | {cell(desc)} |")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    check_mode = "--check" in sys.argv
    data = extract()
    api_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    mdx_text = render(data)
    if check_mode:
        ok = True
        for path, fresh in [(OUT_JSON, api_text), (OUT_MDX, mdx_text)]:
            committed = path.read_bytes().decode("utf-8") if path.exists() else None
            if committed != fresh:
                rel = path.relative_to(ROOT)
                print(f"DRIFT: {rel} — run: python tools/extract_api_docs.py", file=sys.stderr)
                ok = False
        return 0 if ok else 1
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_bytes(api_text.encode("utf-8"))
    OUT_MDX.write_bytes(mdx_text.encode("utf-8"))
    symbols = sum(len(m["symbols"]) for m in data["modules"])
    print(f"extracted {symbols} public symbols across {len(data['modules'])} modules — api.json + api-reference.mdx written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
