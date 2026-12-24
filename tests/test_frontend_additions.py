from fastapi.testclient import TestClient

from app.main import app


def test_stop_suggestions_resolve_common_typo():
    with TestClient(app) as client:
        response=client.get("/stops/suggest",params={"q":"roopena agraha"})
    assert response.status_code==200
    suggestions=response.json()["suggestions"]
    assert suggestions
    assert suggestions[0]["name"]=="Roopena Agrahara"


def test_vite_development_origin_has_limited_cors_access():
    with TestClient(app) as client:
        response=client.options("/journeys",headers={
            "Origin":"http://localhost:5173",
            "Access-Control-Request-Method":"POST",
            "Access-Control-Request-Headers":"content-type",
        })
    assert response.status_code==200
    assert response.headers["access-control-allow-origin"]=="http://localhost:5173"
    assert response.headers.get("access-control-allow-credentials") is None
