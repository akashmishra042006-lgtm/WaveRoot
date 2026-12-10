"""P3C-04: the cluster store (src/app/cluster_store.py) and the cluster routes
of the local API (src/app/api.py).

The stored report is the hand-authored contract fixture
``tests/fixtures/cluster/mock_cluster_report.json``, and the representative
reports written into the artifacts root are the mock FIFO causal report. These
tests cover storage, access control and path containment; they say nothing
about clustering quality.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from src.app import api as api_module
from src.app.api import ApiConfig, ApiServer
from src.app.cluster_store import (
    BranchHead,
    ClusterStoreError,
    list_branches,
    load_latest,
    pointer_file,
    report_file,
    save_cluster_report,
)
from src.cluster.contracts import ClusterReport
from src.contracts import load_mock_fixture
from tests.track_c.test_api import ALLOWED, MOCK_FIXTURE, FakeService, call, jcall

REPO = Path(__file__).resolve().parents[2]
CLUSTER_FIXTURE = REPO / "tests" / "fixtures" / "cluster" / "mock_cluster_report.json"
FIFO_SIG = "6d7b64f593559025"
SKID_SIG = "295e18c41382e6da"
TIMEOUT_SIG = "7beb139604852ae8"


def mock_report(**changes: object) -> ClusterReport:
    report = ClusterReport.model_validate_json(CLUSTER_FIXTURE.read_text())
    return report.model_copy(update=changes) if changes else report


@pytest.fixture
def artifacts(tmp_path: Path) -> Path:
    """An artifacts root holding each root-cause cluster's representative report."""
    root = tmp_path / "regression"
    causal = load_mock_fixture(MOCK_FIXTURE).report.model_dump_json(indent=2)
    for cluster in mock_report().clusters:
        if cluster.representative_report_path is not None:
            path = root / cluster.representative_report_path
            path.parent.mkdir(parents=True)
            path.write_text(causal)
    return root


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def server(tmp_path: Path, state: Path) -> Iterator[ApiServer]:
    bench = tmp_path / "benchmarks"
    bench.mkdir()
    config = ApiConfig(root=bench, artifacts=tmp_path / "work", extra_origins=(ALLOWED,), state_dir=state)
    srv = ApiServer(config, service_factory=lambda _c: FakeService())
    srv.start()
    yield srv
    srv.stop()


# ----------------------------------------------------------------------
# Store
# ----------------------------------------------------------------------


def test_store_round_trip_and_latest_pointer(state: Path, artifacts: Path) -> None:
    assert load_latest(state, "main") is None and list_branches(state) == []
    first = mock_report()
    path = save_cluster_report(state, first, artifacts)
    assert path == state / "clusters" / "nightly-2026-12-07.json"
    assert (state / "clusters" / "latest-main.json").is_file()
    stored = load_latest(state, "main")
    assert stored is not None
    assert stored.report == first and stored.raw == path.read_bytes()
    assert stored.artifacts_root == artifacts.resolve()

    second = mock_report(run_id="nightly-2026-12-08", created_at_utc="2026-12-08T06:00:00Z")
    save_cluster_report(state, second, artifacts)
    latest = load_latest(state, "main")
    assert latest is not None and latest.report.run_id == "nightly-2026-12-08"
    assert path.exists()  # earlier runs are kept
    assert not [p.name for p in (state / "clusters").iterdir() if p.name.startswith(".")]  # no temp files left
    assert list_branches(state) == [BranchHead("main", "nightly-2026-12-08", "2026-12-08T06:00:00Z")]


def test_a_new_state_dir_is_private_and_ignored_by_git(tmp_path: Path, artifacts: Path) -> None:
    """Reports name design files and quote RTL statements: a `.waveroot/` the
    store creates in a user's project is 0700, kept out of their git by a `*`
    .gitignore, and holds 0600 files."""
    state = tmp_path / "project" / ".waveroot"
    path = save_cluster_report(state, mock_report(), artifacts)
    if os.name == "posix":
        assert state.stat().st_mode & 0o777 == 0o700
    assert (state / ".gitignore").read_text().splitlines()[-1] == "*"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_each_branch_keeps_its_own_latest(state: Path, artifacts: Path) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    save_cluster_report(state, mock_report(run_id="feature-run", branch="feature/fifo"), artifacts)
    save_cluster_report(state, mock_report(run_id="local-run", branch=None), artifacts)
    assert (state / "clusters" / "latest-feature%2Ffifo.json").is_file()
    assert (state / "clusters" / "latest.json").is_file()
    main = load_latest(state, "main")
    assert main is not None and main.report.run_id == "nightly-2026-12-07"  # not replaced by the feature run
    feature = load_latest(state, "feature/fifo")
    assert feature is not None and feature.report.run_id == "feature-run"
    unnamed = load_latest(state, None)
    assert unnamed is not None and unnamed.report.run_id == "local-run"
    assert [h.branch for h in list_branches(state)] == [None, "feature/fifo", "main"]


@pytest.mark.parametrize("run_id", ["..", ".hidden", "a:b", "latest", "latest-main", "x" * 201])
def test_run_ids_that_cannot_be_file_names_are_refused(state: Path, run_id: str) -> None:
    with pytest.raises(ClusterStoreError, match="cannot name a stored report"):
        report_file(state, run_id)


@pytest.mark.parametrize("branch", ["", "b" * 200])
def test_branches_that_cannot_name_a_pointer_are_refused(state: Path, branch: str) -> None:
    with pytest.raises(ClusterStoreError, match="cannot name a pointer file"):
        pointer_file(state, branch)


def test_missing_artifacts_root_is_refused(state: Path, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        save_cluster_report(state, mock_report(), tmp_path / "absent")
    assert load_latest(state, "main") is None


@pytest.mark.parametrize("damage", [
    "pointer_json", "pointer_fields", "pointer_branch", "report_contract", "report_missing", "run_mismatch",
])
def test_damaged_store_is_an_error_not_an_empty_store(state: Path, artifacts: Path, damage: str) -> None:
    path = save_cluster_report(state, mock_report(), artifacts)
    pointer = state / "clusters" / "latest-main.json"
    fields = json.loads(pointer.read_text())
    if damage == "pointer_json":
        pointer.write_text("{")
    elif damage == "pointer_fields":
        pointer.write_text(json.dumps({"run_id": "nightly-2026-12-07"}))
    elif damage == "pointer_branch":
        pointer.write_text(json.dumps({**fields, "branch": "other"}))
    elif damage == "report_contract":
        data = json.loads(path.read_text())
        data["clusters"][0]["blast_radius"] = 99
        path.write_text(json.dumps(data))
    elif damage == "report_missing":
        path.unlink()
    else:  # the pointer names a run whose file holds another run
        other = save_cluster_report(state, mock_report(run_id="other"), artifacts)
        path.write_bytes(other.read_bytes())
        pointer.write_text(json.dumps(fields))
    with pytest.raises(ClusterStoreError):
        load_latest(state, "main")
    if damage.startswith("pointer"):
        with pytest.raises(ClusterStoreError):
            list_branches(state)  # a damaged pointer is reported, not dropped from the list


# ----------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------

ROUTES = ["/api/clusters/latest", f"/api/clusters/{FIFO_SIG}/representative"]


def test_no_stored_report_is_404(server: ApiServer) -> None:
    for route in ROUTES:
        status, body = jcall(server, "GET", route)
        assert status == 404 and body["error"]["code"] == "NO_CLUSTER_REPORT"


def test_latest_serves_the_stored_report_byte_for_byte(server: ApiServer, state: Path, artifacts: Path) -> None:
    path = save_cluster_report(state, mock_report(), artifacts)
    status, headers, data = call(server, "GET", "/api/clusters/latest")
    assert status == 200 and data == path.read_bytes()
    assert headers["content-type"] == "application/json" and headers["cache-control"] == "no-store"
    assert headers["access-control-allow-origin"] == ALLOWED


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("auth", [None, "Bearer wrong-token-wrong-token-wrong-token-xx", "Basic abc"])
def test_cluster_routes_require_the_token(
    server: ApiServer, state: Path, artifacts: Path, route: str, auth: str | None
) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    status, headers, data = call(server, "GET", route, token=None, authorization=auth)
    assert status == 401 and json.loads(data)["error"]["code"] == "UNAUTHORIZED"
    assert headers["www-authenticate"] == "Bearer"
    assert b"Hand-authored" not in data and b"causal" not in data


@pytest.mark.parametrize("route", ROUTES)
def test_cluster_routes_keep_the_host_and_origin_guards(
    server: ApiServer, state: Path, artifacts: Path, route: str
) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    assert call(server, "GET", route, host="evil.example:80")[0] == 403
    assert call(server, "GET", route, origin="https://evil.example")[0] == 403
    assert call(server, "GET", route, origin=None)[0] == 200  # programs without Origin may read


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_cluster_routes_are_read_only(server: ApiServer, state: Path, artifacts: Path, route: str, method: str) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    status, _h, _d = call(server, method, route, {})
    assert status == 405


def test_representative_serves_the_linked_report(server: ApiServer, state: Path, artifacts: Path) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    status, body = jcall(server, "GET", f"/api/clusters/{SKID_SIG}/representative")
    assert status == 200
    assert body == json.loads((artifacts / "case_02_axi_skid/seed_2001/causal_report.json").read_text())
    assert str(artifacts.resolve()) not in json.dumps(body)


def test_representative_lookups_that_fail(server: ApiServer, state: Path, artifacts: Path) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    status, body = jcall(server, "GET", "/api/clusters/22fc53b24c6f625d/representative")
    assert status == 404 and body["error"]["code"] == "UNKNOWN_CLUSTER"  # a merged id is not a cluster
    status, body = jcall(server, "GET", f"/api/clusters/{TIMEOUT_SIG}/representative")
    assert status == 404 and body["error"]["code"] == "NO_REPRESENTATIVE_REPORT"
    for bad in ("6D7B64F593559025", "6d7b64f59355902", "../latest", "6d7b64f593559025/../x"):
        assert call(server, "GET", f"/api/clusters/{bad}/representative")[0] == 404


def test_representative_stays_inside_the_artifacts_root(
    server: ApiServer, state: Path, artifacts: Path, tmp_path: Path
) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    target = artifacts / "case_01_fifo_wrap/seed_1001/causal_report.json"
    secret = tmp_path / "outside.json"
    secret.write_text(json.dumps({"secret": True}))
    target.unlink()
    target.symlink_to(secret)
    status, _h, data = call(server, "GET", f"/api/clusters/{FIFO_SIG}/representative")
    assert status == 404 and json.loads(data)["error"]["code"] == "REPORT_UNAVAILABLE"
    assert b"secret" not in data and str(tmp_path).encode() not in data
    target.unlink()  # missing file: same answer
    assert call(server, "GET", f"/api/clusters/{FIFO_SIG}/representative")[0] == 404


def test_representative_that_is_not_json_or_too_large(
    server: ApiServer, state: Path, artifacts: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    target = artifacts / "case_01_fifo_wrap/seed_1001/causal_report.json"
    route = f"/api/clusters/{FIFO_SIG}/representative"
    target.write_text("[1, 2]")
    status, body = jcall(server, "GET", route)
    assert status == 422 and body["error"]["code"] == "REPORT_INVALID"
    target.write_text("not json")
    assert jcall(server, "GET", route)[0] == 422
    target.write_text(json.dumps({"x": "y" * 100}))
    monkeypatch.setattr(api_module, "MAX_REPRESENTATIVE_BYTES", 50)
    status, body = jcall(server, "GET", route)
    assert status == 413 and body["error"]["code"] == "REPORT_TOO_LARGE"


def test_damaged_store_is_409_without_server_paths(server: ApiServer, state: Path, artifacts: Path) -> None:
    path = save_cluster_report(state, mock_report(), artifacts)
    path.write_text("{}")
    for route in ROUTES:
        status, _h, data = call(server, "GET", route)
        assert status == 409 and json.loads(data)["error"]["code"] == "CLUSTER_STORE_INVALID"
        assert str(state).encode() not in data


def test_branches_route_lists_each_branchs_latest(server: ApiServer, state: Path, artifacts: Path) -> None:
    assert jcall(server, "GET", "/api/clusters/branches") == (200, {"branches": []})
    save_cluster_report(state, mock_report(), artifacts)
    save_cluster_report(state, mock_report(run_id="feature-run", branch="feature/fifo"), artifacts)
    status, body = jcall(server, "GET", "/api/clusters/branches")
    assert status == 200 and body == {"branches": [
        {"branch": "feature/fifo", "run_id": "feature-run", "created_at_utc": "2026-12-07T06:00:00Z"},
        {"branch": "main", "run_id": "nightly-2026-12-07", "created_at_utc": "2026-12-07T06:00:00Z"},
    ]}
    assert str(artifacts.resolve()) not in json.dumps(body)
    assert call(server, "GET", "/api/clusters/branches", token=None)[0] == 401
    assert call(server, "GET", "/api/clusters/branches?branch=main")[0] == 400


def test_several_branches_need_an_explicit_branch(server: ApiServer, state: Path, artifacts: Path) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    save_cluster_report(state, mock_report(run_id="feature-run", branch="feature/fifo"), artifacts)
    for route in ROUTES:
        status, body = jcall(server, "GET", route)
        assert status == 400 and body["error"]["code"] == "BRANCH_REQUIRED"  # never guessed
    status, _h, data = call(server, "GET", "/api/clusters/latest?branch=feature%2Ffifo")
    assert status == 200 and json.loads(data)["run_id"] == "feature-run"
    status, _h, data = call(server, "GET", "/api/clusters/latest?branch=main")
    assert status == 200 and json.loads(data)["run_id"] == "nightly-2026-12-07"
    status, body = jcall(server, "GET", f"/api/clusters/{FIFO_SIG}/representative?branch=main")
    assert status == 200 and body["status"] == "fail"
    status, body = jcall(server, "GET", "/api/clusters/latest?branch=nope")
    assert status == 404 and body["error"]["code"] == "NO_CLUSTER_REPORT"


def test_empty_branch_selects_runs_without_one(server: ApiServer, state: Path, artifacts: Path) -> None:
    save_cluster_report(state, mock_report(run_id="local-run", branch=None), artifacts)
    for query in ("", "?branch="):
        status, _h, data = call(server, "GET", f"/api/clusters/latest{query}")
        assert status == 200 and json.loads(data)["run_id"] == "local-run"


@pytest.mark.parametrize("query", ["?branch=a&branch=b", "?other=1", "?branch=main&x=1", "?branch", "?branch=%ff"])
def test_malformed_branch_queries_are_refused(server: ApiServer, state: Path, artifacts: Path, query: str) -> None:
    save_cluster_report(state, mock_report(), artifacts)
    for route in ROUTES:
        status, body = jcall(server, "GET", route + query)
        assert status == 400 and body["error"]["code"] == "BAD_REQUEST", (route, query, body)
