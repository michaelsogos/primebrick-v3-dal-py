"""DX tests — schema_domain pure edges: validation vocabulary, resolution
precedence, shared-table exemption. The live harness measures the contract
end-to-end; these pin the pure construction rules in isolation."""

import unittest

from primebrick_dal.schema_domain import (
    PLATFORM_SHARED_TABLES,
    SchemaDomainViolationError,
    configure_schema_domain,
    reset_schema_domain,
    resolve_entity_schema,
)


class TestConfigureValidation(unittest.TestCase):
    def tearDown(self):
        reset_schema_domain()

    def test_empty_schemas_throws_verbatim(self):
        with self.assertRaises(SchemaDomainViolationError) as ctx:
            configure_schema_domain([])
        self.assertEqual(str(ctx.exception), "DalConfig.schemas must be a non-empty array of schema names")
        self.assertEqual(ctx.exception.code, "SCHEMA_DOMAIN_VIOLATION")

    def test_invalid_schema_name_embeds_regex_text(self):
        with self.assertRaises(SchemaDomainViolationError) as ctx:
            configure_schema_domain(["Bad-Name"])
        msg = str(ctx.exception)
        self.assertIn("[Bad-Name]", msg)
        self.assertIn("/^[a-z_][a-z0-9_]*$/", msg)  # the regex text IS the contract

    def test_primary_is_first_schema(self):
        domain = configure_schema_domain(["alpha", "beta"])
        self.assertEqual(domain.primary, "alpha")

    def test_platform_shared_tables_always_unioned(self):
        domain = configure_schema_domain(["spec"])
        for t in ("user_profiles", "translations", "service_registry"):
            self.assertIn(t, domain.shared_tables)


class TestResolution(unittest.TestCase):
    def tearDown(self):
        reset_schema_domain()

    def test_pin_wins_over_primary(self):
        configure_schema_domain(["spec", "shared"])
        self.assertEqual(resolve_entity_schema(table_schema="shared", table_name="items"), "shared")

    def test_unpinned_resolves_primary(self):
        configure_schema_domain(["spec", "shared"])
        self.assertEqual(resolve_entity_schema(table_name="items"), "spec")

    def test_no_domain_falls_back_guard_inert(self):
        # no configure at all — standalone tooling keeps working
        self.assertEqual(resolve_entity_schema(table_name="items"), "public")
        self.assertEqual(resolve_entity_schema(table_schema="anything", table_name="items"), "anything")

    def test_outside_domain_throws_unless_shared(self):
        configure_schema_domain(["spec"])
        with self.assertRaises(SchemaDomainViolationError):
            resolve_entity_schema(table_schema="public", table_name="random_table")
        # platform invariant exempt
        self.assertEqual(resolve_entity_schema(table_schema="public", table_name="user_profiles"), "public")

    def test_custom_shared_table_exempt(self):
        configure_schema_domain(["spec"], ["legacy_table"])
        self.assertEqual(resolve_entity_schema(table_schema="other", table_name="legacy_table"), "other")

    def test_violation_message_shape(self):
        configure_schema_domain(["spec"])
        with self.assertRaises(SchemaDomainViolationError) as ctx:
            resolve_entity_schema(table_schema="other", table_name="items")
        self.assertEqual(
            str(ctx.exception),
            'entity targets schema "other" which is outside the declared domain [spec]',
        )


if __name__ == "__main__":
    unittest.main()
