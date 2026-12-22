import json
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from kb.cli import main
from kb.config import ConfigError, dump_toml, git_path, load, primary_dir, render_default


def test_defaults_when_file_is_absent(tmp_path: Path) -> None:
    cfg = load(path=tmp_path / "missing.toml", home=tmp_path)
    assert cfg.general.timezone == "Asia/Manila"
    assert not hasattr(cfg.general, "language")
    assert cfg.server.host == ""
    assert cfg.server.port == 5432
    assert cfg.server.user == ""
    assert cfg.server.password_file == tmp_path / ".config" / "kb" / "pg-auth"
    assert cfg.server.sslmode == "verify-full"
    assert cfg.server.sslrootcert == tmp_path / ".config" / "kb" / "server.crt"
    assert cfg.server.connect_timeout == 5
    assert cfg.scopes == {}
    assert list(cfg.sources.odoo) == ["default"]
    odoo = cfg.sources.odoo["default"]
    assert odoo.enabled is False
    assert odoo.url == ""
    assert odoo.database == ""
    assert odoo.username == ""
    assert odoo.assignee_login == ""
    assert odoo.password_file == tmp_path / ".config" / "kb" / "odoo-auth"
    assert odoo.project_id == 0
    assert odoo.scope == ""
    assert odoo.timeout == 10
    assert cfg.sources.enabled_odoo() == {}
    assert cfg.index.budget_lines == 200
    assert cfg.calendar.country == "PH"
    assert cfg.calendar.extra_days_off == ()
    assert (cfg.escalation.hard.whisper, cfg.escalation.hard.normal, cfg.escalation.hard.loud) == (
        14,
        7,
        2,
    )
    assert (cfg.escalation.age.whisper, cfg.escalation.age.normal, cfg.escalation.age.loud) == (
        5,
        10,
        15,
    )
    assert cfg.escalation.window.skips_to_backlog == 2
    assert cfg.backup.dir == tmp_path / "kb-backups"
    assert list(cfg.sources.git) == ["default"]
    assert cfg.sources.git["default"].enabled is False
    assert cfg.sources.enabled_git() == {}
    assert cfg.adr.prefixes == {}


def test_render_default_parses_and_equals_defaults(tmp_path: Path) -> None:
    data = tomllib.loads(render_default())
    assert data["server"]["port"] == 5432
    assert data["scopes"] == {}
    file = tmp_path / "config.toml"
    file.write_text(render_default())
    assert load(path=file, home=tmp_path) == load(path=tmp_path / "none", home=tmp_path)


def test_the_docs_carry_the_default_config_verbatim() -> None:
    """docs/configuration.md quotes the default file, so a new key cannot go undocumented."""
    doc = (Path(__file__).parent.parent / "docs" / "configuration.md").read_text()
    assert f"```toml\n{render_default()}```" in doc


def test_override_file_and_tilde_expansion(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text(
        '[server]\nhost = "kb.example.invalid"\nuser = "mark"\npassword_file = "~/kb-auth"\n'
        '[scopes]\nproject-16 = "~/projects/project-16"\nabs = "/srv/x"\n'
        '[calendar]\nextra_days_off = ["2026-12-24"]\n'
        '[sources.odoo.work]\nenabled = true\nscope = "project-16"\n'
        '[sources.odoo.side]\nurl = "https://odoo.example.org"\n'
        'password_file = "~/.config/kb/odoo-auth-side"\n'
    )
    cfg = load(path=file, home=tmp_path)
    assert (cfg.server.host, cfg.server.user, cfg.server.port) == (
        "kb.example.invalid",
        "mark",
        5432,
    )
    assert cfg.server.password_file == tmp_path / "kb-auth"
    assert cfg.scopes == {
        "project-16": (tmp_path / "projects" / "project-16",),
        "abs": (Path("/srv/x"),),
    }
    assert cfg.calendar.extra_days_off == ("2026-12-24",)
    # the user's sources replace the default placeholder; each takes the keys it omits from it
    assert list(cfg.sources.odoo) == ["work", "side"]
    work, side = cfg.sources.odoo["work"], cfg.sources.odoo["side"]
    assert (work.enabled, work.scope, work.timeout) == (True, "project-16", 10)
    assert work.password_file == tmp_path / ".config" / "kb" / "odoo-auth"
    assert (side.enabled, side.url, side.scope) == (False, "https://odoo.example.org", "")
    assert side.password_file == tmp_path / ".config" / "kb" / "odoo-auth-side"
    assert list(cfg.sources.enabled_odoo()) == ["work"]


def test_a_flat_odoo_table_still_loads_as_the_source_default(tmp_path: Path) -> None:
    """The one [sources.odoo] of the configs before named sources keeps working unchanged."""
    file = tmp_path / "config.toml"
    file.write_text(
        '[scopes]\nproj = "/srv/proj"\n'
        '[sources.odoo]\nenabled = true\nurl = "https://odoo.example.com"\nscope = "proj"\n'
    )
    cfg = load(path=file, home=tmp_path)
    assert list(cfg.sources.odoo) == ["default"]
    legacy = cfg.sources.odoo["default"]
    assert (legacy.enabled, legacy.url, legacy.scope) == (True, "https://odoo.example.com", "proj")
    assert legacy.password_file == tmp_path / ".config" / "kb" / "odoo-auth"
    # the same source written in the named form loads the same
    file.write_text(
        '[scopes]\nproj = "/srv/proj"\n'
        '[sources.odoo.default]\nenabled = true\nurl = "https://odoo.example.com"\n'
        'scope = "proj"\n'
    )
    assert load(path=file, home=tmp_path) == cfg


def test_odoo_scope_must_be_global_or_a_configured_scope(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    for odoo in ("[sources.odoo]\nenabled = true\n", "[sources.odoo.work]\nenabled = true\n"):
        file.write_text('[scopes]\nproj = "/srv/proj"\n' + odoo + 'scope = "proj"\n')
        assert next(iter(load(path=file, home=tmp_path).sources.odoo.values())).scope == "proj"
        file.write_text(odoo + 'scope = "global"\n')
        assert next(iter(load(path=file, home=tmp_path).sources.odoo.values())).scope == "global"
        file.write_text(odoo + 'scope = "personal"\n')
        with pytest.raises(ConfigError, match="none configured"):
            load(path=file, home=tmp_path)
        file.write_text(odoo)
        with pytest.raises(ConfigError, match=r"scope is not set"):
            load(path=file, home=tmp_path)
    file.write_text('[sources.odoo]\nenabled = true\nscope = "personal"\n')
    with pytest.raises(ConfigError, match=r"^sources\.odoo\.scope: 'personal' is not global"):
        load(path=file, home=tmp_path)
    file.write_text('[sources.odoo.work]\nenabled = true\nscope = "personal"\n')
    with pytest.raises(ConfigError, match=r"^sources\.odoo\.work\.scope: 'personal' is not"):
        load(path=file, home=tmp_path)
    # a stale scope in a disabled section must not break every other command
    file.write_text('[sources.odoo]\nenabled = false\nscope = "gone-project"\n')
    assert load(path=file, home=tmp_path).sources.odoo["default"].scope == "gone-project"
    file.write_text('[sources.odoo.old]\nscope = "gone-project"\n')
    assert load(path=file, home=tmp_path).sources.odoo["old"].scope == "gone-project"


def test_two_enabled_odoo_sources_cannot_share_a_scope(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    scopes = '[scopes]\nproj = "/srv/proj"\nshop = "/srv/shop"\n'
    two = (
        '[sources.odoo.a]\nenabled = true\nscope = "proj"\n'
        '[sources.odoo.b]\nenabled = true\nscope = "{b}"\n'
    )
    file.write_text(scopes + two.format(b="proj"))
    with pytest.raises(
        ConfigError,
        match=r"^sources\.odoo\.b\.scope: 'proj' is already the scope of sources\.odoo\.a; ",
    ):
        load(path=file, home=tmp_path)
    file.write_text(scopes + two.format(b="shop"))
    cfg = load(path=file, home=tmp_path)
    assert {name: s.scope for name, s in cfg.sources.enabled_odoo().items()} == {
        "a": "proj",
        "b": "shop",
    }
    # a disabled source may keep a scope an enabled one has
    file.write_text(scopes + two.format(b="proj").replace("enabled = true", "enabled = false", 1))
    assert list(load(path=file, home=tmp_path).sources.enabled_odoo()) == ["b"]


def test_a_git_source_reads_its_scope_s_checkout_under_a_prefix_of_its_own(
    tmp_path: Path,
) -> None:
    file = tmp_path / "config.toml"
    scopes = '[scopes]\nproj = "/srv/proj"\nshop = "/srv/shop"\n'
    file.write_text(scopes + '[sources.git.kb]\nenabled = true\nscope = "proj"\nprefix = "KB"\n')
    cfg = load(path=file, home=tmp_path)
    source = cfg.sources.git["kb"]
    assert (source.scope, source.prefix) == ("proj", "KB")
    assert git_path(cfg, source) == Path("/srv/proj")  # no path: the scope's
    file.write_text(
        scopes + '[sources.git.kb]\nenabled = true\nscope = "global"\nprefix = "KB"\n'
        'path = "~/src/kb"\n'
    )
    cfg = load(path=file, home=tmp_path)
    assert git_path(cfg, cfg.sources.git["kb"]) == tmp_path / "src" / "kb"
    again = tmp_path / "again.toml"
    again.write_text(dump_toml(cfg))
    assert load(path=again, home=tmp_path) == cfg


def test_a_git_source_reads_decision_records_a_glossary_or_both(tmp_path: Path) -> None:
    """An enabled git source reads docs/adr with a prefix, a glossary (CONTEXT.md unless it
    names another, none with an empty one), or both; a prefix-only config of old reads both."""
    file = tmp_path / "config.toml"
    scopes = '[scopes]\nproj = "/srv/proj"\n'
    head = '[sources.git.kb]\nenabled = true\nscope = "proj"\n'
    for extra, prefix, glossary in (
        ("", "", "CONTEXT.md"),  # glossary only: no prefix
        ('prefix = "KB"\n', "KB", "CONTEXT.md"),  # a config of old: now reads CONTEXT.md too
        ('prefix = "KB"\nglossary = ""\n', "KB", ""),  # decision records only
        ('glossary = "docs/glossary.md"\n', "", "docs/glossary.md"),
    ):
        file.write_text(scopes + head + extra)
        source = load(path=file, home=tmp_path).sources.git["kb"]
        assert (source.prefix, source.glossary) == (prefix, glossary)
    # two glossary-only sources claim no prefix, but one scope still has one source
    file.write_text(
        scopes
        + 'shop = "/srv/shop"\n'
        + head
        + head.replace("kb]", "shop]").replace('"proj"', '"shop"')
    )
    assert list(load(path=file, home=tmp_path).sources.enabled_git()) == ["kb", "shop"]


@pytest.mark.parametrize(
    ("tables", "message"),
    [
        (
            '[sources.git.kb]\nenabled = true\nscope = "gone"\nprefix = "KB"\n',
            r"^sources\.git\.kb\.scope: 'gone' is not global, personal or a \[scopes\] name",
        ),
        (
            '[sources.git.kb]\nenabled = true\nscope = "global"\nprefix = "KB"\n',
            r"^sources\.git\.kb\.path is not set and global has no \[scopes\] path",
        ),
        (
            '[sources.git.kb]\nenabled = true\nscope = "proj"\nprefix = "kb"\n',
            r"^sources\.git\.kb\.prefix: 'kb' is not a key prefix",
        ),
        (
            '[sources.git.kb]\nenabled = true\nscope = "proj"\nglossary = ""\n',
            r"^sources\.git\.kb reads nothing: a prefix reads docs/adr, a glossary its glossary",
        ),
        (
            '[sources.git.kb]\nenabled = true\nscope = "proj"\nglossary = "../CONTEXT.md"\n',
            r"^sources\.git\.kb\.glossary: '\.\./CONTEXT\.md' is not a file of the repository",
        ),
        (
            '[sources.git.kb]\nenabled = true\nscope = "proj"\nglossary = "/CONTEXT.md"\n',
            r"^sources\.git\.kb\.glossary: '/CONTEXT\.md' is not a file of the repository",
        ),
        (
            '[sources.git.a]\nenabled = true\nscope = "proj"\nprefix = "A"\n'
            '[sources.git.b]\nenabled = true\nscope = "proj"\nprefix = "B"\n',
            r"^sources\.git\.b\.scope: 'proj' is already the scope of sources\.git\.a",
        ),
        (
            '[sources.git.kb]\nenabled = true\nscope = "proj"\nprefix = "KB"\n'
            '[adr.prefixes]\npersonal = "KB"\n',
            r"^adr\.prefixes\.personal: the prefix 'KB' is already sources\.git\.kb\.prefix's",
        ),
        ('[adr.prefixes]\ngone = "GN"\n', r"^adr\.prefixes\.gone: 'gone' is not global"),
        ('[adr.prefixes]\nproj = "P-1"\n', r"^adr\.prefixes\.proj: 'P-1' is not a key prefix"),
        ("[sources.git]\nenabled = true\n", r"^sources\.git: the key 'enabled' belongs in"),
        ('[sources.git.kb]\nbranch = "main"\n', "unknown key: sources.git.kb.branch"),
    ],
)
def test_decision_record_sources_and_prefixes_are_checked(
    tmp_path: Path, tables: str, message: str
) -> None:
    file = tmp_path / "config.toml"
    file.write_text('[scopes]\nproj = "/srv/proj"\n' + tables)
    with pytest.raises(ConfigError, match=message):
        load(path=file, home=tmp_path)


def test_kb_mode_prefixes_name_scopes(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text('[scopes]\nproj = "/srv/proj"\n[adr.prefixes]\nproj = "PRJ"\nglobal = "GLB"\n')
    assert load(path=file, home=tmp_path).adr.prefixes == {"proj": "PRJ", "global": "GLB"}
    # a disabled git source is not checked, its prefix claims nothing
    file.write_text(
        '[sources.git.old]\nscope = "gone"\nprefix = "PRJ"\n[adr.prefixes]\npersonal = "PRJ"\n'
    )
    assert load(path=file, home=tmp_path).adr.prefixes == {"personal": "PRJ"}


def test_kb_config_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "elsewhere.toml"
    file.write_text("[server]\nport = 1\n")
    monkeypatch.setenv("KB_CONFIG", str(file))
    assert load(home=tmp_path).server.port == 1


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("[server]\nbolt = 1\n", "unknown key: server.bolt"),
        ("[nowhere]\nx = 1\n", "unknown key: nowhere"),
        ("[escalation.hardd]\nwhisper = 1\n", "unknown key: escalation.hardd"),
        ('[sources.odoo]\npassword = "x"\n', "unknown key: sources.odoo.password"),
        ('[sources.odoo.work]\npassword = "x"\n', "unknown key: sources.odoo.work.password"),
        ('[sources.odoo.work]\ntimeout = "10"\n', "sources.odoo.work.timeout: expected int"),
        ("[sources]\nodoo = 3\n", "sources.odoo: expected table, got int"),
        ("[sources.jira]\nenabled = true\n", "unknown key: sources.jira"),
        (
            "[sources.odoo]\nenabled = true\n[sources.odoo.work]\nenabled = true\n",
            "sources.odoo: the key 'enabled' sits beside the named source 'work'",
        ),
        ('[index]\nbudget_lines = "200"\n', "index.budget_lines: expected int, got str"),
        ('[server]\nport = "5432"\n', "server.port: expected int, got str"),
        ("[server]\nport = true\n", "server.port: expected int, got bool"),
        ("[server]\nport = 0\n", "server.port: 0 is not a port"),
        ('[server]\nuser = "Mark"\n', "server.user: 'Mark' is not a handle"),
        ('[server]\nsslmode = "on"\n', "server.sslmode: 'on' is not one of"),
        ('[calendar]\nextra_days_off = "2026-01-01"\n', "calendar.extra_days_off: expected array"),
        ("[scopes]\nfoo = 3\n", "scopes.foo: expected path string or array of path strings"),
        ("[scopes]\nfoo = []\n", "scopes.foo: an empty array names no directory"),
        ('[scopes]\nfoo = ["/a", 3]\n', r"scopes.foo\[1\]: expected path string, got int"),
        ("scopes = 3\n", "scopes: expected table, got int"),
    ],
)
def test_invalid_config_raises_naming_the_key(tmp_path: Path, content: str, message: str) -> None:
    file = tmp_path / "config.toml"
    file.write_text(content)
    with pytest.raises(ConfigError, match=message):
        load(path=file, home=tmp_path)


def test_a_scope_holds_one_directory_or_several(tmp_path: Path) -> None:
    """A string is one directory, as every config before several had it; an array is several,
    the first the primary. The two shapes of one directory load the same."""
    file = tmp_path / "config.toml"
    file.write_text(
        '[scopes]\none = "~/projects/one"\n'
        'both = ["~/projects/both-16", "/srv/both-20"]\n'
        '[sources.git.both]\nenabled = true\nscope = "both"\nprefix = "BOTH"\n'
    )
    cfg = load(path=file, home=tmp_path)
    assert cfg.scopes == {
        "one": (tmp_path / "projects" / "one",),
        "both": (tmp_path / "projects" / "both-16", Path("/srv/both-20")),
    }
    assert primary_dir(cfg, "both") == tmp_path / "projects" / "both-16"
    assert primary_dir(cfg, "one") == tmp_path / "projects" / "one"
    assert primary_dir(cfg, "global") is None
    # a git source without a path reads the scope's primary directory
    assert git_path(cfg, cfg.sources.git["both"]) == tmp_path / "projects" / "both-16"
    as_list = tmp_path / "list.toml"
    as_list.write_text(file.read_text().replace('"~/projects/one"', '["~/projects/one"]'))
    assert load(path=as_list, home=tmp_path) == cfg


def test_config_show_writes_each_scope_as_the_file_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One directory a string, several an array: an older reader of kb config show --json
    meets the shape it knows for every scope that has one directory."""
    file = tmp_path / "config.toml"
    file.write_text('[scopes]\none = "/srv/one"\nboth = ["/srv/both-16", "/srv/both-20"]\n')
    monkeypatch.setenv("KB_CONFIG", str(file))
    runner = CliRunner()
    shown = runner.invoke(main, ["config", "show"])
    assert shown.exit_code == 0, shown.output
    assert 'one = "/srv/one"\nboth = ["/srv/both-16", "/srv/both-20"]' in shown.output
    as_json = runner.invoke(main, ["--json", "config", "show"])
    assert json.loads(as_json.output)["scopes"] == {
        "one": "/srv/one",
        "both": ["/srv/both-16", "/srv/both-20"],
    }
    again = tmp_path / "again.toml"
    again.write_text(dump_toml(load(path=file, home=tmp_path)))
    assert load(path=again, home=tmp_path) == load(path=file, home=tmp_path)


def test_dump_toml_round_trips(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text('[scopes]\nkb = "~/projects/kb"\n"odoo.16" = "/srv/odoo-16"\n')
    cfg = load(path=file, home=tmp_path)
    text = dump_toml(cfg)
    data = tomllib.loads(text)
    assert data["scopes"]["kb"] == str(tmp_path / "projects" / "kb")
    assert data["scopes"]["odoo.16"] == "/srv/odoo-16"
    assert '"odoo.16" = ' in text
    assert data["server"]["password_file"] == str(tmp_path / ".config" / "kb" / "pg-auth")
    assert data["escalation"]["window"]["skips_to_backlog"] == 2
    assert "[scopes]" in text
    assert "[sources.odoo.default]" in text
    assert data["sources"]["odoo"]["default"]["enabled"] is False


def test_dump_toml_round_trips_named_odoo_sources(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text(
        '[scopes]\nproj = "/srv/proj"\nshop = "/srv/shop"\n'
        '[sources.odoo.work]\nenabled = true\nscope = "proj"\n'
        '[sources.odoo.shop-erp]\nenabled = true\nscope = "shop"\nproject_id = 4\n'
    )
    cfg = load(path=file, home=tmp_path)
    text = dump_toml(cfg)
    assert "[sources.odoo.work]" in text
    assert '[sources.odoo."shop-erp"]' in text
    assert "[sources.odoo]" not in text
    again = tmp_path / "again.toml"
    again.write_text(text)
    assert load(path=again, home=tmp_path) == cfg


def test_config_init_and_show(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "cfg" / "config.toml"
    monkeypatch.setenv("KB_CONFIG", str(file))
    runner = CliRunner()
    first = runner.invoke(main, ["config", "init"])
    assert first.exit_code == 0, first.output
    assert first.output.strip() == f"wrote {file}"
    assert file.read_text() == render_default()

    file.write_text("[server]\nport = 4242\n")
    second = runner.invoke(main, ["config", "init"])
    assert second.exit_code == 0, second.output
    assert "not overwritten" in second.output
    assert file.read_text() == "[server]\nport = 4242\n"

    shown = runner.invoke(main, ["config", "show"])
    assert shown.exit_code == 0, shown.output
    assert tomllib.loads(shown.output)["server"]["port"] == 4242

    as_json = runner.invoke(main, ["--json", "config", "show"])
    assert as_json.exit_code == 0, as_json.output
    assert '"port": 4242' in as_json.output
