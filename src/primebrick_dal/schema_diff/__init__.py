"""schema_diff — python port of the reference schema-diff pipeline
(primebrick-dal-v3/src/schema-diff/): entity intent → canonical snapshot →
diff → SQL patch emission. Byte fidelity is the contract — the conformance
tribunal measures the emission byte-exactly against the TypeScript reference
(fabric-spec surface `schema-ddl-generation`).

Public surface mirrors the reference module index:
- build_entity_snapshot — entity metas → canonical intent snapshot
- compare_snapshots — intent vs catalog → the meta diff
- build_sql_patch_from_meta_diff — the patch bytes
- table_key — the `schema.name` key shape
"""

from .compare import compare_snapshots
from .emit import build_sql_patch_from_meta_diff
from .entity_snapshot import build_entity_snapshot
from .types import table_key

__all__ = [
    "build_entity_snapshot",
    "compare_snapshots",
    "build_sql_patch_from_meta_diff",
    "table_key",
]
