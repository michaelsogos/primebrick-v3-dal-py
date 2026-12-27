"""types.py — python port of schema-types.ts: the shared shapes for entity
vs database schema snapshots.

Python carries the shapes as plain dicts — the TS type declarations exist
to constrain the TS compiler; the contractual content is the KEY SET and
the value semantics, documented here against the reference:

SchemaColumnMeta dict keys (all optional unless noted):
    name              (required) SQL identifier
    ordinalPosition   1-based ordinal — declaration order entity-side
    dataType          information_schema-style or entity hint
    typname           physical type name (pg_type.typname semantics)
    typeOid           pg_type.oid
    typcategory       pg_type typcategory
    formatType        pg_catalog.format_type rendering
    numericPrecision / numericScale
    isNullable        bool
    isPrimaryKey      entity @Key / db PK discovery
    isUnique          entity @Unique → CREATE UNIQUE INDEX in DDL
    isPostgresIdentity surrogate bigint identity
    defaultSql        SQL DEFAULT expression (raw)
    propertyKey       entity-side backing property

SchemaIndexMeta dict keys: name, columns (list), using, opclass, where,
isUnique, nullsNotDistinct, sort, nulls, with (dict), expressions,
definition, isConstraint.

SchemaForeignKeyMeta dict keys: name, column, refSchema, refTable,
refColumn, onDelete, onUpdate.

SchemaTableMeta dict keys: kind ("table"), schema, name, entityClassName,
artifact ("fle_ext"|"fle_crypto_keys"), isAuditable, partition, retention,
auditRetention, partitionChildOf, indexes, foreignKeys, columns (dict).

SchemaSnapshot dict keys: version (1), generatedAt, source
("entities"|"database"), capturesDefaults, tables (dict keyed by
`schema.name` via table_key).
"""


def table_key(schema: str, name: str) -> str:
    return f"{schema}.{name}"
