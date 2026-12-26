"""Entity-service registry — the name→service map behind domain ref display
joins. Byte-faithful port of dal-v3 src/entity/entity-registry.ts (W-REFJOIN).

`ref_entity` (the @Ref fact) stores the served entity NAME (the same string
the wire carries as `ref.entity`), so a ref join needs that name resolved
back to the target's service facts: its EntityDecl (schema/table/uid) and its
materialized display template — the SAME `resolve_display_template` rule the
served meta applies.

Registration happens inside `make_entity_service` — every entity service
built through the factory self-registers under the derived api name. The
brick's route composition warms every declared entity's display template at
boot (the register_ref_display sink) so the map is complete before the first
request; a name that never resolves (cross-domain ref, headless entity,
divergent naming) simply isn't here and the ref degrades to its raw uuid —
never a wrong join, never a boot failure.

The api-name convention is `PascalName` class minus the trailing `Entity`
suffix, camel→snake (`RdjoinCustomerEntity` → `rdjoin_customer`). Authored
api names follow it by convention; a divergent name degrades to the uuid
fallback by design.
"""

import re

# api name → {"entity": EntityDecl, "display": str | None}
_ENTITY_SERVICES = {}


def entity_api_name(entity_class_name: str) -> str:
    """`RdjoinCustomerEntity` → `rdjoin_customer`, exactly the reference
    derivation: strip the trailing `Entity` suffix, then camel→snake on the
    lower-or-digit → Upper boundary."""
    stripped = re.sub(r"Entity$", "", entity_class_name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stripped).lower()


def register_entity_service(entity, display=None, key=None):
    """Register one service's facts under its api name. `entity` is the
    EntityDecl; `key` is the served wire name when the composition carries it
    explicitly (the brick truth — python serves entities under declared names),
    the derived-from-class convention otherwise (the reference derivation,
    byte-exact). The merge rule is the reference one verbatim: a non-null
    display always lands; a null display NEVER downgrades a template a
    previous registration already carried (the route-decl registration owns
    the authored meta's template — a later bare service construction must
    never wash it away)."""
    if key is None:
        key = entity_api_name(entity.entity_class)
    prev = _ENTITY_SERVICES.get(key)
    _ENTITY_SERVICES[key] = {
        "entity": entity,
        "display": display if display is not None else (prev["display"] if prev else None),
    }


def lookup_entity_service(api_name: str):
    """The registered facts for one api name, or None when the name never
    resolved — the caller degrades to the raw uuid by design."""
    return _ENTITY_SERVICES.get(api_name)


def _reset_for_tests():
    """Test-only escape — the registry is process-global by design (exactly
    like the reference module-level Map); suites that need isolation reset
    explicitly, never implicitly."""
    _ENTITY_SERVICES.clear()
