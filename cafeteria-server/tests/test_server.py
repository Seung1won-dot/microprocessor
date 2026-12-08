"""서버의 계산 함수와 접근 제한 테스트. 실행: cd cafeteria-server && python -m pytest -q

카메라·라즈베리파이 없이 돈다. 토큰은 환경변수로, DB 는 임시 폴더로 바꿔서 실제 기록을 건드리지 않는다.
"""

import os
import sys
import tempfile

import pytest

# server 를 import 하는 순간 토큰을 읽고 DB 를 만든다. 그 전에 시험용 값으로 바꿔 둔다.
os.environ["CAFETERIA_TOKEN"] = "test-token"
os.environ["CAFETERIA_DB"] = os.path.join(tempfile.mkdtemp(prefix="cafeteria-test-"), "counts.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402


@pytest.fixture(autouse=True)
def temp_files(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB", str(tmp_path / "counts.db"))
    monkeypatch.setattr(server, "STATE_PATH", str(tmp_path / "state_latest.json"))
    monkeypatch.setattr(server, "ZONE_SEATS_PATH", str(tmp_path / "zone_seats.json"))
    monkeypatch.setattr(server, "_cache", {})


# ----- 혼잡 단계 -----
@pytest.mark.parametrize("ratio, level", [
    (1.0, "여유"), (0.3, "여유"),        # 남은 좌석 30% 이상
    (0.29, "보통"), (0.1, "보통"),       # 10% 이상 30% 미만
    (0.09, "혼잡"), (0.0, "혼잡"),       # 10% 미만
])
def test_level_from_ratio_boundaries(ratio, level):
    assert server.level_from_ratio(ratio) == level


def test_slot_of_rounds_down_to_15_minutes():
    assert server.slot_of("11:00") == "11:00"
    assert server.slot_of("11:14") == "11:00"
    assert server.slot_of("11:15") == "11:15"
    assert server.slot_of("12:59") == "12:45"


# ----- 구역 상태 -----
def test_zone_status_uses_larger_of_tables_and_people():
    # 좌석 40 중 빈 좌석 30 → 테이블 기준 사용 10석. 사람은 25명 → 사용 좌석은 25
    out = server.zone_status("cam1", {"seats": 40, "free_seats": 30, "people": 25})
    assert out["used_seats"] == 25
    assert out["free_pct"] == 38
    assert out["level"] == "여유"
    assert out["label"] == "오른쪽 구역"


def test_zone_status_never_goes_negative_when_people_exceed_seats():
    out = server.zone_status("cam2", {"seats": 20, "free_seats": 0, "people": 35})
    assert out["free_pct"] == 0
    assert out["level"] == "혼잡"


def test_zone_status_without_seats_has_no_level():
    out = server.zone_status("cam4", {"people": 5})
    assert out["label"] == "키오스크 줄"
    assert "level" not in out


# ----- 테이블 상태 변화 -----
def test_table_changes_reports_only_changes():
    prev = {"tables": {"t1": {"st": "empty"}, "t2": {"st": "occupied"}, "t3": {"st": "occupied"}}}
    cur = {"tables": {
        "t1": {"st": "occupied", "n": 2, "zone": "cam1"},   # 빈 자리 → 사용 중
        "t2": {"st": "occupied", "n": 3, "zone": "cam1"},   # 그대로
        "t3": {"st": "away", "n": 0, "zone": "cam2"},       # 사용 중 → 자리 비움
    }}
    assert sorted(server.table_changes(prev, cur)) == [("t1", "occupied", 2, "cam1"), ("t3", "away", 0, "cam2")]


def test_table_changes_ignores_new_empty_and_unknown_tables():
    cur = {"tables": {
        "t1": {"st": "empty"},                        # 처음 보는 빈 테이블은 기록하지 않음
        "t2": {"st": "occupied", "unknown": True},    # 카메라가 꺼져 판정 못 한 테이블
        "t3": {"st": "occupied", "n": 1, "zone": "cam3"},
    }}
    assert server.table_changes(None, cur) == [("t3", "occupied", 1, "cam3")]


# ----- 붐비는 구간 -----
def test_busy_span_extends_while_at_least_80_percent_of_peak():
    slots = [{"t": "11:30", "forecast": 40}, {"t": "11:45", "forecast": 85}, {"t": "12:00", "forecast": 100},
             {"t": "12:15", "forecast": 80}, {"t": "12:30", "forecast": 79}]
    assert server.busy_span(slots, slots[2]) == ("11:45", "12:15")


# ----- 접근 제한 -----
def test_ingest_requires_token_and_allowed_address(monkeypatch):
    client = server.app.test_client()
    monkeypatch.setattr(server, "ALLOWED_INGEST", {"100.64.0.5"})
    rows = [{"ts": "2026-10-29T12:00:00", "cam": "cam1", "count": 3}]
    assert client.post("/api/ingest", json=rows, environ_base={"REMOTE_ADDR": "100.64.0.5"}).status_code in (401, 403)
    bad = client.post("/api/ingest", json=rows, headers={"X-API-Key": "wrong"}, environ_base={"REMOTE_ADDR": "100.64.0.5"})
    assert bad.status_code in (401, 403)
    other = client.post("/api/ingest", json=rows, headers={"X-API-Key": "test-token"}, environ_base={"REMOTE_ADDR": "203.0.113.9"})
    assert other.status_code in (401, 403)


@pytest.mark.parametrize("addr, allowed", [
    ("100.64.0.1", True), ("100.127.255.254", True),   # Tailscale 대역 100.64.0.0/10
    ("100.1.2.3", False), ("100.128.0.1", False),      # 100. 으로 시작하지만 대역 밖
    ("127.0.0.1", False), ("203.0.113.9", False),      # 공개 주소(Funnel)로 들어온 요청, 외부 주소
])
def test_from_tailnet_checks_the_real_range(addr, allowed):
    with server.app.test_request_context("/", environ_base={"REMOTE_ADDR": addr}):
        assert server.from_tailnet() is allowed


def test_stats_page_is_closed_to_outside():
    client = server.app.test_client()
    assert client.get("/stats", environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code in (403, 404)
