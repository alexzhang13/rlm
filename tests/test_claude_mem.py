"""Offline loopback & security tests for rlm.utils.claude_mem."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from rlm.core.types import CodeBlock, REPLResult, RLMIteration
from rlm.utils.claude_mem import (
    HOSTED_MCP_URL,
    HOSTED_OAUTH_REGISTER_URL,
    LOCAL_MCP_COMMAND,
    MAX_RESPONSE_BYTES,
    USER_AGENT,
    ClaudeMemClient,
    ClaudeMemConfig,
    build_mcp_preset,
    derive_project_id,
    format_iteration_observation,
    is_loopback_host,
    redact_metadata,
    redact_secrets,
    resolve_config,
    scrub_private_tags,
    strip_private_tags,
    validate_worker_url,
)


class RecordedRequest:
    def __init__(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body


class MockWorkerState:
    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self.handler: Any = None


def start_mock_server() -> tuple[ThreadingHTTPServer, MockWorkerState, str]:
    state = MockWorkerState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def handle_method(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(RecordedRequest(method, self.path, hdrs, body))

            if state.handler is not None:
                status, extra_headers, raw_body = state.handler(method, self.path, hdrs, body)
            else:
                status, extra_headers, raw_body = 200, {}, b'{"ok": true}'

            self.send_response(status)
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
            if raw_body is not None and "Content-Length" not in extra_headers:
                self.send_header("Content-Length", str(len(raw_body)))
            self.end_headers()
            if raw_body:
                self.wfile.write(raw_body)

        def do_GET(self) -> None:
            self.handle_method("GET")

        def do_POST(self) -> None:
            self.handle_method("POST")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host_raw, port = server.server_address[:2]
    host = host_raw.decode("ascii") if isinstance(host_raw, bytes) else str(host_raw)
    return server, state, f"http://{host}:{port}"


@pytest.fixture
def mock_worker():
    server, state, base_url = start_mock_server()
    try:
        yield base_url, state
    finally:
        server.shutdown()
        server.server_close()


def test_disabled_by_default_zero_http_calls(
    mock_worker: tuple[str, MockWorkerState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_worker
    cfg = resolve_config(workspace_dir=tmp_path, environ={})
    assert cfg.enabled is False
    assert cfg.allow_save is False
    assert cfg.allow_remote is False

    cfg.worker_url = base_url
    client = ClaudeMemClient(cfg)
    assert client.health()["error"] == "disabled"
    assert client.search("anything")["error"] == "disabled"
    assert client.semantic_context("a query longer than twenty chars")["error"] == "disabled"
    assert client.timeline(query="q")["error"] == "disabled"
    assert client.get_observations([1])["error"] == "disabled"
    assert client.save_memory("note")["error"] == "disabled"
    assert client.record_iteration({"response": "ok"})["error"] == "disabled"
    assert state.requests == []


def test_health_sends_zero_auth_headers_and_clean_user_agent(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    state.handler = lambda _m, _p, _h, _b: (200, {}, b'{"status": "ok"}')
    cfg = ClaudeMemConfig(
        enabled=True,
        worker_url=base_url,
        project="rlm-proj",
        token="secret-tok-123",
    )
    client = ClaudeMemClient(cfg)
    res = client.health()
    assert res["ok"] is True
    assert res["health"] == {"status": "ok"}
    assert len(state.requests) == 1
    req = state.requests[0]
    assert req.headers.get("user-agent") == USER_AGENT
    assert "authorization" not in req.headers
    assert "x-claude-mem-token" not in req.headers
    assert "origin" not in req.headers
    assert "referer" not in req.headers
    assert not any(k.startswith("sec-fetch-") for k in req.headers)


def test_authenticated_routes_send_both_token_headers(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    state.handler = lambda _m, _p, _h, _b: (
        200,
        {},
        json.dumps({"observations": [{"id": 1, "project": "p1", "title": "hit"}]}).encode(),
    )
    client = ClaudeMemClient(
        ClaudeMemConfig(enabled=True, worker_url=base_url, project="p1", token="tok-abc")
    )
    res = client.search("hit", obs_type="bugfix", result_type="observations")
    assert res["ok"] is True
    assert len(res["observations"]) == 1
    req = state.requests[0]
    assert req.headers.get("x-claude-mem-token") == "tok-abc"
    assert req.headers.get("authorization") == "Bearer tok-abc"
    assert "obs_type=bugfix" in req.path
    assert "type=observations" in req.path


def test_semantic_20_char_threshold_and_context_count_parsing(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker

    def handler(
        _method: str, path: str, _hdrs: dict[str, str], _body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if path.startswith("/api/search"):
            return (
                200,
                {},
                json.dumps(
                    {
                        "observations": [
                            {"id": 10, "project": "proj-a", "title": "short match"},
                            {"id": 11, "project": "other-proj", "title": "leak"},
                        ]
                    }
                ).encode(),
            )
        if path == "/api/context/semantic":
            payload = {
                "context": (
                    "## User Prompt #99\n"
                    "User quoted line #444\n"
                    "See issue #42 in prose.\n"
                    "| #77 | 2026-12-26 | Real structural observation |\n"
                ),
                "count": 1,
            }
            return 200, {}, json.dumps(payload).encode()
        return 404, {}, b"{}"

    state.handler = handler
    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a"))

    blank = client.semantic_context("   ")
    assert blank["ok"] is True
    assert blank["empty"] is True
    assert state.requests == []

    short_res = client.semantic_context("1234567890123456789")
    assert short_res["ok"] is True
    assert short_res["fallback"] == "search"
    assert [r["id"] for r in short_res["observations"]] == [10]
    assert state.requests[-1].path.startswith("/api/search?format=json")

    state.requests.clear()
    long_res = client.semantic_context("12345678901234567890")
    assert long_res["ok"] is True
    assert long_res["count"] == 1
    assert "Real structural observation" in long_res["context"]
    assert long_res["observation_ids"] == [77]
    assert state.requests[0].method == "POST"
    assert state.requests[0].path == "/api/context/semantic"
    sent = json.loads(state.requests[0].body.decode())
    assert sent["q"] == "12345678901234567890"


def test_semantic_failure_falls_back_to_search(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker

    def handler(
        _method: str, path: str, _hdrs: dict[str, str], _body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if path == "/api/context/semantic":
            return 500, {}, b'{"error": "boom"}'
        return (
            200,
            {},
            json.dumps({"observations": [{"id": 5, "project": "proj-a"}]}).encode(),
        )

    state.handler = handler
    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a"))
    res = client.semantic_context("this query is definitely twenty chars or longer")
    assert res["ok"] is True
    assert res["fallback"] == "search"
    assert [r["id"] for r in res["observations"]] == [5]


def test_timeline_xor_is_error_and_id_parsing(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a"))

    both = client.timeline(anchor=1, query="q")
    assert both["ok"] is False
    assert both["error"] == "anchor_xor_query_required"
    neither = client.timeline()
    assert neither["ok"] is False
    assert state.requests == []

    state.handler = lambda _m, _p, _h, _b: (
        200,
        {},
        json.dumps(
            {
                "isError": True,
                "content": [{"type": "text", "text": "| #888 | should not parse |"}],
            }
        ).encode(),
    )
    err_res = client.timeline(anchor=50)
    assert err_res["ok"] is False
    assert err_res["is_error"] is True
    assert err_res["observation_ids"] == []

    state.handler = lambda _m, _p, _h, _b: (
        200,
        {},
        json.dumps(
            {
                "observations": [
                    {"id": 101, "project": "proj-a"},
                    {"obs_id": 104, "project": "proj-a"},
                    {"id": 102, "project": "other-proj"},
                    {"id": 103, "project": None},
                ],
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "## User Prompt #999\n"
                            "Investigate issue #998 on line start:\n"
                            "#997 multiline prompt line\n"
                            "- #996 bullet inside prompt block\n"
                            "## Observations\n"
                            "Investigated bug #404 and PR #555 inline.\n"
                            "| #201 | 2026-12-26 | Structural row |\n"
                            "- #203 List item observation\n"
                            "### Observation #202: Structured heading\n"
                        ),
                    }
                ],
            }
        ).encode(),
    )
    ok_res = client.timeline(query="bug")
    assert ok_res["ok"] is True
    assert len(ok_res["observations"]) == 2
    assert ok_res["observation_ids"] == [101, 104, 201, 203, 202]


def test_observations_batch_sends_count_access_false_and_filters_project(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    state.handler = lambda _m, _p, _h, _b: (
        200,
        {},
        json.dumps(
            {
                "observations": [
                    {"id": 1, "project": "proj-a", "text": "ok"},
                    {"id": 2, "project": "proj-b", "text": "foreign"},
                    {"id": 3, "text": "missing project"},
                ]
            }
        ).encode(),
    )
    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a"))
    res = client.get_observations([1, 2, 3])
    assert res["ok"] is True
    assert [r["id"] for r in res["observations"]] == [1]
    body = json.loads(state.requests[0].body.decode())
    assert body["countAccess"] is False


def test_save_memory_defaults_refusal_flags_and_redaction(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    client = ClaudeMemClient(
        ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a", allow_save=False)
    )
    assert client.save_memory("hello")["error"] == "save_disabled"
    assert state.requests == []

    client.config.allow_save = True
    assert client.save_memory("<private>secret</private>   ")["error"] == "empty_after_redaction"
    assert state.requests == []

    for refusal_body in (
        b'{"success": false, "error": "quota"}',
        b'{"saved": false}',
        b'{"ok": false}',
        b'{"isError": true}',
    ):
        state.handler = lambda _m, _p, _h, _b, rb=refusal_body: (200, {}, rb)
        refused = client.save_memory("valid note")
        assert refused["ok"] is False
        assert refused["saved"] is False

    state.handler = lambda _m, _p, _h, _b: (200, {}, b'{"success": true, "id": 42}')
    saved = client.save_memory(
        "keep <private>hidden</private> token bearer abcdef123456 sk-proj-1234567890ab",
        title="Auth ghp_1234567890abcdef",
        metadata={
            "api_key": "AIzaSyA1234567890abcdefg",
            "note": "xoxb-1234567890-abcdef <private>secret</private>",
        },
    )
    assert saved["ok"] is True
    assert saved["saved"] is True
    posted = json.loads(state.requests[-1].body.decode())
    assert "hidden" not in posted["text"]
    assert "abcdef123456" not in posted["text"]
    assert "sk-proj-1234567890ab" not in posted["text"]
    assert "ghp_1234567890abcdef" not in posted["title"]
    assert posted["metadata"]["api_key"] == "[REDACTED]"
    assert "xoxb-1234567890-abcdef" not in posted["metadata"]["note"]
    assert "secret" not in posted["metadata"]["note"]


def test_private_scrubber_linear_time_quotes_reconstructed_and_unmonkeypatched_caps(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    assert strip_private_tags('a<private attr="x>y">secret</private>b') == "ab"
    assert strip_private_tags("a<private attr='1<2>3'>secret</private>b") == "ab"
    assert strip_private_tags('a<private note="x/">secret</private>b') == "ab"
    assert strip_private_tags('a<private note="x"/>b') == "ab"
    assert strip_private_tags("a<private>outer <private>inner</private> tail") == "a"
    assert strip_private_tags("a<private attr='unclosed>tail") == "a"
    assert strip_private_tags("a</private>b") == "ab"
    assert strip_private_tags("<private <private>inner</private>>SECRET</private>") == ""
    assert strip_private_tags("<private x='1'<private>2</private>>SECRET</private>") == ""
    assert (
        strip_private_tags("<private>outer </priv<private>x</private>ate> LEAK</private>ok") == "ok"
    )
    assert strip_private_tags("<private>outer </priv<private>x</private>ate> LEAK") == ""
    assert (
        strip_private_tags(
            "<priv<private>x</private>ate>inner </priv<private>y</private>ate> ok</private>"
        )
        == " ok"
    )

    exhausted = scrub_private_tags("ok <priv<private>x</private>ate>secret</private>", max_passes=1)
    assert exhausted.pass_exhausted is True
    assert exhausted.text == ""

    op_capped = scrub_private_tags("abcdef", max_scan_ops=3)
    assert op_capped.truncated is True
    assert op_capped.text == ""

    malformed = "<private " * 5000 + "tail"
    t0 = time.monotonic()
    assert strip_private_tags(malformed) == ""
    assert (time.monotonic() - t0) < 0.25

    default_client = ClaudeMemClient(
        ClaudeMemConfig(
            enabled=True,
            allow_save=True,
            worker_url=base_url,
            project="proj-a",
        )
    )
    oversized_cases: list[tuple[str, str, str, dict[str, Any] | None]] = [
        ("text", "x" * 600_000, "ok", None),
        ("title", "valid body", "t" * 600_000, None),
        ("meta_key", "valid body", "ok", {"k" * 600_000: "v"}),
        ("meta_val", "valid body", "ok", {"k": "v" * 600_000}),
    ]
    for label, text_val, title_val, meta_val in oversized_cases:
        res = default_client.save_memory(text_val, title=title_val, metadata=meta_val)
        assert res["ok"] is False, label
        assert res["saved"] is False, label
        assert res["truncated"] is True, label
        assert res["error"] == "private_scan_refused", label
    assert state.requests == []


def test_secret_redaction_and_metadata_patterns() -> None:
    sample = (
        "bearer tok123456 "
        "sk-ant-1234567890abcd "
        "github_pat_1234567890abcdef "
        "AKIAIOSFODNN7EXAMPLE "
        "-----BEGIN RSA PRIVATE KEY-----\nABC\n-----END RSA PRIVATE KEY-----"
    )
    redacted = redact_secrets(sample)
    for leak in (
        "tok123456",
        "sk-ant-1234567890abcd",
        "github_pat_1234567890abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "ABC",
    ):
        assert leak not in redacted

    meta, aborted = redact_metadata(
        {"Authorization": "Bearer xyz12345", "nested": [{"k": "AIzaSyA1234567890abcdefg"}]}
    )
    assert aborted is False
    assert meta["Authorization"] == "[REDACTED]"
    assert meta["nested"][0]["k"] == "[REDACTED]"


def test_url_revalidation_loopback_remote_and_project_lock(
    mock_worker: tuple[str, MockWorkerState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_worker
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("127.0.0.42") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("::ffff:127.0.0.1") is True
    assert is_loopback_host("192.168.1.5") is False
    assert is_loopback_host("2130706433") is False

    assert validate_worker_url("http://user:pass@127.0.0.1:37777")[1] == "invalid_worker_url"
    assert validate_worker_url("http://127.0.0.1:37777?x=1")[1] == "invalid_worker_url"
    assert validate_worker_url("http://127.0.0.1:37777\n")[1] == "invalid_worker_url"
    assert (
        validate_worker_url("http://example.com:37777", allow_remote=False)[1]
        == "remote_worker_disallowed"
    )
    assert (
        validate_worker_url("http://example.com:37777", allow_remote=True, has_token=True)[1]
        == "remote_https_required"
    )
    assert validate_worker_url("https://mem.example.com/", allow_remote=True, has_token=True) == (
        "https://mem.example.com",
        None,
    )

    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a"))
    client.config.worker_url = "http://evil.example:37777"
    assert client.health()["error"] == "remote_worker_disallowed"
    assert state.requests == []

    locked_cfg = resolve_config(
        workspace_dir=tmp_path,
        environ={
            "CLAUDE_MEM_ENABLED": "1",
            "CLAUDE_MEM_PROJECT": "locked-proj",
            "CLAUDE_MEM_WORKER_URL": base_url,
        },
    )
    locked_client = ClaudeMemClient(locked_cfg)
    mismatch = locked_client.search("test", project="other-proj")
    assert mismatch["ok"] is False
    assert mismatch["error"] == "project_mismatch"
    assert state.requests == []

    bad_cfg = resolve_config(
        workspace_dir=tmp_path,
        environ={
            "CLAUDE_MEM_ENABLED": "1",
            "CLAUDE_MEM_PROJECT": "   ",
            "CLAUDE_MEM_WORKER_URL": base_url,
        },
    )
    assert ClaudeMemClient(bad_cfg).search("test")["error"] == "invalid_project"


def test_redirects_proxies_size_caps_and_json_limits(
    mock_worker: tuple[str, MockWorkerState],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_url, state = mock_worker
    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, worker_url=base_url, project="proj-a"))

    state.handler = lambda _m, _p, _h, _b: (302, {"Location": f"{base_url}/api/health"}, b"")
    redir = client.health()
    assert redir["ok"] is False
    assert redir["error"] == "redirect_blocked"

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    state.handler = lambda _m, _p, _h, _b: (200, {}, b'{"status": "ok"}')
    assert client.health()["ok"] is True

    padded_payload = json.dumps({"status": "ok", "pad": "x" * 46}).encode()
    assert len(padded_payload) == 73
    state.handler = lambda _m, _p, _h, _b: (
        200,
        {"Content-Length": ("0" * 21) + "73"},
        padded_payload,
    )
    padded_res = client.health()
    assert padded_res["ok"] is True
    assert padded_res["health"]["status"] == "ok"

    state.handler = lambda _m, _p, _h, _b: (
        200,
        {"Content-Length": "+10"},
        b'{"ok": 1}',
    )
    assert client.health()["error"] == "invalid_content_length"

    state.handler = lambda _m, _p, _h, _b: (
        200,
        {"Content-Length": str(MAX_RESPONSE_BYTES + 1)},
        b"",
    )
    assert client.health()["error"] == "response_too_large"

    deep = "[" * 100_000 + "]" * 100_000
    state.handler = lambda _m, _p, _h, _b: (200, {}, deep.encode())
    assert client.health()["error"] == "invalid_json"

    huge_int = ('{"n": ' + ("9" * 4500) + "}").encode()
    state.handler = lambda _m, _p, _h, _b: (200, {}, huge_int)
    assert client.health()["error"] == "invalid_json"

    prev_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        assert client.health()["error"] == "invalid_json"
    finally:
        sys.set_int_max_str_digits(prev_limit)


def test_truncated_stream_and_offline_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TruncatedResp:
        status = 200
        headers = {"Content-Length": "100"}

        def __enter__(self) -> TruncatedResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, _limit: int) -> bytes:
            return b'{"partial": true}'

    class FakeOpener:
        def open(self, _req: object, timeout: float = 1.0) -> TruncatedResp:
            return TruncatedResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: FakeOpener())
    client = ClaudeMemClient(ClaudeMemConfig(enabled=True, project="proj-a"))
    assert client.health()["error"] == "truncated_response"


def test_offline_worker_and_mcp_presets(tmp_path: Path) -> None:
    server, _, _ = start_mock_server()
    dead_port = server.server_address[1]
    server.shutdown()
    server.server_close()

    client = ClaudeMemClient(
        ClaudeMemConfig(
            enabled=True,
            worker_url=f"http://127.0.0.1:{dead_port}",
            project=derive_project_id(tmp_path),
            timeout_seconds=1.0,
        )
    )
    res = client.health()
    assert res["ok"] is False
    assert res["offline"] is True

    stdio = build_mcp_preset("stdio", project="my-proj")
    assert stdio["mcpServers"]["claude-mem"]["command"] == LOCAL_MCP_COMMAND[0]
    assert stdio["mcpServers"]["claude-mem"]["args"] == list(LOCAL_MCP_COMMAND[1:])
    assert stdio["mcpServers"]["claude-mem"]["env"]["CLAUDE_MEM_PROJECT"] == "my-proj"

    http_preset = build_mcp_preset("http")
    assert http_preset["mcpServers"]["claude-mem"]["url"] == HOSTED_MCP_URL
    assert (
        http_preset["mcpServers"]["claude-mem"]["oauth"]["registrationUrl"]
        == HOSTED_OAUTH_REGISTER_URL
    )


def test_rlm_iteration_bridge_and_progressive_recall(
    mock_worker: tuple[str, MockWorkerState],
) -> None:
    base_url, state = mock_worker
    iteration = RLMIteration(
        prompt="Find prior routing decision",
        response="Checked REPL state and found final answer.",
        code_blocks=[
            CodeBlock(
                code="print(42)",
                result=REPLResult(stdout="42", stderr="", locals={}, execution_time=0.01),
            )
        ],
        final_answer="Use progressive disclosure.",
        iteration_time=0.42,
    )
    title, text, meta = format_iteration_observation(iteration, run_id="run-1", iteration_index=2)
    assert "run-1" in title
    assert "Use progressive disclosure." in text
    assert meta["code_block_count"] == 1
    assert meta["has_final_answer"] is True

    def handler(
        _method: str, path: str, _hdrs: dict[str, str], _body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if path == "/api/memory/save":
            return 200, {}, b'{"success": true, "id": 7}'
        if path == "/api/context/semantic":
            return (
                200,
                {},
                json.dumps({"context": "| #7 | 2026-12-26 | rlm |", "count": 1}).encode(),
            )
        if path == "/api/observations/batch":
            return (
                200,
                {},
                json.dumps(
                    {"observations": [{"id": 7, "project": "p1", "title": "Detail"}]}
                ).encode(),
            )
        return 200, {}, b"{}"

    state.handler = handler
    client = ClaudeMemClient(
        ClaudeMemConfig(enabled=True, allow_save=True, worker_url=base_url, project="p1")
    )
    save_res = client.record_iteration(iteration, run_id="run-1", iteration_index=2)
    assert save_res["ok"] is True
    assert save_res["saved"] is True

    recall_res = client.recall("find prior routing decision over twenty chars")
    assert recall_res["ok"] is True
    assert [r["id"] for r in recall_res["observations"]] == [7]
