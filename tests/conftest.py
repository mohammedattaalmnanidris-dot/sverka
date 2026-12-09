import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.sources import OzonClient  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh demo sources in a temp folder + an Ozon client wired to the in-process mock API."""
    work = tmp_path / "w"
    (work / "scripts").mkdir(parents=True)
    (work / "mock").mkdir()
    shutil.copy(ROOT / "scripts" / "make_samples.py", work / "scripts")
    subprocess.run([sys.executable, str(work / "scripts" / "make_samples.py")], check=True, capture_output=True)
    import mock.ozon_mock as m
    monkeypatch.setattr(m, "DATA", work / "mock" / "ozon_data.json")
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 's.db'}",
                   onec_export_path=work / "samples" / "1c_export.csv",
                   wms_database_url=f"sqlite:///file:{(work / 'samples' / 'wms.db').as_posix()}?mode=ro&uri=true",
                   approver_ids=frozenset({111}), notify_chat_ids=frozenset({222}),
                   reports_dir=tmp_path / "reports", log_dir=tmp_path / "logs", apply_enabled=True)
    ozon = OzonClient("http://ozon", "cid", "key", backoff=0)
    ozon.http = TestClient(m.app, base_url="http://ozon", headers={"Client-Id": "cid", "Api-Key": "key"})
    return cfg, ozon, work
