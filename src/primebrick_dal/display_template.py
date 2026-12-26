"""Display-template → SQL renderer for join display projections — byte-faithful
port of dal-v3 src/query/display-template.ts (W-REFJOIN).

`"${key}"` tokens resolve against the joined entity's column metadata and are
projected off the join alias; everything else is literal text. The expression
is NULL when EVERY referenced column is NULL, so the outer
`COALESCE(expr, <raw col>::text)` fallback (orphan join row, non-uuid actor
like `system`) keeps identical semantics to the plain `display_name` column
case. A single-token template renders the bare column ref — `COALESCE` needs
no CASE wrapper.

Template keys are validated against the entity's persistence meta at RENDER
time (service construction / request-time join composition) — an unknown
`${key}` is a `ValidationError`, never a runtime `42703`.
"""

import re

from .errors import ValidationError
from .query_plane import quote_ident

TOKEN = re.compile(r"\$\{([^}]+)\}")


def _sql_literal(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def render_display_template(template: str, entity, alias: str) -> str:
    """SQL twin — `entity` is the python EntityDecl of the JOINED entity: the
    token keys resolve against its columns exactly like the reference resolves
    against getEntityPersistenceMeta(entity)."""
    cols = {c.name: c for c in entity.columns}
    operands = []
    guards = []
    bare_ref = None
    last = 0
    for m in TOKEN.finditer(template):
        if m.start() > last:
            operands.append(_sql_literal(template[last:m.start()]))
        key = m.group(1).strip()
        col = cols.get(key)
        if col is None:
            raise ValidationError(
                f'display template "{template}": ${{{key}}} is not a column of {entity.entity_class}'
            )
        ref = f"{quote_ident(alias)}.{quote_ident(col.name)}::text"
        guards.append(ref)
        operands.append(f"COALESCE({ref}, '')")
        if m.start() == 0 and len(m.group(0)) == len(template):
            bare_ref = ref
        last = m.start() + len(m.group(0))
    if last < len(template):
        operands.append(_sql_literal(template[last:]))

    if bare_ref is not None:
        return bare_ref  # "${key}" only — NULL propagates
    if len(guards) == 0:
        return _sql_literal(template)  # literal-only (degenerate)

    return f"CASE WHEN COALESCE({', '.join(guards)}) IS NULL THEN NULL ELSE {' || '.join(operands)} END"


def materialize_display_template(template: str, row: dict):
    """`${key}` tokens interpolate against the raw hydrated row — the python
    twin of `materializeDisplayTemplate`. `None` when EVERY token resolves to
    a null/None prop (same NULL-verdict the SQL renderer emits).

    This is the piece-5 display semantic for secured columns: the template can
    never SQL-render ciphertext, so the read path projects/fetches the values,
    decrypts them at the ONE edge, and composes the display name in memory —
    one read semantic for every tier."""
    any_value = False

    def _sub(m):
        nonlocal any_value
        v = row.get(m.group(1).strip())
        if v is not None:
            any_value = True
        return "" if v is None else str(v)

    out = TOKEN.sub(_sub, template)
    return out if any_value else None


def display_template_keys(template: str):
    """Token keys of a display template — construction-time analysis driver:
    which columns the template references, so the read path can tell
    SQL-renderable templates from secured ones (ciphertext can never
    SQL-render — the app-side composition path owns those)."""
    return [m.group(1).strip() for m in TOKEN.finditer(template)]
