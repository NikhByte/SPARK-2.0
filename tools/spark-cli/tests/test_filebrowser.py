import os
from pathlib import Path

import pytest

from spark_cli import filebrowser
from spark_cli.errors import SparkError

REPO_TEMPLATE = Path(__file__).resolve().parents[3] / "config" / "filebrowser" / "config.yaml"


def render(template: str, **overrides) -> str:
    values = {
        "hostname": "spark.example.com",
        "client_secret": "s3cret",
        "admin_username": "arun",
        "automation_secret": "auto-s3cret",
    }
    return filebrowser.render_config(template, **{**values, **overrides})


def test_repo_template_renders_completely():
    text = render(REPO_TEMPLATE.read_text(encoding="utf-8"))
    assert "${" not in text
    assert 'issuerUrl: "http://spark.example.com"' in text
    assert 'clientSecret: "s3cret"' in text
    assert 'adminUsername: "arun"' in text


@pytest.mark.parametrize("value", ['a"b', "a\\b", "a$b", "a\nb", ""])
def test_unsafe_values_are_refused(value):
    with pytest.raises(SparkError, match="FB_OIDC_CLIENT_SECRET"):
        render('secret: "${FB_OIDC_CLIENT_SECRET}"', client_secret=value)


def test_unknown_placeholder_is_refused():
    with pytest.raises(SparkError, match="HOME"):
        render("path: ${HOME}")


def test_redirect_uri():
    assert (
        filebrowser.redirect_uri("spark.example.com")
        == "https://spark.example.com/files/api/auth/oidc/callback"
    )


def test_write_config_reports_changes_and_restricts_mode(tmp_path):
    assert filebrowser.write_config(tmp_path, "a: 1\n") is True
    path = filebrowser.config_path(tmp_path)
    assert path.read_text(encoding="utf-8") == "a: 1\n"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert filebrowser.write_config(tmp_path, "a: 1\n") is False
    assert filebrowser.write_config(tmp_path, "a: 2\n") is True
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root")
def test_write_config_gives_the_volume_folder_to_filebrowser(tmp_path):
    folder = filebrowser.config_path(tmp_path).parent
    folder.mkdir()  # as Docker creates it: owned by root
    filebrowser.write_config(tmp_path, "a: 1\n")
    assert (folder.stat().st_uid, folder.stat().st_gid) == (1000, 1000)
    assert filebrowser.config_path(tmp_path).stat().st_uid == 1000

    os.chown(folder, 0, 0)  # an install made before this fix heals on the next write
    assert filebrowser.write_config(tmp_path, "a: 1\n") is False
    assert folder.stat().st_uid == 1000


def test_laptop_only_hostname_renders_plain_http_urls():
    text = render(REPO_TEMPLATE.read_text(encoding="utf-8"), hostname="spark.localhost")
    assert 'externalUrl: "http://spark.localhost/files"' in text
    assert 'logoutRedirectUrl: "http://spark.localhost/cosmos-ui/logout"' in text
    assert filebrowser.redirect_uri("spark.localhost") == (
        "http://spark.localhost/files/api/auth/oidc/callback"
    )


def test_repo_template_turns_on_the_automation_channel():
    text = render(REPO_TEMPLATE.read_text(encoding="utf-8"))
    assert 'secret: "auto-s3cret"' in text
    assert "adminGroup: spark-automation" in text


def test_automation_token_is_a_valid_hs256_jwt():
    import base64
    import hashlib
    import hmac
    import json

    token = filebrowser.automation_token("k3y", now=1000)
    head, claims, signature = token.split(".")
    expected = hmac.new(b"k3y", f"{head}.{claims}".encode(), hashlib.sha256).digest()
    assert signature == base64.urlsafe_b64encode(expected).rstrip(b"=").decode()
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(head))) == {"alg": "HS256", "typ": "JWT"}
    assert json.loads(base64.urlsafe_b64decode(pad(claims))) == {
        "sub": "spark-cli",
        "groups": ["spark-automation"],
        "iat": 1000,
        "exp": 1300,
    }


def test_placeholder_config_never_has_a_known_automation_secret(make_settings):
    from spark_cli.commands.init import write_filebrowser_placeholder

    texts = []
    for name in ("a", "b"):
        settings = make_settings(volumes_dir=make_settings().volumes_dir / name)
        write_filebrowser_placeholder(settings)
        texts.append(filebrowser.config_path(settings.volumes_dir).read_text())
    secrets = [t.split("adminGroup: spark-automation")[0].rsplit('secret: "', 1)[1] for t in texts]
    assert secrets[0] != secrets[1] and len(secrets[0]) >= 40


def test_delete_user_calls_delete_and_treats_404_as_absent():
    import httpx

    seen: list[tuple[str, str, str | None]] = []
    existing = {"bob"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-jwt-assertion")
        username = request.url.params.get("username")
        seen.append((request.method, request.url.path, username))
        if username in existing:
            existing.remove(username)
            return httpx.Response(200)
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://filebrowser:80")
    client = filebrowser.FileBrowserClient(http, "auto-s3cret")

    assert client.delete_user("bob") is True
    assert client.delete_user("bob") is False
    assert seen == [
        ("DELETE", "/files/api/users", "bob"),
        ("DELETE", "/files/api/users", "bob"),
    ]


def test_delete_user_protects_service_user():
    import httpx

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://filebrowser:80")
    client = filebrowser.FileBrowserClient(http, "auto-s3cret")

    with pytest.raises(SparkError, match="spark-cli"):
        client.delete_user("spark-cli")
    with pytest.raises(SparkError, match="spark-cli"):
        client.delete_user("SPARK-CLI")
    assert called is False


def test_delete_user_surfaces_unreachable_and_server_errors():
    import httpx

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = filebrowser.FileBrowserClient(
        httpx.Client(transport=httpx.MockTransport(broken), base_url="http://filebrowser:80"),
        "auto-s3cret",
    )
    with pytest.raises(SparkError, match="Cannot reach FileBrowser"):
        client.delete_user("bob")

    client_500 = filebrowser.FileBrowserClient(
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(500, text="boom")),
            base_url="http://filebrowser:80",
        ),
        "auto-s3cret",
    )
    with pytest.raises(SparkError, match="FileBrowser DELETE /files/api/users failed: 500"):
        client_500.delete_user("bob")
