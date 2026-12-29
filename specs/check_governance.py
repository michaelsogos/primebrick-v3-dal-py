"""
check_governance.py — governance bootstrap END-USER contract (persistent spec).

End user: the next agent/developer opening this repo. They must find the
full Primebrick governance system from the first minute: agent instructions,
canonical docs, rule pointers, gitflow, LF enforcement. Zero-dependency
stdlib script — runnable any time: `python specs/check_governance.py`.
Exit 0 = conforming, exit 1 = violations printed.
"""
import sys
from pathlib import Path

# Windows console defaults to cp1252 — force utf-8 so markers render everywhere.
# (First python-on-windows platform lesson of the port: never assume utf-8 stdio.)
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

ROOT = Path(__file__).resolve().parent.parent
failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        failures.append(msg)


def text(rel: str) -> str:
    p = ROOT / rel
    return p.read_text(encoding="utf-8") if p.exists() else ""


# ─── 1. the governance skeleton exists ───────────────────────────────────────
REQUIRED_FILES = [
    "AGENTS.md",
    "docs/gitflow.md",
    "docs/ai/README.md",
    "docs/ai/workflow.md",
    "docs/ai/commit-verification.md",
    "docs/ai/file-operations.md",
    "docs/ai/temp-files.md",
    "docs/ai/always-check-rules-first.md",
    "docs/ai/package-versioning.md",
    "docs/ai/enforcement-over-verification.md",
    "docs/ai/data-model-conventions.md",
    ".gitattributes",
    ".gitignore",
]
for rel in REQUIRED_FILES:
    check((ROOT / rel).exists(), f"missing required governance file: {rel}")

# ─── 2. AGENTS.md carries the contract markers ───────────────────────────────
agents = text("AGENTS.md")
for marker, why in [
    ("Documentation is the contract", "doc-as-contract doctrine"),
    ("commit", "commit cadence section"),
    ("requires-python", "python version floor declared"),
    ("3.13", "minimum python version"),
    ("FIXED", "fixed-versioning doctrine"),
    ("snake_case", "data model convention"),
    ("fabric-spec", "conformance contract reference"),
]:
    check(marker.lower() in agents.lower(), f"AGENTS.md missing marker '{marker}' ({why})")

# ─── 3. every .devin/rules pointer resolves to an existing canonical doc ─────
rules_dir = ROOT / ".devin" / "rules"
check(rules_dir.is_dir(), "missing .devin/rules/ directory")
if rules_dir.is_dir():
    pointers = sorted(rules_dir.glob("*.md"))
    check(len(pointers) >= 6, f"too few rule pointers ({len(pointers)} < 6)")
    for pointer in pointers:
        body = pointer.read_text(encoding="utf-8")
        check("docs/ai/" in body or "docs/gitflow.md" in body,
              f".devin/rules/{pointer.name} does not point to a canonical doc")
        # the pointed canonical doc must exist for docs/ai pointers
        if "docs/ai/" in body:
            name = body.split("docs/ai/")[1].split(".md")[0].split("`")[0].strip().strip("/")
            target = ROOT / "docs" / "ai" / f"{name}.md"
            check(target.exists(),
                  f".devin/rules/{pointer.name} points to docs/ai/{name}.md which does not exist")

# ─── 4. LF enforcement + python hygiene ───────────────────────────────────────
gitattributes = text(".gitattributes")
check("eol=lf" in gitattributes or "text" in gitattributes,
      ".gitattributes does not enforce LF line endings")
gitignore = text(".gitignore")
for entry in ["__pycache__", ".venv", "dist", ".egg-info"]:
    check(entry in gitignore, f".gitignore missing python entry: {entry}")


# ─── 5. docs extraction freshness oracle (residual-19 family) ────────────────
# The API reference is mechanical, never hand-maintained: regenerate in memory
# and compare bytes — drift fails the commit-time governance run, the same
# oracle property as fabric-spec extraction. Repair: python tools/extract_api_docs.py
extractor = ROOT / "tools" / "extract_api_docs.py"
check(extractor.exists(), "tools/extract_api_docs.py missing — extraction machinery absent")
if extractor.exists():
    import subprocess
    proc = subprocess.run(
        [sys.executable, str(extractor), "--check"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    check(proc.returncode == 0,
          "docs extraction drift — run: python tools/extract_api_docs.py "
          f"({(proc.stderr or proc.stdout).strip()[:120]})")

# ─── verdict ──────────────────────────────────────────────────────────────────
if failures:
    print(f"GOVERNANCE RED — {len(failures)} violation(s):")
    for f in failures:
        print(f"  ✗ {f}")
    sys.exit(1)
print("GOVERNANCE GREEN — repo governance contract satisfied")
sys.exit(0)
