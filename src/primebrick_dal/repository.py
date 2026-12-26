"""Repository — the python mirror of primebrick-dal-v3 repository.ts:504.

The single-object consumption surface over the executor functions: in the
reference architecture the SDK's cache plane wraps THIS object
(`DalConfig.repoDecorator`, dal.ts:147) — without a repository there is
nothing to wrap, and the cache wrapper monkeypatching instance methods has
no seat. The facade is deliberately thin: every method derives the write
meta from the entity declaration and delegates to the module-level executor
— zero logic duplication, zero behavior of its own.

Methods take the entity CLASS (mirror of the reference signatures
`repo.findByUUID(cls, uuid, opts)`): the declaration rides the class as
`__entity_decl__`, and class-keyed facts (the cache decorators' weak maps)
resolve naturally.
"""

from __future__ import annotations

from .executor import (
    execute_add,
    execute_delete,
    execute_find,
    execute_find_by_id,
    execute_find_by_uuid,
    execute_hard_delete,
    execute_restore,
    execute_update,
    execute_update_many,
    write_meta_from_decl,
)

__all__ = ["Repository"]


class Repository:
    def __init__(self, conn):
        self.conn = conn

    @staticmethod
    def _meta(cls):
        return write_meta_from_decl(cls.__entity_decl__)

    # ─── single-row finders (the cacheable surface) ──────────────────────

    def find_by_uuid(self, cls, uuid_value, opts=None, *, throw_if_not_found=True, deleted_records=None):
        return execute_find_by_uuid(
            self.conn, self._meta(cls), uuid_value,
            throw_if_not_found=throw_if_not_found, deleted_records=deleted_records,
        )

    def find_by_id(self, cls, id_value, opts=None, *, throw_if_not_found=True, deleted_records=None):
        return execute_find_by_id(
            self.conn, self._meta(cls), id_value,
            throw_if_not_found=throw_if_not_found, deleted_records=deleted_records,
        )

    def find(self, cls, fields=None, opts=None, *, filters=None, throw_if_not_found=True, deleted_records=None):
        return execute_find(
            self.conn, self._meta(cls),
            filters=filters if filters is not None else fields,
            throw_if_not_found=throw_if_not_found, deleted_records=deleted_records,
        )

    # ─── writes ──────────────────────────────────────────────────────────

    def add(self, cls, payload, opts=None, *, actor=None, fle_custody=None):
        return execute_add(self.conn, self._meta(cls), payload, actor, fle_custody=fle_custody)

    def update(self, cls, payload, opts=None, *, actor=None, fle_custody=None):
        return execute_update(self.conn, self._meta(cls), payload, actor, fle_custody=fle_custody)

    def delete(self, cls, payload, opts=None, *, actor=None):
        return execute_delete(self.conn, self._meta(cls), payload, actor)

    def restore(self, cls, payload, opts=None, *, actor=None):
        return execute_restore(self.conn, self._meta(cls), payload, actor)

    def hard_delete(self, cls, payload, opts=None, *, actor=None):
        return execute_hard_delete(self.conn, self._meta(cls), payload, actor)

    def update_many(self, cls, rows, opts=None, *, actor=None, fle_custody=None):
        return execute_update_many(self.conn, self._meta(cls), rows, actor, fle_custody=fle_custody)
