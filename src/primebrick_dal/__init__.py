"""primebrick-dal — the python port of the Primebrick DAL (dal-pg mirror).

Public surface: entity declarations (entity.py) and the pure SQL generators
(sqlgen.py) measured byte-exact against the fabric-spec sql-generation
golden vectors.
"""

from .entity import Column, EntityDecl, TEST_ITEM, entity_by_name
from .sqlgen import generate

__all__ = ["Column", "EntityDecl", "TEST_ITEM", "entity_by_name", "generate"]

__version__ = "0.1.0"
