from __future__ import annotations

from pathlib import Path

from pgdevkit.envtag import env_allowed, file_env, is_alter_file, strip_alter_suffix, strip_env_suffix


class TestFileEnv:
    def test_plain_sql_file_is_untagged(self) -> None:
        assert file_env(Path("grants.sql")) is None

    def test_init_sql_is_never_a_tag(self) -> None:
        assert file_env(Path("user.init.sql")) is None

    def test_prod_suffix_is_the_prod_tag(self) -> None:
        assert file_env(Path("grants.prod.sql")) == "prod"

    def test_arbitrary_env_name_is_a_tag(self) -> None:
        assert file_env(Path("seed.staging.sql")) == "staging"
        assert file_env(Path("seed.local_test.sql")) == "local_test"

    def test_non_sql_file_is_never_tagged(self) -> None:
        assert file_env(Path("widget.test_data.json")) is None


class TestEnvAllowed:
    def test_no_env_requested_allows_everything(self) -> None:
        assert env_allowed(Path("grants.prod.sql"), None) is True
        assert env_allowed(Path("grants.sql"), None) is True

    def test_untagged_file_always_allowed(self) -> None:
        assert env_allowed(Path("grants.sql"), "prod") is True
        assert env_allowed(Path("grants.sql"), "staging") is True

    def test_matching_tag_allowed(self) -> None:
        assert env_allowed(Path("grants.prod.sql"), "prod") is True

    def test_mismatched_tag_disallowed(self) -> None:
        assert env_allowed(Path("grants.prod.sql"), "staging") is False
        assert env_allowed(Path("grants.prod.sql"), "local_test") is False

    def test_init_file_always_allowed(self) -> None:
        assert env_allowed(Path("user.init.sql"), "prod") is True
        assert env_allowed(Path("user.init.sql"), "staging") is True


class TestStripEnvSuffix:
    def test_untagged_file_unchanged(self) -> None:
        assert strip_env_suffix(Path("grants.sql")) == "grants"

    def test_tagged_file_matches_untagged_logical_name(self) -> None:
        assert strip_env_suffix(Path("grants.prod.sql")) == "grants"
        assert strip_env_suffix(Path("seed.local_test.sql")) == "seed"

    def test_init_file_keeps_init_in_the_stem(self) -> None:
        assert strip_env_suffix(Path("user.init.sql")) == "user.init"


class TestAlterFiles:
    def test_alter_is_reserved_and_never_an_env_tag(self) -> None:
        assert file_env(Path("customer.alter.sql")) is None
        assert env_allowed(Path("customer.alter.sql"), "prod") is True

    def test_alter_combines_with_an_env_tag(self) -> None:
        assert file_env(Path("customer.alter.prod.sql")) == "prod"
        assert file_env(Path("customer.alter.local_test.sql")) == "local_test"
        assert env_allowed(Path("customer.alter.prod.sql"), "staging") is False

    def test_is_alter_file(self) -> None:
        assert is_alter_file(Path("customer.alter.sql"))
        assert is_alter_file(Path("customer.alter.prod.sql"))
        assert not is_alter_file(Path("customer.sql"))
        assert not is_alter_file(Path("customer.prod.sql"))
        assert not is_alter_file(Path("alter.sql"))
        assert not is_alter_file(Path("customer.alter.test_data.json"))

    def test_strip_alter_suffix_gives_the_object_name(self) -> None:
        assert strip_alter_suffix(Path("customer.alter.sql")) == "customer"
        assert strip_alter_suffix(Path("customer.alter.prod.sql")) == "customer"
        assert strip_alter_suffix(Path("customer.prod.sql")) == "customer"
        assert strip_alter_suffix(Path("customer.sql")) == "customer"

    def test_strip_env_suffix_keeps_the_marker(self) -> None:
        assert strip_env_suffix(Path("customer.alter.prod.sql")) == "customer.alter"
