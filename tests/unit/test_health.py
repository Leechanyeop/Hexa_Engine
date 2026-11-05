from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import create_app


def test_health_returns_common_envelope():
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, app_env="dev")

    response = TestClient(app).get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"data": {"status": "ok", "env": "dev"}, "error": None}
