"""C06: the local API (src/app/api.py).

Security and lifecycle tests drive the real HTTP server with a fake analysis
service, so they need no simulator. Integration tests run a real job and
cancel a real simulator build.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import shutil
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from src.app.api import ApiConfig, ApiServer
from src.app.service import AnalysisOutcome, AnalysisService
from src.contracts import AnalysisStatus, Diagnostic, load_mock_fixture

REPO = Path(__file__).resolve().parent.parent.parent
FIFO_DIR = REPO / "benchmarks" / "case_01_fifo_wrap"
MOCK_FIXTURE = REPO / "tests" / "fixtures" / "mock_fifo_failure.json"
MOCK_SOURCE = REPO / "tests" / "fixtures" / "mock_fifo_wrap.sv"
ALLOWED = "http://localhost:5173"


# ----------------------------------------------------------------------
# Harness
# ----------------------------------------------------------------------


class FakeService:
    """Stands in for AnalysisService: records calls and can block until
    cancelled, so lifecycle behavior is tested without a simulator."""

    def __init__(self, *, block: bool = False, causal: bool = False) -> None:
        self.block = block
        self.causal = causal
        self.started = threading.Event()
        self.calls: list[tuple[str, str]] = []

    def analyze(
        self, manifest_path: Path, *, variant: str, schedule: str,
        simulator: str | None = None, cancel: threading.Event | None = None,
    ) -> AnalysisOutcome:
        self.calls.append((variant, schedule))
        self.started.set()
        cancelled = False
        if self.block and cancel is not None:
            cancelled = cancel.wait(timeout=20)
        outcome = AnalysisOutcome(
            status=AnalysisStatus.ERROR if cancelled else AnalysisStatus.PASS,
            case_id="case_01_fifo_wrap", variant=variant, schedule=schedule, fixture_mode=False,
            comparison_adapter=("fake", "analysis"), causal_adapter=None,
        )
        if cancelled:
            outcome.diagnostics.append(Diagnostic(code="CANCELLED", message="cancelled"))
        if self.causal:
            outcome.causal = load_mock_fixture(MOCK_FIXTURE).report
        return outcome


@pytest.fixture
def root(tmp_path: Path) -> Path:
    base = tmp_path / "benchmarks"
    shutil.copytree(FIFO_DIR, base / "case_01_fifo_wrap")
    return base


def make_server(root: Path, tmp_path: Path, service: FakeService | None, **kw: Any) -> ApiServer:
    config = ApiConfig(root=root, artifacts=tmp_path / "artifacts", extra_origins=(ALLOWED,), **kw)
    factory: Callable[[str], Any] | None = (lambda _comparison: service) if service is not None else None
    return ApiServer(config, service_factory=factory)


@pytest.fixture
def fake() -> FakeService:
    return FakeService()


@pytest.fixture
def server(root: Path, tmp_path: Path, fake: FakeService) -> Iterator[ApiServer]:
    srv = make_server(root, tmp_path, fake)
    srv.start()
    yield srv
    srv.stop()


_SERVER_TOKEN: Any = object()  # sentinel: send the server's own token


def call(
    srv: ApiServer, method: str, path: str, body: object | bytes | None = None, *,
    origin: str | None = ALLOWED, host: str | None = None, content_type: str | None = "application/json",
    token: str | None = _SERVER_TOKEN, authorization: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    headers: dict[str, str] = {}
    if authorization is not None:
        headers["Authorization"] = authorization
    elif token is not None:
        headers["Authorization"] = f"Bearer {srv.token if token is _SERVER_TOKEN else token}"
    if origin is not None:
        headers["Origin"] = origin
    if host is not None:
        headers["Host"] = host
    payload: bytes | None = None
    if body is not None:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        if content_type is not None:
            headers["Content-Type"] = content_type
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
    conn.close()
    return out


def jcall(srv: ApiServer, method: str, path: str, body: object | None = None, **kw: Any) -> tuple[int, Any]:
    status, _h, data = call(srv, method, path, body, **kw)
    return status, json.loads(data) if data else None


JOB = {"case_id": "case_01_fifo_wrap", "variant": "mutant", "schedule": "directed"}


def create(srv: ApiServer, **override: object) -> str:
    status, body = jcall(srv, "POST", "/api/jobs", {**JOB, **override})
    assert status == 202, body
    return str(body["id"])


def wait_state(srv: ApiServer, job: str, states: set[str], timeout: float = 20) -> dict[str, Any]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        status, body = jcall(srv, "GET", f"/api/jobs/{job}")
        assert status == 200
        if body["state"] in states:
            return dict(body)
        time.sleep(0.02)
    raise AssertionError(f"job {job} never reached {states}; last {body}")


# ----------------------------------------------------------------------
# Binding and request guards
# ----------------------------------------------------------------------


def test_refuses_to_bind_a_non_loopback_address(root: Path, tmp_path: Path) -> None:
    for host in ("0.0.0.0", "::", "192.168.1.5", "example.com"):
        with pytest.raises(ValueError, match="loopback"):
            ApiServer(ApiConfig(root=root, artifacts=tmp_path / "a", host=host))


# ----------------------------------------------------------------------
# Access token: other local programs cannot drive the API
# ----------------------------------------------------------------------

_JOB_ID = "0" * 32
PROTECTED = [
    ("GET", "/api/cases", None),
    ("POST", "/api/jobs", JOB),
    ("GET", f"/api/jobs/{_JOB_ID}", None),
    ("POST", f"/api/jobs/{_JOB_ID}/cancel", {}),
    ("GET", f"/api/jobs/{_JOB_ID}/result", None),
    ("GET", f"/api/jobs/{_JOB_ID}/sources/src0", None),
]


@pytest.mark.parametrize(("method", "path", "body"), PROTECTED, ids=lambda v: str(v))
@pytest.mark.parametrize(
    "credentials",
    [{"token": None}, {"token": "x" * 43}, {"authorization": "Basic abc"}, {"authorization": "Bearer"}],
    ids=["missing", "wrong", "other_scheme", "empty"],
)
def test_every_route_but_health_requires_the_token(
    server: ApiServer, fake: FakeService, method: str, path: str, body: object, credentials: dict[str, Any]
) -> None:
    status, headers, data = call(server, method, path, body, **credentials)
    assert status == 401, data
    assert headers.get("www-authenticate") == "Bearer"
    assert json.loads(data)["error"]["code"] == "UNAUTHORIZED"
    assert server.token.encode() not in data
    assert fake.calls == []  # nothing ran


def test_a_token_with_extra_characters_is_refused(server: ApiServer) -> None:
    for presented in (server.token + "x", server.token[:-1], " " + server.token + "x"):
        assert call(server, "GET", "/api/cases", token=presented)[0] == 401


def test_health_needs_no_token(server: ApiServer) -> None:
    assert jcall(server, "GET", "/api/health", token=None) == (200, {"ok": True})


def test_unauthorized_keeps_cors_for_an_allowed_origin_only(server: ApiServer) -> None:
    _s, headers, _d = call(server, "GET", "/api/cases", token=None)
    assert headers.get("access-control-allow-origin") == ALLOWED  # the page can read "needs token"
    status, headers, _d = call(server, "GET", "/api/cases", token=None, origin=None)
    assert status == 401 and "access-control-allow-origin" not in headers


def test_host_and_origin_guards_still_apply_with_the_token(server: ApiServer) -> None:
    assert call(server, "GET", "/api/cases", origin="http://evil.example")[0] == 403
    assert call(server, "GET", "/api/cases", host="evil.example")[0] == 403


def test_preflight_allows_the_authorization_header(server: ApiServer) -> None:
    status, headers, _d = call(server, "OPTIONS", "/api/jobs", token=None)
    assert status == 204
    assert "authorization" in headers["access-control-allow-headers"].lower()


def test_each_server_start_gets_a_new_random_token(root: Path, tmp_path: Path) -> None:
    a, b = make_server(root, tmp_path, None), make_server(root, tmp_path, None)
    try:
        assert a.token != b.token and len(a.token) >= 32
    finally:
        for srv in (a, b):
            srv._http.server_close()
            srv._pool.shutdown()


def test_a_configured_token_must_be_long(root: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least 32"):
        make_server(root, tmp_path, None, token="short")


def test_token_file_is_private_and_replaces_a_loose_file(tmp_path: Path) -> None:
    import os
    import stat

    from src.private_output import write_private

    path = tmp_path / "token"
    path.write_text("old")
    path.chmod(0o644)
    write_private(path, "secret\n")
    assert path.read_text() == "secret\n"
    if os.name == "posix":  # Windows has no mode bits; the user profile's ACL applies there
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_default_service_bounds_the_causal_step(root: Path, tmp_path: Path) -> None:
    srv = ApiServer(ApiConfig(root=root, artifacts=tmp_path / "a", timeout_s=42.0))
    try:
        svc = srv._default_factory("track-a")
        assert isinstance(svc, AnalysisService) and svc.causal_timeout_s == 42.0
    finally:
        srv._http.server_close()
        srv._pool.shutdown()


def test_server_listens_on_loopback_only(server: ApiServer) -> None:
    assert server.address[0] == "127.0.0.1"


def test_health_and_case_list(server: ApiServer) -> None:
    assert jcall(server, "GET", "/api/health")[1] == {"ok": True}
    status, body = jcall(server, "GET", "/api/cases")
    assert status == 200
    (case,) = body["cases"]
    assert case["case_id"] == "case_01_fifo_wrap"
    assert set(case["variants"]) == {"correct", "mutant"}
    assert "directed" in case["schedules"]
    text = json.dumps(body)
    assert str(root) not in text and str(REPO) not in text and "/" not in text  # ids only, no paths


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:9999", "null", "http://127.0.0.1.evil.example"])
def test_foreign_origin_is_refused_even_for_reads(server: ApiServer, origin: str) -> None:
    status, headers, _ = call(server, "GET", "/api/cases", origin=origin)
    assert status == 403
    assert "access-control-allow-origin" not in headers


def test_creating_a_job_requires_an_allowed_origin(server: ApiServer, fake: FakeService) -> None:
    assert call(server, "POST", "/api/jobs", JOB, origin=None)[0] == 403
    assert call(server, "POST", "/api/jobs", JOB, origin="https://evil.example")[0] == 403
    assert fake.calls == []


def test_the_servers_own_origin_is_allowed(server: ApiServer) -> None:
    assert call(server, "GET", "/api/cases", origin=server.origin)[0] == 200


def test_reads_without_an_origin_are_allowed(server: ApiServer) -> None:
    assert call(server, "GET", "/api/health", origin=None)[0] == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:80", "127.0.0.1:1", "localhost:1",
                                  "LOCALHOST", "localhost.", "127.0.0.1.", "[::1]", ""])
def test_unexpected_host_header_is_refused(server: ApiServer, host: str) -> None:
    """DNS-rebinding guard: a name that merely resolves to 127.0.0.1 is refused."""
    if host in ("LOCALHOST", "localhost."):
        host = f"{host}:{server.port}"
    assert call(server, "GET", "/api/health", origin=None, host=host)[0] == 403


def test_preflight_answers_only_allowed_origins(server: ApiServer) -> None:
    ok = http.client.HTTPConnection("127.0.0.1", server.port)
    ok.request("OPTIONS", "/api/jobs", headers={
        "Origin": ALLOWED, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    resp = ok.getresponse()
    resp.read()
    assert resp.status == 204
    assert resp.getheader("Access-Control-Allow-Origin") == ALLOWED
    assert "POST" in (resp.getheader("Access-Control-Allow-Methods") or "")
    bad = http.client.HTTPConnection("127.0.0.1", server.port)
    bad.request("OPTIONS", "/api/jobs", headers={"Origin": "https://evil.example",
                                                 "Access-Control-Request-Method": "POST"})
    resp = bad.getresponse()
    resp.read()
    assert resp.status == 403
    assert resp.getheader("Access-Control-Allow-Origin") is None


def test_responses_are_not_cacheable_or_sniffable(server: ApiServer) -> None:
    _s, headers, _ = call(server, "GET", "/api/cases")
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["content-type"].startswith("application/json")


# ----------------------------------------------------------------------
# Job creation validation
# ----------------------------------------------------------------------


def test_job_body_must_be_json_of_the_right_shape(server: ApiServer, fake: FakeService) -> None:
    assert call(server, "POST", "/api/jobs", JOB, content_type="text/plain")[0] == 415
    assert call(server, "POST", "/api/jobs", JOB, content_type=None)[0] == 415
    assert call(server, "POST", "/api/jobs", b"{not json")[0] == 400
    assert call(server, "POST", "/api/jobs", b"[]")[0] == 400
    assert call(server, "POST", "/api/jobs", b"x" * 5000)[0] == 413
    assert fake.calls == []


def _raw(srv: ApiServer, method: str, path: str, token: str, length: int, body: bytes, pause: float) -> bytes:
    """Send a request over a plain socket and return everything the server sent.

    The headers go first and the body after ``pause``, as ``http.client`` sends
    them. By then the server has answered; if it has also closed, the late body
    makes Windows abort the connection and the response is lost (#129)."""
    head = (
        f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\nOrigin: {ALLOWED}\r\n"
        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {length}\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as sock:
        sock.sendall(head)
        time.sleep(pause)
        if body:
            sock.sendall(body)
            time.sleep(pause)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
        return data


@pytest.mark.parametrize("size", [100, 200_000])
def test_a_response_survives_a_body_the_server_did_not_read(server: ApiServer, size: int) -> None:
    refused = _raw(server, "POST", "/api/jobs", "wrong", size, b"x" * size, 0.3)
    assert refused.startswith(b"HTTP/1.0 401 ") and b"UNAUTHORIZED" in refused
    # Not only refusals: a GET answers without looking for a body.
    unread = _raw(server, "GET", "/api/cases", server.token, size, b"x" * size, 0.3)
    assert unread.startswith(b"HTTP/1.0 200 ") and b"case_01_fifo_wrap" in unread


def test_a_refusal_does_not_wait_for_a_body_that_never_comes(server: ApiServer) -> None:
    start = time.monotonic()
    data = _raw(server, "POST", "/api/jobs", "wrong", 1000, b"", 0)
    assert data.startswith(b"HTTP/1.0 401 ")
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("bad", [
    {"variant": "mutant", "schedule": "directed"},                                  # missing case
    {**JOB, "extra": 1},                                                              # unknown field
    {**JOB, "variant": "other"},
    {**JOB, "schedule": "../../etc/passwd"},
    {**JOB, "schedule": "A" * 100},
    {**JOB, "comparison": "magic"},
    {**JOB, "case_id": "../../../etc"},
    {**JOB, "case_id": "/abs/path/manifest.json"},
    {**JOB, "case_id": "case_01_fifo_wrap/../case_01_fifo_wrap"},
    {**JOB, "manifest": "/etc/passwd"},                                               # the API takes ids, not paths
    {**JOB, "fixture_causal": "x.json"},                                              # fixture mode is CLI-only
    {**JOB, "case_id": 5},
])
def test_invalid_job_requests_are_rejected_without_running(server: ApiServer, fake: FakeService, bad: object) -> None:
    status, body = jcall(server, "POST", "/api/jobs", bad)
    assert status in (400, 404), body
    assert "error" in body
    assert fake.calls == []


def test_unknown_case_is_404_and_unknown_schedule_is_400(server: ApiServer) -> None:
    assert jcall(server, "POST", "/api/jobs", {**JOB, "case_id": "case_99_nothing"})[0] == 404
    assert jcall(server, "POST", "/api/jobs", {**JOB, "schedule": "nonexistent"})[0] == 400


def _copy_case_as(dest: Path, case_id: str) -> Path:
    shutil.copytree(FIFO_DIR, dest)
    manifest = json.loads((dest / "manifest.json").read_text())
    manifest["case_id"] = case_id
    (dest / "manifest.json").write_text(json.dumps(manifest))
    return dest


def test_a_case_directory_outside_the_root_is_never_listed_or_run(root: Path, tmp_path: Path) -> None:
    outside = _copy_case_as(tmp_path / "elsewhere" / "case_77_outside", "case_77_outside")
    (root / "case_77_outside").symlink_to(outside)
    fake = FakeService()
    srv = make_server(root, tmp_path, fake)
    srv.start()
    try:
        ids = [c["case_id"] for c in jcall(srv, "GET", "/api/cases")[1]["cases"]]
        assert ids == ["case_01_fifo_wrap"]
        assert jcall(srv, "POST", "/api/jobs", {**JOB, "case_id": "case_77_outside"})[0] == 404
        assert fake.calls == []
    finally:
        srv.stop()


def test_a_manifest_symlinked_outside_the_root_is_ignored(root: Path, tmp_path: Path) -> None:
    outside = _copy_case_as(tmp_path / "elsewhere" / "case_78_x", "case_78_x")
    inside = root / "case_78_x"
    inside.mkdir()
    (inside / "manifest.json").symlink_to(outside / "manifest.json")
    srv = make_server(root, tmp_path, FakeService())
    srv.start()
    try:
        ids = [c["case_id"] for c in jcall(srv, "GET", "/api/cases")[1]["cases"]]
        assert "case_78_x" not in ids
    finally:
        srv.stop()


def test_a_duplicate_case_id_is_not_silently_replaced(root: Path, tmp_path: Path) -> None:
    _copy_case_as(root / "zz_copy", "case_01_fifo_wrap")
    srv = make_server(root, tmp_path, FakeService())
    srv.start()
    try:
        cases = jcall(srv, "GET", "/api/cases")[1]["cases"]
        assert [c["case_id"] for c in cases] == ["case_01_fifo_wrap"]
        job = create(srv)
        assert srv.get_job(job).case_dir.name == "case_01_fifo_wrap"  # the first, sorted, directory
    finally:
        srv.stop()


def test_only_the_servers_own_origin_is_trusted_by_default(root: Path, tmp_path: Path) -> None:
    srv = ApiServer(ApiConfig(root=root, artifacts=tmp_path / "a"), service_factory=lambda _c: FakeService())
    assert srv.allowed_origins() == {f"http://127.0.0.1:{srv.port}", f"http://localhost:{srv.port}"}
    srv.start()
    try:
        assert call(srv, "GET", "/api/cases", origin="http://localhost:5173")[0] == 403
    finally:
        srv.stop()


# ----------------------------------------------------------------------
# Lifecycle
# ----------------------------------------------------------------------


def test_job_runs_and_result_is_the_run_record(server: ApiServer, fake: FakeService) -> None:
    job = create(server)
    state = wait_state(server, job, {"finished"})
    assert state["case_id"] == "case_01_fifo_wrap" and state["variant"] == "mutant"
    status, record = jcall(server, "GET", f"/api/jobs/{job}/result")
    assert status == 200
    assert record["record"] == "waveroot-track-c-run" and record["status"] == "pass"
    assert fake.calls == [("mutant", "directed")]


def test_result_before_completion_is_409_and_unknown_jobs_are_404(root: Path, tmp_path: Path) -> None:
    fake = FakeService(block=True)
    srv = make_server(root, tmp_path, fake)
    srv.start()
    try:
        job = create(srv)
        assert fake.started.wait(10)
        assert jcall(srv, "GET", f"/api/jobs/{job}/result")[0] == 409
        assert jcall(srv, "GET", "/api/jobs/" + "0" * 32)[0] == 404
        assert jcall(srv, "GET", "/api/jobs/not-an-id")[0] == 404
        assert jcall(srv, "POST", "/api/jobs/" + "0" * 32 + "/cancel", {})[0] == 404
        jcall(srv, "POST", f"/api/jobs/{job}/cancel", {})
        wait_state(srv, job, {"cancelled", "finished"})
    finally:
        srv.stop()


def test_cancel_sets_the_services_cancel_event(root: Path, tmp_path: Path) -> None:
    fake = FakeService(block=True)
    srv = make_server(root, tmp_path, fake)
    srv.start()
    try:
        job = create(srv)
        assert fake.started.wait(10)
        status, body = jcall(srv, "POST", f"/api/jobs/{job}/cancel", {})
        assert status == 202 and body["state"] in {"cancelling", "cancelled"}
        final = wait_state(srv, job, {"cancelled"})
        assert final["state"] == "cancelled"
        status, record = jcall(srv, "GET", f"/api/jobs/{job}/result")
        assert status == 200 and record["status"] == "error"
        assert [d["code"] for d in record["diagnostics"]] == ["CANCELLED"]
        assert jcall(srv, "POST", f"/api/jobs/{job}/cancel", {})[0] == 409  # already over
    finally:
        srv.stop()


def test_a_queued_job_can_be_cancelled_before_it_starts(root: Path, tmp_path: Path) -> None:
    fake = FakeService(block=True)
    srv = make_server(root, tmp_path, fake, max_concurrent=1)
    srv.start()
    try:
        first = create(srv)
        assert fake.started.wait(10)
        second = create(srv)
        assert jcall(srv, "GET", f"/api/jobs/{second}")[1]["state"] == "queued"
        assert jcall(srv, "POST", f"/api/jobs/{second}/cancel", {})[0] == 202
        wait_state(srv, second, {"cancelled"})
        jcall(srv, "POST", f"/api/jobs/{first}/cancel", {})
        wait_state(srv, first, {"cancelled"})
        assert len(fake.calls) == 1  # the queued job never reached the service
        assert jcall(srv, "GET", f"/api/jobs/{second}/result")[0] == 409
    finally:
        srv.stop()


def test_an_internal_failure_is_reported_without_leaking_details(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Boom(FakeService):
        def analyze(self, *a: Any, **k: Any) -> AnalysisOutcome:
            raise RuntimeError(f"secret path {root}")

    srv = make_server(root, tmp_path, Boom())
    srv.start()
    try:
        job = create(srv)
        state = wait_state(srv, job, {"failed"})
        assert state["state"] == "failed"
        assert str(root) not in json.dumps(state)
        assert jcall(srv, "GET", f"/api/jobs/{job}/result")[0] == 409
        assert any("secret path" in r.exc_text for r in caplog.records if r.exc_text)  # logged server-side
    finally:
        srv.stop()


def test_old_finished_jobs_are_evicted(root: Path, tmp_path: Path) -> None:
    srv = make_server(root, tmp_path, FakeService(), max_jobs=3)
    srv.start()
    try:
        ids = []
        for _ in range(5):
            job = create(srv)
            wait_state(srv, job, {"finished"})
            ids.append(job)
        assert jcall(srv, "GET", f"/api/jobs/{ids[0]}")[0] == 404
        assert jcall(srv, "GET", f"/api/jobs/{ids[-1]}")[0] == 200
    finally:
        srv.stop()


def test_stopping_the_server_cancels_running_jobs(root: Path, tmp_path: Path) -> None:
    fake = FakeService(block=True)
    srv = make_server(root, tmp_path, fake)
    srv.start()
    job = create(srv)
    assert fake.started.wait(10)
    started = time.monotonic()
    srv.stop()
    assert time.monotonic() - started < 10
    assert srv.get_job(job).cancel.is_set()
    assert srv.get_job(job).state == "cancelled"


# ----------------------------------------------------------------------
# Source retrieval
# ----------------------------------------------------------------------


@pytest.fixture
def source_server(root: Path, tmp_path: Path) -> Iterator[tuple[ApiServer, Path]]:
    """A job whose report declares one source; the file sits under the case dir."""
    target = root / "case_01_fifo_wrap" / "tests" / "fixtures" / "mock_fifo_wrap.sv"
    target.parent.mkdir(parents=True)
    shutil.copy(MOCK_SOURCE, target)
    srv = make_server(root, tmp_path, FakeService(causal=True))
    srv.start()
    yield srv, target
    srv.stop()


def finished_job(srv: ApiServer) -> str:
    job = create(srv)
    wait_state(srv, job, {"finished"})
    return job


def test_source_is_served_by_id_when_its_hash_matches(source_server: tuple[ApiServer, Path]) -> None:
    srv, _ = source_server
    job = finished_job(srv)
    status, headers, data = call(srv, "GET", f"/api/jobs/{job}/sources/fifo-src")
    assert status == 200
    assert hashlib.sha256(data).hexdigest() == "76726bf96aaae9b4a04de3777d660e2f31993a2807a098e8863d6b894b9bbed0"
    assert headers["content-type"].startswith("text/plain")


def test_source_with_a_different_hash_is_refused(source_server: tuple[ApiServer, Path]) -> None:
    srv, target = source_server
    job = finished_job(srv)
    target.write_text(target.read_text() + "// edited after the report\n")
    status, body = jcall(srv, "GET", f"/api/jobs/{job}/sources/fifo-src")
    assert status == 409
    assert body["error"]["code"] == "SOURCE_HASH_MISMATCH"


def test_only_sources_declared_by_the_report_are_served(source_server: tuple[ApiServer, Path]) -> None:
    srv, _ = source_server
    job = finished_job(srv)
    for source_id in ("other", "..", "%2e%2e", "fifo-src/..", "rtl%2fcorrect%2ffifo.sv"):
        assert call(srv, "GET", f"/api/jobs/{job}/sources/{source_id}")[0] == 404, source_id


def test_a_source_symlinked_outside_the_case_directory_is_refused(
    source_server: tuple[ApiServer, Path], tmp_path: Path
) -> None:
    srv, target = source_server
    job = finished_job(srv)
    outside = tmp_path / "outside.sv"
    shutil.copy(MOCK_SOURCE, outside)  # same bytes, so only the location is wrong
    target.unlink()
    target.symlink_to(outside)
    assert call(srv, "GET", f"/api/jobs/{job}/sources/fifo-src")[0] == 404


def test_a_job_without_a_causal_report_serves_no_sources(server: ApiServer) -> None:
    job = finished_job(server)
    assert call(server, "GET", f"/api/jobs/{job}/sources/fifo-src")[0] == 404


# ----------------------------------------------------------------------
# Integration: real simulator
# ----------------------------------------------------------------------


@pytest.mark.integration
class TestRealJobs:
    @pytest.fixture(autouse=True)
    def _require_verilator(self) -> None:
        if shutil.which("verilator") is None:
            pytest.fail("the FIFO benchmark requires Verilator (hard gate, not a skip)")

    def test_a_real_job_produces_the_documented_failure(self, tmp_path: Path) -> None:
        srv = ApiServer(ApiConfig(root=REPO / "benchmarks", artifacts=tmp_path, extra_origins=(ALLOWED,)))
        srv.start()
        try:
            job = create(srv)
            wait_state(srv, job, {"finished"}, timeout=240)
            status, record = jcall(srv, "GET", f"/api/jobs/{job}/result")
            assert status == 200 and record["status"] == "fail"
            assert record["comparison_adapter"]["kind"] == "analysis"
            failure = record["comparisons"]["cycle"]["failure"]
            assert failure["signal_path"] == record["run"]["trace_scope_prefix"] + "tb.dut.full"
            assert failure["observation"]["time_ps"] == "55000"
            assert not Path(record["run"]["run_dir"]).is_absolute()
        finally:
            srv.stop()

    def test_serve_with_a_relative_artifacts_dir_builds(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The documented `serve` uses the relative default artifacts/runs."""
        monkeypatch.chdir(tmp_path)
        srv = ApiServer(ApiConfig(root=REPO / "benchmarks", artifacts=Path("artifacts/runs"), extra_origins=(ALLOWED,)))
        srv.start()
        try:
            job = create(srv)
            wait_state(srv, job, {"finished"}, timeout=240)
            record = jcall(srv, "GET", f"/api/jobs/{job}/result")[1]
            assert record["status"] == "fail", record["diagnostics"]
            assert str(tmp_path) not in json.dumps(record) and str(REPO) not in json.dumps(record)
        finally:
            srv.stop()

    def test_cancelling_kills_the_simulator_process_group(self, tmp_path: Path) -> None:
        from tests.track_c.test_runner import processes_mentioning

        srv = ApiServer(ApiConfig(root=REPO / "benchmarks", artifacts=tmp_path, extra_origins=(ALLOWED,)))
        srv.start()
        try:
            job = create(srv)
            end = time.monotonic() + 60
            while time.monotonic() < end and not processes_mentioning(str(tmp_path)):
                time.sleep(0.05)
            assert processes_mentioning(str(tmp_path)), "the build never started"
            assert jcall(srv, "POST", f"/api/jobs/{job}/cancel", {})[0] == 202
            wait_state(srv, job, {"cancelled"}, timeout=60)
            time.sleep(0.5)
            assert processes_mentioning(str(tmp_path)) == []
        finally:
            srv.stop()
