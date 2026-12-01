"""Phase 10 secret & local-access hardening: masking formats, raw response, cloud models, backup retention,
API token, data-directory ACL. Each test pins one finding from the phase 9 security review."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import read_session, write_session
from app.models import Project, RepairProposal
from app.services.ai.prompt import build_prompt
from app.services.ai.providers import AIError, OllamaProvider
from app.services.analysis.secrets import redact, scan_secrets
from app.services.maintenance import apply_retention
from tests.test_ai import FIX, FakeProvider, _propose, ai_client  # noqa: F401 - fixture
from tests.test_api_projects import client  # noqa: F401 - fixture

V = "Hunter2Secret99xq"
MASKING_CASES = [
    ("yaml", f"db:\n  password: {V}\n", V),
    ("dotenv", f"DB_PASSWORD={V}\n", V),
    ("ini-aws", f"aws_secret_access_key = {V}kLm9\n", V + "kLm9"),
    ("ado-net", f"Server=sql;Database=x;Password={V};Trusted=no\n", V),
    ("appsettings", f'{{"ConnectionStrings": {{"Db": "Server=sql;Password={V};"}}}}\n', V),
    ("azure-accountkey", f"DefaultEndpointsProtocol=https;AccountKey={V}AbCd==;EndpointSuffix=core\n", V + "AbCd=="),
    ("pem-body", "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo\nABCDEFGHIJKLMNOPQRSTUVWXYZabcdef\n"
                 "-----END RSA PRIVATE KEY-----\n", "MIIEpAIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo"),
    ("bearer", f"Authorization: Bearer {V}AbCdEfGh\n", V + "AbCdEfGh"),
    ("quoted-assign", f'db_password = "{V}"\n', V),
]


@pytest.mark.parametrize(("name", "text", "secret"), MASKING_CASES, ids=[c[0] for c in MASKING_CASES])
def test_redact_masks_every_common_secret_format(name: str, text: str, secret: str) -> None:
    assert secret not in redact(text, set())


def test_prompt_built_from_yaml_file_contains_no_plaintext() -> None:
    file_text = f"db:\n  password: {V}\n"
    prompt = build_prompt(path="cfg.yaml", file_text=file_text, line=None, issue="x", instruction="fix")
    assert V not in prompt


def test_builtin_scan_detects_unquoted_password_assignment(tmp_path: Path) -> None:
    from app.services.analysis.base import load_sources
    from app.services.fswalk import walk

    (tmp_path / "app.env").write_text(f"DB_PASSWORD={V}\n", encoding="utf-8")
    index = load_sources(tmp_path, walk(tmp_path), 1_000_000)
    findings, values = scan_secrets(index)
    assert any(f.rule_id == "unquoted-secret-assignment" for f in findings) and V in values


def test_unquoted_rule_ignores_code_and_short_words(tmp_path: Path) -> None:
    from app.services.analysis.base import load_sources
    from app.services.fswalk import walk

    code = "tokenizer = Tokenizer(x)\napi_key = config.API_KEY\npassword = None\n"
    (tmp_path / "m.py").write_text(code, encoding="utf-8")
    index = load_sources(tmp_path, walk(tmp_path), 1_000_000)
    findings, _ = scan_secrets(index)
    assert findings == []


def test_raw_model_response_is_masked_before_storage(ai_client) -> None:  # noqa: F811
    c, pid, repo = ai_client
    leaked = "Xk9vR3kLp0xW2mNq"
    response = dict(FIX, root_cause=f"the config has password: {leaked}")
    p = _propose(c, pid, FakeProvider(json.dumps(response)))
    assert p["status"] == "validated", p
    with read_session() as s:
        raw = s.get(RepairProposal, p["id"]).raw_response
    assert raw is not None and leaked not in raw


# ---- Ollama cloud models -------------------------------------------------------------------------

def _ollama(handler, *, allow_cloud: bool, model: str = "llama3.1:8b") -> OllamaProvider:
    return OllamaProvider("http://127.0.0.1:11434", model, 5, httpx.MockTransport(handler), allow_cloud=allow_cloud)


def test_cloud_suffix_model_refused_without_any_request() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, json={})

    with pytest.raises(AIError, match="雲端"):
        _ollama(handler, allow_cloud=False, model="gpt-oss:20b-cloud").generate("x")
    assert seen == []


def test_remote_model_detected_via_show_refused() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/api/show":
            return httpx.Response(200, json={"remote_host": "https://ollama.com", "remote_model": "x"})
        return httpx.Response(200, json={"response": json.dumps(FIX)})

    with pytest.raises(AIError, match="雲端"):
        _ollama(handler, allow_cloud=False).generate("x")
    assert "/api/generate" not in seen


def test_cloud_model_allowed_only_with_explicit_opt_in() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/show":
            return httpx.Response(200, json={"remote_host": "https://ollama.com"})
        return httpx.Response(200, json={"response": "ok"})

    assert _ollama(handler, allow_cloud=True).generate("x") == "ok"


def test_local_model_is_not_flagged() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/show":
            return httpx.Response(200, json={"modelfile": "FROM llama3.1", "details": {}})
        return httpx.Response(200, json={"response": "ok"})

    assert _ollama(handler, allow_cloud=False).generate("x") == "ok"


# ---- backup retention ----------------------------------------------------------------------------

def test_retention_removes_expired_repair_backups(db: Path, settings: Settings, tmp_path: Path) -> None:
    old = (datetime.now(UTC) - timedelta(days=400)).replace(tzinfo=None)
    backup = settings.backups_dir / "repairs" / "7"
    (backup).mkdir(parents=True)
    (backup / "clamp.py").write_bytes(b"original secret=Zq8vR2kLm9Xw4TnB7pQs\n")
    with write_session() as s:
        p = Project(name="p", path=str(tmp_path), path_key="p")
        s.add(p)
        s.flush()
        s.add(RepairProposal(id=7, project_id=p.id, provider="x", status="applied", applied_at=old,
                             created_at=old, backup_path=str(backup)))
    apply_retention(settings)
    assert not backup.exists()
    with read_session() as s:
        assert s.get(RepairProposal, 7).backup_path is None


def test_retention_keeps_recent_applied_backup(db: Path, settings: Settings, tmp_path: Path) -> None:
    backup = settings.backups_dir / "repairs" / "8"
    backup.mkdir(parents=True)
    (backup / "a.py").write_text("x", encoding="utf-8")
    with write_session() as s:
        p = Project(name="p", path=str(tmp_path), path_key="p")
        s.add(p)
        s.flush()
        s.add(RepairProposal(id=8, project_id=p.id, provider="x", status="applied",
                             applied_at=datetime.now(UTC).replace(tzinfo=None), backup_path=str(backup)))
    apply_retention(settings)
    assert backup.exists()


# ---- API access token ----------------------------------------------------------------------------

def test_api_rejects_requests_without_token(client: TestClient) -> None:  # noqa: F811
    bare = TestClient(client.app, base_url="http://127.0.0.1")
    with bare as c:
        assert c.get("/api/projects").status_code == 401
        assert c.get("/api/health").status_code == 200  # health stays open (version only)
        assert c.get("/api/projects", headers={"X-AISECC-Token": "wrong"}).status_code == 401


def test_api_accepts_token(client: TestClient) -> None:  # noqa: F811
    assert client.get("/api/projects").status_code == 200  # fixture client carries the token


# ---- data directory ACL --------------------------------------------------------------------------

@pytest.mark.skipif(not Path(r"C:\Windows\System32\icacls.exe").exists(), reason="Windows-only ACL check")
def test_install_script_restricts_data_acl_to_owner(tmp_path: Path) -> None:
    import os

    script = (Path(__file__).resolve().parents[2] / "install.ps1").read_text(encoding="utf-8-sig")
    line = next((ln.strip() for ln in script.splitlines() if ln.strip().startswith("icacls $DataDir")), None)
    assert line, "install.ps1 must restrict the data directory ACL"
    target = tmp_path / "data"
    target.mkdir()
    # Execute install.ps1's own icacls line against a scratch directory (never the real data dir).
    ps = (f"$DataDir = '{target}'; $env:USERNAME = '{os.environ['USERNAME']}'; "
          + line.replace("$env:USERNAME", "$env:USERNAME"))
    run = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    acl = subprocess.run(["icacls", str(target)], capture_output=True, text=True).stdout.lower()
    for broad in ("authenticated users", "everyone", "\\users:"):
        assert broad not in acl, acl
