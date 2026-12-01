"""Security regression tests: Host/Origin/token guards, LLM key exfiltration, bind host, URL & cookie hygiene."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import workbench.runtime as runtime_mod
from workbench.config import Settings
from workbench.db import WorkbenchDB, sanitize_http_url
from workbench.media_sync import MEDIACRAWLER_COOKIE_ENV, mediacrawler_launch_prefix
from workbench.runtime import WorkbenchRuntime
from workbench.web import TOKEN_HEADER, check_bind_host, create_app, is_loopback_host

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOCAL = "http://127.0.0.1:8765"
SAVED_KEY = "sk-saved-secret-0000000000"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = dict(
        _env_file=None,
        project_root=tmp_path,
        workbench_db_path=tmp_path / "data" / "workbench.db",
        wechat_digest_dir=tmp_path / "out" / "d",
        creator_report_dir=tmp_path / "out" / "c",
        audio_cache_dir=tmp_path / "data" / "a",
        llm_base_url="https://api.saved.example/v1",
        llm_api_key=SAVED_KEY,
        llm_model="m",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture()
def app(tmp_path: Path):
    return create_app(_settings(tmp_path))


# ---------------------------------------------------------------- Host / Origin / token


def test_foreign_host_header_is_rejected(app) -> None:
    client = TestClient(app, base_url="http://evil.example:8765")
    assert client.get("/api/status").status_code == 400
    assert client.get("/").status_code == 400


def test_loopback_hosts_allowed_and_token_injected_into_index(app) -> None:
    for base in (LOCAL, "http://localhost:8765"):
        client = TestClient(app, base_url=base)
        assert client.get("/api/status").status_code == 200
    html = TestClient(app, base_url=LOCAL).get("/")
    assert html.status_code == 200
    assert app.state.api_token in html.text
    assert "__WORKBENCH_TOKEN__" not in html.text
    assert html.headers["cache-control"] == "no-store"
    assert html.headers["x-frame-options"] == "DENY"


def test_each_launch_gets_a_distinct_token(tmp_path: Path) -> None:
    a = create_app(_settings(tmp_path))
    b = create_app(_settings(tmp_path))
    assert a.state.api_token and b.state.api_token and a.state.api_token != b.state.api_token


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/api/wechat/watch/stop", None),
        ("post", "/api/scheduler/stop", None),
        ("post", "/api/rss/sync", None),
        ("put", "/api/settings/wechat", {"listen_chats": "x", "my_names": "y"}),
        ("put", "/api/settings/llm", {"base_url": "https://evil.example", "model": "m"}),
        ("post", "/api/settings/llm/test", {"base_url": "https://evil.example"}),
    ],
)
def test_write_endpoints_require_token(app, method: str, path: str, body: dict | None) -> None:
    client = TestClient(app, base_url=LOCAL)
    kwargs = {"json": body} if body is not None else {}
    res = getattr(client, method)(path, **kwargs)
    assert res.status_code == 403
    res = getattr(client, method)(path, headers={TOKEN_HEADER: "wrong"}, **kwargs)
    assert res.status_code == 403


def test_write_with_token_and_same_origin_succeeds(app) -> None:
    client = TestClient(app, base_url=LOCAL, headers={TOKEN_HEADER: app.state.api_token})
    assert client.post("/api/wechat/watch/stop").status_code == 200
    res = client.post("/api/scheduler/stop", headers={"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"})
    assert res.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1.evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_cross_site_writes_rejected_even_with_token(app, headers: dict) -> None:
    client = TestClient(app, base_url=LOCAL, headers={TOKEN_HEADER: app.state.api_token})
    assert client.post("/api/scheduler/stop", headers=headers).status_code == 403


def test_get_endpoints_do_not_need_token(app) -> None:
    client = TestClient(app, base_url=LOCAL)
    assert client.get("/api/jobs").status_code == 200
    assert client.get("/api/digests").status_code == 200


# ---------------------------------------------------------------- LLM key exfiltration


class _FakeOpenAI:
    calls: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        _FakeOpenAI.calls.append(kwargs)
        self.chat = self
        self.completions = self

    def create(self, **_: Any):
        class _Msg:
            content = "OK"

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]

        return _Resp()


@pytest.fixture()
def fake_openai(monkeypatch):
    _FakeOpenAI.calls = []
    monkeypatch.setattr(runtime_mod, "OpenAI", _FakeOpenAI)
    return _FakeOpenAI


def _rt(tmp_path: Path) -> WorkbenchRuntime:
    s = _settings(tmp_path)
    db = WorkbenchDB(s.db_file)
    db.init_schema()
    return WorkbenchRuntime(s, db)


def test_llm_test_different_base_url_never_uses_saved_key(tmp_path: Path, fake_openai) -> None:
    rt = _rt(tmp_path)
    with pytest.raises(ValueError, match="不会使用已保存的 API Key"):
        rt.test_llm_connection(base_url="https://attacker.example/v1")
    assert fake_openai.calls == []

    # Even with an injected client the saved key must not be used for a foreign URL.
    with pytest.raises(ValueError):
        rt.test_llm_connection(base_url="https://attacker.example/v1", client=object())  # type: ignore[arg-type]


def test_llm_test_same_base_url_uses_saved_key(tmp_path: Path, fake_openai) -> None:
    rt = _rt(tmp_path)
    assert rt.test_llm_connection(base_url="https://api.saved.example/v1/")["ok"] is True
    assert fake_openai.calls[-1]["api_key"] == SAVED_KEY
    assert rt.test_llm_connection()["ok"] is True
    assert fake_openai.calls[-1]["api_key"] == SAVED_KEY


def test_llm_test_explicit_key_for_new_url(tmp_path: Path, fake_openai) -> None:
    rt = _rt(tmp_path)
    rt.test_llm_connection(base_url="https://other.example/v1", api_key="sk-explicit")
    assert fake_openai.calls[-1]["api_key"] == "sk-explicit"
    assert fake_openai.calls[-1]["base_url"] == "https://other.example/v1"


def test_llm_test_local_endpoint_without_key_uses_placeholder(tmp_path: Path, fake_openai) -> None:
    rt = _rt(tmp_path)
    rt.test_llm_connection(base_url="http://127.0.0.1:11434/v1")
    assert fake_openai.calls[-1]["api_key"] == "ollama"
    # substring tricks must not count as "local"
    with pytest.raises(ValueError):
        rt.test_llm_connection(base_url="https://evil.example/127.0.0.1/v1")


def test_llm_test_endpoint_over_http(tmp_path: Path, fake_openai) -> None:
    app = create_app(_settings(tmp_path))
    client = TestClient(app, base_url=LOCAL, headers={TOKEN_HEADER: app.state.api_token})
    res = client.post("/api/settings/llm/test", json={"base_url": "https://attacker.example/v1"})
    assert res.status_code == 400
    assert SAVED_KEY not in res.text
    assert fake_openai.calls == []


# ---------------------------------------------------------------- bind host


def test_bind_host_policy(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    for ok in ("127.0.0.1", "localhost", "::1", "127.0.0.2"):
        check_bind_host(s, ok)
    for bad in ("0.0.0.0", "192.168.1.20", "::"):
        with pytest.raises(ValueError, match="DASHBOARD_ALLOW_REMOTE"):
            check_bind_host(s, bad)
    check_bind_host(_settings(tmp_path, dashboard_allow_remote=True), "0.0.0.0")
    assert is_loopback_host("[::1]") and not is_loopback_host("evil.example")


def test_run_dashboard_refuses_non_loopback(tmp_path: Path, monkeypatch) -> None:
    from workbench import web

    monkeypatch.setattr(web.uvicorn, "run", lambda *a, **k: pytest.fail("must not start"))
    with pytest.raises(SystemExit):
        web.run_dashboard(_settings(tmp_path), host="0.0.0.0", open_browser=False)


def test_remote_opt_in_extends_allowed_hosts(tmp_path: Path) -> None:
    s = _settings(tmp_path, dashboard_allow_remote=True, dashboard_allowed_hosts="192.168.1.20")
    app = create_app(s)
    assert TestClient(app, base_url="http://192.168.1.20:8765").get("/api/status").status_code == 200
    # token still mandatory for writes from the LAN
    lan = TestClient(app, base_url="http://192.168.1.20:8765")
    assert lan.post("/api/scheduler/stop", headers={"Origin": "http://192.168.1.20:8765"}).status_code == 403
    # without opt-in the LAN host is rejected
    assert TestClient(create_app(_settings(tmp_path, dashboard_allowed_hosts="192.168.1.20")), base_url="http://192.168.1.20:8765").get("/api/status").status_code == 400


# ---------------------------------------------------------------- URL hygiene at ingest


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.douyin.com/video/1", "https://www.douyin.com/video/1"),
        ("  http://a.example/x ", "http://a.example/x"),
        ("javascript:alert(1)", ""),
        ("JaVaScRiPt:alert(1)", ""),
        ("data:text/html,<script>1</script>", ""),
        ("file:///C:/Windows", ""),
        ("//evil.example/x", ""),
        ("/relative", ""),
        ("", ""),
    ],
)
def test_sanitize_http_url(url: str, expected: str) -> None:
    assert sanitize_http_url(url) == expected


def test_upsert_post_drops_unsafe_url(tmp_path: Path) -> None:
    db = WorkbenchDB(tmp_path / "w.db")
    db.init_schema()
    cid = db.upsert_creator(platform="bili", creator_uid="u", name="n")
    pid = db.upsert_creator_post(creator_id=cid, platform="bili", post_uid="p", title="t", post_url="javascript:alert(1)")
    assert db.get_creator_post(pid)["post_url"] == ""
    db.upsert_creator_post(creator_id=cid, platform="bili", post_uid="p", post_url="https://b23.tv/x")
    assert db.get_creator_post(pid)["post_url"] == "https://b23.tv/x"


# ---------------------------------------------------------------- MediaCrawler cookies


def test_crawl_cookies_go_through_env_not_argv(tmp_path: Path, monkeypatch) -> None:
    rt = _rt(tmp_path)
    captured: dict[str, Any] = {}

    class _Proc:
        stdout: list[str] = []

        def wait(self) -> int:
            return 1

        def poll(self) -> int:
            return 1

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return _Proc()

    monkeypatch.setattr(runtime_mod, "mediacrawler_python_executable", lambda _root: Path("py"))
    monkeypatch.setattr(runtime_mod.subprocess, "Popen", fake_popen)
    rt.start_crawl_job(platform="xhs", target="https://x", login_type="cookie", cookies="a1=SECRET; web_session=SECRET2")
    for _ in range(200):
        if "cmd" in captured:
            break
        import time

        time.sleep(0.01)
    cmd = captured["cmd"]
    assert "--cookies" not in cmd
    assert not any("SECRET" in str(part) for part in cmd)
    assert captured["env"][MEDIACRAWLER_COOKIE_ENV] == "a1=SECRET; web_session=SECRET2"
    assert "--platform" in cmd and "xhs" in cmd


def test_no_cookie_launch_is_unchanged() -> None:
    prefix, env = mediacrawler_launch_prefix("py", cookies="")
    assert prefix == ["py", "main.py"] and env == {}


def test_cookie_bootstrap_sets_mediacrawler_config(tmp_path: Path) -> None:
    """Simulate MediaCrawler's layout: cmd_arg's --cookies default is config.COOKIES, read at import time."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "base_config.py").write_text('COOKIES = ""\n', encoding="utf-8")
    (tmp_path / "config" / "__init__.py").write_text("from .base_config import *\n", encoding="utf-8")
    (tmp_path / "cmd_arg.py").write_text(
        "import config\n\ndef parse(cookies=config.COOKIES):\n    config.COOKIES = cookies\n    return cookies\n",
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text(
        "import sys, os, cmd_arg, config\n"
        "cmd_arg.parse()\n"
        "print('ARGV', sys.argv[1:])\n"
        f"print('ENV_LEFT', '{MEDIACRAWLER_COOKIE_ENV}' in os.environ)\n"
        "print('COOKIES', config.COOKIES)\n",
        encoding="utf-8",
    )
    prefix, env = mediacrawler_launch_prefix(sys.executable, cookies="k=v; s=1")
    out = subprocess.run(
        [*prefix, "--platform", "xhs"],
        cwd=tmp_path,
        env={**__import__("os").environ, **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "ARGV ['--platform', 'xhs']" in out
    assert "ENV_LEFT False" in out
    assert "COOKIES k=v; s=1" in out


# ---------------------------------------------------------------- docker / env example


def test_compose_reads_wewe_auth_code_from_env() -> None:
    compose = (PROJECT_ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "workbench123" not in compose
    assert "${WEWE_AUTH_CODE:?" in compose
    example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nWEWE_AUTH_CODE=" in example
    assert "DASHBOARD_ALLOW_REMOTE=" in example
