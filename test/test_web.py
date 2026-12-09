import http.client
import json
import threading

import pytest
import yaml
from click.testing import CliRunner
from helpers import cache_files, make_mp3

from mixtapematrix import main
from mixtapematrix.config import ConfigFile
from mixtapematrix.service import MixtapeMatrix
from mixtapematrix.web import api
from mixtapematrix.web.library import LibraryIndex
from mixtapematrix.web.server import TOKEN_HEADER, BuilderServer


@pytest.fixture
def music(tmp_path):
    source = tmp_path / "music"
    make_mp3(source / "a" / "one.mp3", artist="Alpha", album="First")
    make_mp3(source / "a" / "two.mp3", artist="Alpha", album="Second")
    make_mp3(source / "b" / "three.mp3", artist="Beta", album="Third")
    make_mp3(source / "b" / "untagged.mp3")
    (tmp_path / "out").mkdir()
    return source


def draft(tmp_path, source, rules, **extra):
    matrix = {
        "source_path": str(source),
        "destination_path": str(tmp_path / "out"),
        "mp3_files": rules,
    }
    matrix.update(extra)
    return {"matrix": [matrix]}


def test_library_lists_tagged_tracks(tmp_path, music):
    result = api.library(LibraryIndex(), str(tmp_path / "matrix.yaml"), str(music))
    assert result["root"] == str(music)
    assert [t[:3] for t in result["tracks"]] == [
        ["a/one.mp3", "Alpha", "First"],
        ["a/two.mp3", "Alpha", "Second"],
        ["b/three.mp3", "Beta", "Third"],
    ]


def test_library_is_discovered_once_until_refreshed(tmp_path, music, read_counter):
    index = LibraryIndex()
    config = str(tmp_path / "matrix.yaml")
    index.get(str(music), config)
    first = len(read_counter)
    make_mp3(music / "new.mp3", artist="Gamma")
    assert len(index.get(str(music), config).tracks) == 3
    assert len(read_counter) == first
    assert len(index.get(str(music), config, refresh=True).tracks) == 4


def test_library_without_cache_writes_nothing(tmp_path, music):
    api.library(LibraryIndex(), str(tmp_path / "matrix.yaml"), str(music))
    assert not cache_files(tmp_path)


def test_library_shares_the_cli_tag_cache(tmp_path, music, read_counter):
    config = tmp_path / "matrix.yaml"
    data = draft(tmp_path, music, [{"artist": "Alpha"}])
    data["cache"] = {"ttl": "1d"}
    config.write_text(yaml.safe_dump(data))
    api.library(LibraryIndex(), str(config), str(music), data["cache"])
    assert cache_files(tmp_path)
    read_counter.clear()
    assert MixtapeMatrix(str(config)).list_tag("artist") == ["Alpha", "Beta"]
    assert read_counter == []


def test_library_rejects_a_missing_source(tmp_path):
    with pytest.raises(api.ApiError, match="not an existing directory"):
        api.library(LibraryIndex(), "matrix.yaml", str(tmp_path / "nope"))


def test_preview_matches_like_the_cli(tmp_path, music):
    rules = [{"artist": "alpha", "exclude": {"album": "Second"}}, {}]
    result = api.preview(LibraryIndex(), "m.yaml", draft(tmp_path, music, rules))
    assert result["errors"] == []
    assert result["warnings"] == []
    (report,) = result["matrices"]
    assert report["matched"] == [0]
    assert [r["count"] for r in report["rules"]] == [1, 0]
    # an unfilled rule is not written out
    assert yaml.safe_load(result["yaml"])["matrix"][0]["mp3_files"] == rules[:1]


def test_preview_applies_exclude_paths(tmp_path, music):
    data = draft(
        tmp_path, music, [{"artist": "Alpha"}], exclude_paths=[str(music / "a")]
    )
    (report,) = api.preview(LibraryIndex(), "m.yaml", data)["matrices"]
    assert report["matched"] == []
    assert report["excluded"] == [0, 1]


def test_preview_works_on_a_half_filled_draft(tmp_path, music):
    data = {"matrix": [{"source_path": str(music), "mp3_files": [{"artist": "Beta"}]}]}
    result = api.preview(LibraryIndex(), "m.yaml", data)
    assert result["errors"][0]["loc"] == ["matrix", 0, "destination_path"]
    assert result["matrices"][0]["matched"] == [2]


def test_preview_reports_bad_rules_and_keeps_the_good_ones(tmp_path, music):
    rules = [{"folder": str(tmp_path)}, {"include": {"album": "x"}}, {"artist": "Beta"}]
    (report,) = api.preview(LibraryIndex(), "m.yaml", draft(tmp_path, music, rules))[
        "matrices"
    ]
    assert "is not inside" in report["rules"][0]["error"]
    assert "at least one" in report["rules"][1]["error"]
    assert report["matched"] == [2]


def test_save_then_load_round_trips(tmp_path, music):
    data = draft(tmp_path, music, [{"artist": ["Alpha", "Beta"]}])
    data["cache"] = {"ttl": "2d"}
    path = tmp_path / "saved.yaml"
    saved = api.save(str(path), data, None)
    loaded = api.load(str(path))
    assert loaded["draft"] == data
    assert loaded["revision"] == saved["revision"]
    ConfigFile.model_validate(yaml.safe_load(path.read_text()))


def test_save_refuses_an_invalid_draft(tmp_path):
    path = tmp_path / "bad.yaml"
    with pytest.raises(api.ApiError) as error:
        api.save(str(path), {"matrix": [{"mp3_files": []}]}, None)
    assert error.value.details["errors"]
    assert not path.exists()


@pytest.mark.parametrize("name", ["notes.txt", "", ".zshrc"])
def test_only_yaml_files_are_read_or_written(tmp_path, name):
    path = str(tmp_path / name) if name else ""
    with pytest.raises(api.ApiError, match="yaml"):
        api.save(path, {"matrix": []}, None)
    with pytest.raises(api.ApiError, match="yaml"):
        api.load(path)


def test_save_detects_changes_made_elsewhere(tmp_path):
    path = tmp_path / "matrix.yaml"
    first = api.save(str(path), {"matrix": []}, None)
    path.write_text("matrix: []\ncache:\n  ttl: 1d\n")
    with pytest.raises(api.ApiError) as error:
        api.save(str(path), {"matrix": []}, first["revision"])
    assert error.value.status == 409
    api.save(str(path), {"matrix": []}, first["revision"], overwrite=True)
    assert yaml.safe_load(path.read_text()) == {"matrix": []}


def test_save_backs_up_comments_and_keeps_the_modeline(tmp_path):
    path = tmp_path / "matrix.yaml"
    original = "# yaml-language-server: $schema=./s.json\n# my notes\nmatrix: []\n"
    path.write_text(original)
    revision = api.load(str(path))["revision"]
    result = api.save(str(path), {"matrix": []}, revision)
    assert (tmp_path / "matrix.yaml.bak").read_text() == original
    assert result["backup"] == str(tmp_path / "matrix.yaml.bak")
    assert path.read_text().startswith("# yaml-language-server:")


def test_browse_lists_folders_and_matrix_files(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "m.yml").touch()
    (tmp_path / "other.txt").touch()
    result = api.browse(str(tmp_path / "missing"))
    assert result["path"] == str(tmp_path)
    assert "sub" in result["directories"]
    assert ".hidden" not in result["directories"]
    assert result["files"] == ["m.yml"]


@pytest.fixture
def server(tmp_path):
    instance = BuilderServer(str(tmp_path / "matrix.yaml"))
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()


def request(server, path, body=None, token=True, host=None):
    connection = http.client.HTTPConnection(*server.server_address)
    headers = {TOKEN_HEADER: server.token} if token else {}
    if host:
        headers["Host"] = host
    method = "GET" if body is None else "POST"
    payload = None if body is None else json.dumps(body)
    connection.request(method, path, payload, headers)
    response = connection.getresponse()
    content = response.read()
    connection.close()
    return response.status, content


@pytest.mark.parametrize("path", ["/", "/app.js", "/styles.css"])
def test_server_serves_the_app(server, path):
    status, content = request(server, path, token=False)
    assert status == 200
    assert content


def test_server_state_for_a_new_file(server):
    status, content = request(server, "/api/state")
    assert status == 200
    assert json.loads(content)["draft"] is None


def test_server_requires_the_token(server):
    assert request(server, "/api/state", token=False)[0] == 401


def test_server_rejects_other_hosts(server):
    assert request(server, "/", host="evil.example")[0] == 403


def test_server_saves(server, tmp_path):
    path = tmp_path / "matrix.yaml"
    body = {"path": str(path), "draft": {"matrix": []}}
    assert request(server, "/api/save", body)[0] == 200
    assert path.exists()


def test_server_unknown_route(server):
    assert request(server, "/api/nope")[0] == 404


def test_web_flag_starts_the_builder(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "serve", lambda *a, **k: calls.append((a, k)))
    result = CliRunner().invoke(main.cli, ["--web", "--no-browser", "--port", "8123"])
    assert result.exit_code == 0
    assert calls == [(("matrix.yaml", 8123), {"open_browser": False})]


@pytest.mark.parametrize("args", [["--web", "run"], ["--port", "1", "run"]])
def test_web_options_do_not_mix_with_commands(args):
    assert CliRunner().invoke(main.cli, args).exit_code == 2
