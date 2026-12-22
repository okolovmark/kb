import json
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from kb import scopes
from kb.cli import EXIT_NO_SCOPE, EXIT_SCOPE_CONFLICT, App, main
from kb.config import git_path, load, render_default

HAND_EDITED = """\
[general]
timezone = "Asia/Manila"   # my own comment

[scopes]                   # name = absolute path
acme-erp = "~/projects/acme-erp"
# old-thing = "~/projects/old"

[sources.odoo.acme]
enabled = false
scope = "acme-erp"
"""


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    (home / "projects" / "acme-erp" / "src").mkdir(parents=True)
    (home / "projects" / "shop").mkdir(parents=True)
    file = home / ".config" / "kb" / "config.toml"
    monkeypatch.setenv("KB_CONFIG", str(file))
    monkeypatch.chdir(home)
    return home, file


def run(home: Path, *args: str):
    return CliRunner().invoke(main, list(args), obj=App(home=home))


def test_add_inserts_one_line_and_keeps_the_rest(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "add", "shop", str(home / "projects" / "shop"))
    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"scope shop added: ~/projects/shop ({file})"
    after = file.read_text()
    assert after.replace('shop = "~/projects/shop"\n', "") == HAND_EDITED
    lines = after.splitlines()
    assert (
        lines.index('shop = "~/projects/shop"') == lines.index('# old-thing = "~/projects/old"') + 1
    )
    assert load(path=file, home=home).scopes["shop"] == (home / "projects" / "shop",)


def test_add_is_idempotent(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "add", "acme-erp", "~/projects/acme-erp")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "scope acme-erp already ~/projects/acme-erp"
    assert file.read_text() == HAND_EDITED


def test_add_relative_path_and_default_cwd(env: tuple[Path, Path], monkeypatch) -> None:
    home, file = env
    monkeypatch.chdir(home / "projects" / "shop")
    result = run(home, "--json", "scope", "add", "shop")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "action": "added",
        "name": "shop",
        "path": "~/projects/shop",
        "paths": ["~/projects/shop"],
        "file": str(file),
    }
    # a missing file starts from the default config, comments included
    text = file.read_text()
    assert text.startswith(render_default().splitlines()[0])
    assert tomllib.loads(text)["scopes"] == {"shop": "~/projects/shop"}


TWO_DIRS = HAND_EDITED.replace(
    'acme-erp = "~/projects/acme-erp"', 'acme-erp = ["~/projects/acme-erp", "~/projects/shop"]'
)


def test_add_on_an_existing_name_adds_another_directory(env: tuple[Path, Path]) -> None:
    """A checkout of the same project beside the first (the next version of its platform, say)
    joins the scope: NAME's line becomes an array, the first directory stays the primary."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "add", "acme-erp", "~/projects/shop")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        "scope acme-erp also covers ~/projects/shop "
        f"(2 directories, primary ~/projects/acme-erp) ({file})"
    )
    assert file.read_text() == TWO_DIRS
    cfg = load(path=file, home=home)
    assert cfg.scopes["acme-erp"] == (home / "projects" / "acme-erp", home / "projects" / "shop")
    # either directory again: nothing written
    for again in ("~/projects/acme-erp", "~/projects/shop"):
        same = run(home, "--json", "scope", "add", "acme-erp", again)
        assert same.exit_code == 0, same.output
        assert json.loads(same.output) == {
            "action": "exists",
            "name": "acme-erp",
            "path": again,
            "paths": ["~/projects/acme-erp", "~/projects/shop"],
            "file": str(file),
        }
    assert file.read_text() == TWO_DIRS


def test_add_force_makes_path_the_one_directory(env: tuple[Path, Path]) -> None:
    """--force keeps its meaning: NAME is PATH alone afterwards, written as a string again."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    forced = run(home, "scope", "add", "acme-erp", "~/projects/shop", "--force")
    assert forced.exit_code == 0, forced.output
    assert forced.output.strip() == "scope acme-erp now points at ~/projects/shop"
    assert file.read_text() == HAND_EDITED.replace("~/projects/acme-erp", "~/projects/shop")
    file.write_text(TWO_DIRS)
    forced = run(home, "--json", "scope", "add", "acme-erp", "~/projects/shop", "--force")
    assert forced.exit_code == 0, forced.output
    assert json.loads(forced.output)["paths"] == ["~/projects/shop"]
    assert file.read_text() == HAND_EDITED.replace("~/projects/acme-erp", "~/projects/shop")
    again = run(home, "scope", "add", "acme-erp", "~/projects/shop", "--force")
    assert again.output.strip() == "scope acme-erp already ~/projects/shop"


def test_add_primary_puts_path_first(env: tuple[Path, Path]) -> None:
    """--primary: a new directory goes first, and one the scope has already moves there; the
    primary is the directory read where the scope needs one path."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    first = run(home, "scope", "add", "acme-erp", "~/projects/shop", "--primary")
    assert first.exit_code == 0, first.output
    assert first.output.strip() == (
        f"scope acme-erp also covers ~/projects/shop (2 directories, primary ~/projects/shop) "
        f"({file})"
    )
    swapped = HAND_EDITED.replace(
        'acme-erp = "~/projects/acme-erp"',
        'acme-erp = ["~/projects/shop", "~/projects/acme-erp"]',
    )
    assert file.read_text() == swapped
    back = run(home, "--json", "scope", "add", "acme-erp", "~/projects/acme-erp", "--primary")
    assert back.exit_code == 0, back.output
    assert json.loads(back.output)["action"] == "primary"
    assert file.read_text() == TWO_DIRS
    assert run(home, "scope", "add", "acme-erp", "~/projects/shop", "--primary").output.strip() == (
        "scope acme-erp's primary directory is now ~/projects/shop "
        "(2 directories, primary ~/projects/shop)"
    )
    same = run(home, "--json", "scope", "add", "acme-erp", "~/projects/shop", "--primary")
    assert json.loads(same.output)["action"] == "exists"
    assert file.read_text() == swapped


def test_add_keeps_how_the_other_directories_are_written(env: tuple[Path, Path]) -> None:
    """An array written over several lines, absolute paths and comments in it: NAME's whole
    entry is rewritten, each directory as it was written, and nothing after it."""
    home, file = env
    file.parent.mkdir(parents=True)
    acme = home / "projects" / "acme-erp"
    file.write_text(
        "[scopes]\n"
        "acme-erp = [  # two checkouts\n"
        f'  "{acme}",\n'
        '  "~/projects/acme-erp/src",   # [sic]\n'
        "]\n"
        'other = "/srv/other"\n'
        "\n[index]\nbudget_lines = 50\n"
    )
    result = run(home, "scope", "add", "acme-erp", "~/projects/shop")
    assert result.exit_code == 0, result.output
    assert file.read_text() == (
        "[scopes]\n"
        f'acme-erp = ["{acme}", "~/projects/acme-erp/src", "~/projects/shop"]\n'
        'other = "/srv/other"\n'
        "\n[index]\nbudget_lines = 50\n"
    )


def test_add_never_takes_a_path_from_another_scope(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(TWO_DIRS)
    for taken in ("~/projects/acme-erp", "~/projects/shop"):  # the primary, and another one
        for extra in ([], ["--force"], ["--primary"]):
            result = run(home, "scope", "add", "erp2", taken, *extra)
            assert result.exit_code == EXIT_SCOPE_CONFLICT
            assert (
                f"{taken} is already the scope 'acme-erp'; a directory belongs to one scope"
                in result.output
            )
    assert file.read_text() == TWO_DIRS


@pytest.mark.parametrize("name", ["global", "personal", "all", "my scope", "a.b"])
def test_add_refuses_reserved_and_bad_names(env: tuple[Path, Path], name: str) -> None:
    home, file = env
    result = run(home, "scope", "add", name, "~/projects/shop")
    assert result.exit_code == 2
    assert not file.exists()


def test_add_creates_the_table_when_absent(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text("[server]\nport = 4242")
    assert run(home, "scope", "add", "shop", "~/projects/shop").exit_code == 0
    assert file.read_text() == '[server]\nport = 4242\n\n[scopes]\nshop = "~/projects/shop"\n'


def test_which_finds_the_longest_match(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text('[scopes]\nprojects = "~/projects"\nacme-erp = "~/projects/acme-erp"\n')
    assert run(home, "scope", "which", "~/projects/acme-erp/src").output.strip() == "acme-erp"
    assert run(home, "scope", "which", "~/projects/shop").output.strip() == "projects"
    none = run(home, "--json", "scope", "which", str(home))
    assert none.exit_code == EXIT_NO_SCOPE
    assert json.loads(none.output) == {"scope": None, "path": "~"}


def test_which_finds_every_directory_of_a_scope(env: tuple[Path, Path]) -> None:
    """Each directory of a scope resolves to it; a scope nested inside one of them still wins
    there, since the longest directory wins whichever scope it belongs to."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(
        '[scopes]\nacme-erp = ["~/projects/acme-erp", "~/projects/shop"]\n'
        'tools = "~/projects/shop/tools"\n'
    )
    for path, scope in [
        ("~/projects/acme-erp/src", "acme-erp"),
        ("~/projects/shop", "acme-erp"),
        ("~/projects/shop/deep/er", "acme-erp"),
        ("~/projects/shop/tools/x", "tools"),
    ]:
        assert run(home, "scope", "which", path).output.strip() == scope, path
    assert run(home, "scope", "which", "~/projects").exit_code == EXIT_NO_SCOPE


def test_which_defaults_to_the_cwd(env: tuple[Path, Path], monkeypatch) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    monkeypatch.chdir(home / "projects" / "acme-erp" / "src")
    result = run(home, "scope", "which")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "acme-erp"


def test_list_marks_missing_paths(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text('[scopes]\nacme-erp = "~/projects/acme-erp"\ngone = "~/projects/gone"\n')
    result = run(home, "scope", "list")
    assert result.exit_code == 0, result.output
    # no server here: which scopes are private is the database's, and unknown without it
    assert result.output.splitlines() == [
        "acme-erp  ~/projects/acme-erp",
        "gone      ~/projects/gone  (missing)",
        "which are private is unknown: no kb server configured: run kb-setup --host HOST "
        "--user HANDLE",
    ]
    rows = json.loads(run(home, "--json", "scope", "list").output)["scopes"]
    assert rows == [
        {
            "name": "acme-erp",
            "path": "~/projects/acme-erp",
            "exists": True,
            "dirs": [{"path": "~/projects/acme-erp", "exists": True}],
            "private": None,
        },
        {
            "name": "gone",
            "path": "~/projects/gone",
            "exists": False,
            "dirs": [{"path": "~/projects/gone", "exists": False}],
            "private": None,
        },
    ]


def test_list_shows_every_directory_of_a_scope(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(
        '[scopes]\nacme-erp = ["~/projects/acme-erp", "~/projects/gone", "~/projects/shop"]\n'
        'x = "~/projects/x"\n'
    )
    result = run(home, "scope", "list")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[:4] == [
        "acme-erp  ~/projects/acme-erp  (primary)",
        "          ~/projects/gone  (missing)",
        "          ~/projects/shop",
        "x         ~/projects/x  (missing)",
    ]
    row = json.loads(run(home, "--json", "scope", "list").output)["scopes"][0]
    assert row == {
        "name": "acme-erp",
        "path": "~/projects/acme-erp",
        "exists": True,
        "dirs": [
            {"path": "~/projects/acme-erp", "exists": True},
            {"path": "~/projects/gone", "exists": False},
            {"path": "~/projects/shop", "exists": True},
        ],
        "private": None,
    }


def test_remove_takes_one_directory_out(env: tuple[Path, Path]) -> None:
    """The scope keeps its other directories; one left is written as a string again."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(TWO_DIRS)
    result = run(home, "scope", "remove", "acme-erp", "~/projects/shop")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        "scope acme-erp no longer covers ~/projects/shop (1 directory: ~/projects/acme-erp)"
    )
    assert file.read_text() == HAND_EDITED
    again = run(home, "--json", "scope", "remove", "acme-erp", "~/projects/shop")
    assert again.exit_code == 0, again.output
    assert json.loads(again.output) == {
        "action": "absent",
        "name": "acme-erp",
        "path": "~/projects/shop",
        "paths": ["~/projects/acme-erp"],
        "file": str(file),
    }
    assert file.read_text() == HAND_EDITED


def test_remove_the_primary_makes_the_next_one_primary(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(
        '[scopes]\nacme-erp = ["~/projects/acme-erp", "~/projects/shop", "/srv/acme"]\n'
    )
    removed = run(home, "--json", "scope", "remove", "acme-erp", "~/projects/acme-erp")
    assert removed.exit_code == 0, removed.output
    assert json.loads(removed.output)["paths"] == ["~/projects/shop", "/srv/acme"]
    assert file.read_text() == '[scopes]\nacme-erp = ["~/projects/shop", "/srv/acme"]\n'
    assert load(path=file, home=home).scopes["acme-erp"] == (
        home / "projects" / "shop",
        Path("/srv/acme"),
    )


def test_remove_a_directory_that_is_gone(env: tuple[Path, Path], monkeypatch) -> None:
    """A checkout deleted from disk is still taken out, by a relative path too."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text('[scopes]\nacme-erp = ["~/projects/acme-erp", "~/projects/gone"]\n')
    monkeypatch.chdir(home / "projects")
    result = run(home, "scope", "remove", "acme-erp", "gone")
    assert result.exit_code == 0, result.output
    assert file.read_text() == '[scopes]\nacme-erp = "~/projects/acme-erp"\n'


def test_remove_refuses_the_only_directory_and_an_unknown_scope(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    only = run(home, "scope", "remove", "acme-erp", "~/projects/acme-erp")
    assert only.exit_code == EXIT_SCOPE_CONFLICT
    assert (
        "~/projects/acme-erp is the only directory of scope 'acme-erp', and a scope keeps one"
        in only.output
    )
    unknown = run(home, "scope", "remove", "shop", "~/projects/shop")
    assert unknown.exit_code == 2
    assert "scope 'shop' is not in [scopes]" in unknown.output
    assert run(home, "scope", "remove", "acme-erp").exit_code == 2  # PATH is required
    assert file.read_text() == HAND_EDITED


def test_remove_rewrites_an_array_over_several_lines(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    text = (
        "[scopes]   # mine\n"
        "acme-erp = [\n"
        '  "~/projects/acme-erp",\n'
        "  # the next one\n"
        '  "~/projects/shop",\n'
        "]\n"
        "# after\n"
        "\n[index]\nbudget_lines = 50\n"
    )
    file.write_text(text)
    result = run(home, "scope", "remove", "acme-erp", "~/projects/shop")
    assert result.exit_code == 0, result.output
    assert file.read_text() == (
        '[scopes]   # mine\nacme-erp = "~/projects/acme-erp"\n# after\n'
        "\n[index]\nbudget_lines = 50\n"
    )


def test_adr_and_glossary_take_a_scope_with_several_directories(env: tuple[Path, Path]) -> None:
    """The git source a scope gets reads its primary directory: no path is written for it."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(TWO_DIRS)
    assert run(home, "scope", "adr", "acme-erp", "ACME", "--git").exit_code == 0
    assert run(home, "scope", "glossary", "acme-erp", "--file", "docs/terms.md").exit_code == 0
    assert file.read_text() == TWO_DIRS + (
        '\n[sources.git.acme-erp]\nenabled = true\nscope = "acme-erp"\nprefix = "ACME"\n'
        'glossary = "docs/terms.md"\n'
    )
    cfg = load(path=file, home=home)
    assert git_path(cfg, cfg.sources.git["acme-erp"]) == home / "projects" / "acme-erp"


def test_add_private_without_a_server_writes_nothing(env: tuple[Path, Path]) -> None:
    """--private marks the scope in the database first: with no server nothing is registered,
    so no scope ever exists unhidden."""
    home, file = env
    result = run(home, "scope", "add", "shop", "~/projects/shop", "--private")
    assert result.exit_code == 1, result.output
    assert "no kb server configured" in result.output
    assert not file.exists()


def test_list_without_scopes(env: tuple[Path, Path]) -> None:
    home, _ = env
    assert run(home, "scope", "list").output.strip() == (
        "no scopes configured: kb scope add NAME PATH"
    )


def test_scope_of_matches_kb_cwd_resolution(tmp_path: Path) -> None:
    root = tmp_path / "a"
    (root / "b" / "c").mkdir(parents=True)
    (tmp_path / "next" / "b").mkdir(parents=True)
    table = {"outer": (root, tmp_path / "next"), "inner": (root / "b",)}
    assert scopes.scope_of(table, root / "b" / "c") == "inner"
    assert scopes.scope_of(table, root) == "outer"
    assert scopes.scope_of(table, tmp_path / "next" / "b") == "outer"
    assert scopes.scope_of(table, tmp_path) is None


def test_adr_kb_mode_adds_one_line_and_is_idempotent(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "adr", "acme-erp", "ACME")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"scope acme-erp keys its decision records in kb as ACME-ADR-<n> ({file})"
    )
    after = file.read_text()
    assert after == HAND_EDITED + '\n[adr.prefixes]\nacme-erp = "ACME"\n'
    assert load(path=file, home=home).adr.prefixes == {"acme-erp": "ACME"}
    again = run(home, "--json", "scope", "adr", "acme-erp", "ACME")
    assert again.exit_code == 0, again.output
    assert json.loads(again.output) == {
        "action": "exists",
        "name": "acme-erp",
        "prefix": "ACME",
        "mode": "kb",
        "file": str(file),
    }
    assert file.read_text() == after


def test_adr_kb_mode_writes_into_an_existing_table(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED + '\n[adr.prefixes]   # mine\npersonal = "ME"\n\n[index]\n')
    result = run(home, "scope", "adr", "acme-erp", "ACME")
    assert result.exit_code == 0, result.output
    assert file.read_text() == (
        HAND_EDITED + '\n[adr.prefixes]   # mine\npersonal = "ME"\nacme-erp = "ACME"\n\n[index]\n'
    )


def test_adr_git_mode_adds_a_source_reading_the_scope_s_checkout(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "adr", "acme-erp", "ACME", "--git")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"scope acme-erp keys its decision records from git as ACME-ADR-<n> ({file})"
    )
    assert file.read_text() == HAND_EDITED + (
        '\n[sources.git.acme-erp]\nenabled = true\nscope = "acme-erp"\nprefix = "ACME"\n'
    )
    cfg = load(path=file, home=home)
    source = cfg.sources.git["acme-erp"]
    assert (source.enabled, source.scope, source.prefix) == (True, "acme-erp", "ACME")
    again = run(home, "scope", "adr", "acme-erp", "ACME", "--git")
    assert again.exit_code == 0, again.output
    assert (
        again.output.strip()
        == "scope acme-erp already keys its decision records from git as ACME-ADR-<n>"
    )


def test_adr_git_mode_enables_a_disabled_table_and_keeps_its_path(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    text = HAND_EDITED + '\n[sources.git.acme-erp]\nenabled = false\npath = "~/projects/acme-erp"\n'
    file.write_text(text)
    result = run(home, "--json", "scope", "adr", "acme-erp", "ACME", "--git")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["action"] == "added"
    assert file.read_text() == HAND_EDITED + (
        '\n[sources.git.acme-erp]\nenabled = true\npath = "~/projects/acme-erp"\n'
        'scope = "acme-erp"\nprefix = "ACME"\n'
    )


def test_adr_refuses_another_prefix_unless_forced(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED + '\n[adr.prefixes]\nacme-erp = "ACME"\n')
    before = file.read_text()
    refused = run(home, "scope", "adr", "acme-erp", "ERP")
    assert refused.exit_code == EXIT_SCOPE_CONFLICT
    assert "already has the prefix 'ACME'; --force rewrites it to 'ERP'" in refused.output
    assert file.read_text() == before
    forced = run(home, "scope", "adr", "acme-erp", "ERP", "--force")
    assert forced.exit_code == 0, forced.output
    assert (
        forced.output.strip() == "scope acme-erp now keys its decision records in kb as ERP-ADR-<n>"
    )
    assert file.read_text() == before.replace('"ACME"', '"ERP"')


def test_adr_refuses_the_other_mode(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED + '\n[adr.prefixes]\nacme-erp = "ACME"\n')
    before = file.read_text()
    refused = run(home, "scope", "adr", "acme-erp", "ACME", "--git", "--force")
    assert refused.exit_code == EXIT_SCOPE_CONFLICT
    assert (
        "keeps its decision records in kb ([adr.prefixes]); change that by hand" in refused.output
    )
    assert file.read_text() == before


def test_adr_refuses_a_prefix_another_source_holds(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    text = (
        HAND_EDITED.replace("# old-thing", 'shop = "~/projects/shop"\n# old-thing')
        + '\n[adr.prefixes]\nshop = "ACME"\n'
    )
    file.write_text(text)
    refused = run(home, "scope", "adr", "acme-erp", "ACME", "--git")
    assert refused.exit_code == EXIT_SCOPE_CONFLICT
    assert f"{file} would not load with it, nothing written: " in refused.output
    assert "the prefix 'ACME' is already" in refused.output
    assert file.read_text() == text
    assert not file.with_name(f"{file.name}.new").exists()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("acme-erp", "acme"), "upper case letters and digits, a letter first"),
        (("acme-erp", "1A"), "upper case letters and digits, a letter first"),
        (("shop", "SHOP"), "scope 'shop' is not in [scopes]: kb scope add shop PATH first"),
    ],
)
def test_adr_refuses_a_bad_prefix_or_an_unknown_scope(
    env: tuple[Path, Path], args: tuple[str, str], message: str
) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "adr", *args)
    assert result.exit_code == 2
    assert message in result.output
    assert file.read_text() == HAND_EDITED


GLOSSARY_TABLE = (
    '\n[sources.git.acme-erp]\nenabled = true\nscope = "acme-erp"\nglossary = "CONTEXT.md"\n'
)


def test_glossary_adds_a_git_source_and_is_idempotent(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "glossary", "acme-erp")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"scope acme-erp reads its glossary from git: CONTEXT.md ({file})"
    )
    assert file.read_text() == HAND_EDITED + GLOSSARY_TABLE
    source = load(path=file, home=home).sources.git["acme-erp"]
    assert (source.enabled, source.scope, source.prefix, source.glossary) == (
        True,
        "acme-erp",
        "",
        "CONTEXT.md",
    )
    again = run(home, "--json", "scope", "glossary", "acme-erp")
    assert again.exit_code == 0, again.output
    assert json.loads(again.output) == {
        "action": "exists",
        "name": "acme-erp",
        "glossary": "CONTEXT.md",
        "file": str(file),
    }
    assert file.read_text() == HAND_EDITED + GLOSSARY_TABLE


def test_glossary_keeps_the_prefix_and_path_of_a_source(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    table = (
        '\n[sources.git.acme-erp]\nenabled = true\npath = "~/projects/acme-erp"\n'
        'scope = "acme-erp"\nprefix = "ACME"\n'
    )
    file.write_text(HAND_EDITED + table)
    # a source of old, with a prefix only, reads CONTEXT.md already
    same = run(home, "scope", "glossary", "acme-erp")
    assert same.exit_code == 0, same.output
    assert same.output.strip() == "scope acme-erp already reads its glossary from git: CONTEXT.md"
    assert file.read_text() == HAND_EDITED + table
    moved = run(home, "scope", "glossary", "acme-erp", "--file", "docs/glossary.md")
    assert moved.exit_code == 0, moved.output
    assert moved.output.strip() == (
        "scope acme-erp now reads its glossary from git: docs/glossary.md"
    )
    assert file.read_text() == HAND_EDITED + table + 'glossary = "docs/glossary.md"\n'
    source = load(path=file, home=home).sources.git["acme-erp"]
    assert (source.prefix, source.glossary) == ("ACME", "docs/glossary.md")


def test_adr_next_to_a_glossary_only_source(env: tuple[Path, Path]) -> None:
    """A glossary-only table holds no prefix: kb mode takes one beside it, git mode adds one
    to it."""
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED + GLOSSARY_TABLE)
    kb_mode = run(home, "scope", "adr", "acme-erp", "ACME")
    assert kb_mode.exit_code == 0, kb_mode.output
    assert (
        file.read_text() == HAND_EDITED + GLOSSARY_TABLE + '\n[adr.prefixes]\nacme-erp = "ACME"\n'
    )
    file.write_text(HAND_EDITED + GLOSSARY_TABLE)
    git_mode = run(home, "--json", "scope", "adr", "acme-erp", "ACME", "--git")
    assert git_mode.exit_code == 0, git_mode.output
    assert json.loads(git_mode.output)["action"] == "added"
    assert file.read_text() == HAND_EDITED + GLOSSARY_TABLE + 'prefix = "ACME"\n'
    source = load(path=file, home=home).sources.git["acme-erp"]
    assert (source.prefix, source.glossary) == ("ACME", "CONTEXT.md")


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [
        (("shop",), 2, "scope 'shop' is not in [scopes]: kb scope add shop PATH first"),
        (("acme-erp", "--file", "../CONTEXT.md"), 2, "the file's path inside the repository"),
        (("acme-erp", "--file", ""), 2, "the file's path inside the repository"),
    ],
)
def test_glossary_refuses_an_unknown_scope_or_a_path_outside(
    env: tuple[Path, Path], args: tuple[str, ...], code: int, message: str
) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    file.write_text(HAND_EDITED)
    result = run(home, "scope", "glossary", *args)
    assert result.exit_code == code
    assert message in result.output
    assert file.read_text() == HAND_EDITED


def test_glossary_refuses_a_scope_another_source_reads(env: tuple[Path, Path]) -> None:
    home, file = env
    file.parent.mkdir(parents=True)
    text = HAND_EDITED + '\n[sources.git.erp]\nenabled = true\nscope = "acme-erp"\n'
    file.write_text(text)
    refused = run(home, "scope", "glossary", "acme-erp")
    assert refused.exit_code == EXIT_SCOPE_CONFLICT
    assert "would not load with it, nothing written" in refused.output
    assert "one enabled source per scope" in refused.output
    assert file.read_text() == text
