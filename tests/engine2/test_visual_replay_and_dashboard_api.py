"""Tests for Engine 2 Stage 2 visual replay & multi-engine isolated dashboard endpoints (R31)."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
import urllib.error
import urllib.request

import pytest
import yaml

from src.dashboard import server as dash_server
from src.engine2.visual_replay import DEFAULT_PARQUET_PATH, build_engine2_replay_payload


def test_replay_blocks_2026_oos_seal() -> None:
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        build_engine2_replay_payload(target_date="2026-01-15", timeframe="M1")
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        build_engine2_replay_payload(target_date="2025-12-20", end_date="2026-01-05", timeframe="M1")
    with pytest.raises(ValueError, match="INVALID_DATE_RANGE"):
        build_engine2_replay_payload(target_date="2024-01-20", end_date="2024-01-15", timeframe="M1")


def test_replay_custom_date_range_on_real_parquet() -> None:
    if not DEFAULT_PARQUET_PATH.exists():
        pytest.skip("Parquet dataset not available locally")

    res_rng = build_engine2_replay_payload(
        target_date="2024-01-15",
        end_date="2024-01-16",
        timeframe="M5",
        warmup_bars=200,
    )
    assert res_rng["target_date"] == "2024-01-15..2024-01-16"
    assert len(res_rng["frames"]) > 200


def test_replay_auto_warmup_finds_complete_2_plus_2_layers() -> None:
    if not DEFAULT_PARQUET_PATH.exists():
        pytest.skip("Parquet dataset not available locally")

    res_auto = build_engine2_replay_payload(
        target_date="2024-01-15",
        timeframe="M1",
        display_bars=80,
        warmup_bars=1440,
        auto_warmup=True,
        jalur_a="A_INTERLEAVED",
        r3_free=True,
    )
    assert res_auto["auto_warmup"] is True
    assert res_auto["r3_free"] is True
    assert res_auto["warmup_bars_used"] >= 1440
    assert res_auto["layers_ready_at_start"] is True
    first_fr = res_auto["frames"][0]
    assert first_fr["floor_0"] is not None
    assert first_fr["floor_1"] is not None
    assert first_fr["roof_0"] is not None
    assert first_fr["roof_1"] is not None


def test_replay_runs_on_real_parquet_2019_and_2024_m1_m5() -> None:
    if not DEFAULT_PARQUET_PATH.exists():
        pytest.skip("Parquet dataset not available locally")

    res_2019 = build_engine2_replay_payload(
        target_date="2019-01-03", timeframe="M1", display_bars=80, warmup_bars=120
    )
    assert res_2019["mode"] == "OFFLINE_RESEARCH_REPLAY"
    assert res_2019["oos_seal_enforced"] is True
    assert len(res_2019["frames"]) >= 80
    assert res_2019["summary"]["pivots_count"] > 0

    res_m1 = build_engine2_replay_payload(
        target_date="2024-01-15", timeframe="M1", display_bars=150, warmup_bars=1440
    )
    assert res_m1["timeframe"] == "M1"
    assert len(res_m1["frames"]) == 150
    assert any(fr["trading_area"] is not None and fr["trading_area"]["is_valid"] for fr in res_m1["frames"])

    res_m5 = build_engine2_replay_payload(
        target_date="2024-01-15", timeframe="M5", display_bars=80, warmup_bars=600
    )
    assert res_m5["timeframe"] == "M5"
    assert len(res_m5["frames"]) >= 80

    # M3 sequential roof expiry regression: lower #41 must expire BEFORE upper #40
    res_m3 = build_engine2_replay_payload(
        target_date="2024-01-15", timeframe="M3", display_bars=150, warmup_bars=1440
    )
    ctrls_m3 = {c["control_id"]: c for c in res_m3["frames"][-1]["controls"]}
    assert ctrls_m3[41]["status"] == "EXPIRED" and ctrls_m3[40]["status"] == "EXPIRED"
    assert ctrls_m3[41]["expired_bar"] < ctrls_m3[40]["expired_bar"]

    # Verify causal alignment: no frame references bar_index < 0
    for fr in res_m5["frames"]:
        assert fr["bar_index"] >= 0
        for ctrl in fr["controls"]:
            assert ctrl["birth_bar"] <= fr["bar_index"]


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        return he.code, json.loads(he.read().decode("utf-8"))


def test_dashboard_multi_engine_isolation_and_r31_accounts_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate accounts.yaml writes to tmp_path
    tmp_accounts = tmp_path / "accounts.yaml"
    tmp_accounts.write_text(
        yaml.safe_dump({
            "auth": {"admin_email": "test@local", "password_hash": "x"},
            "risk_profiles": {},
            "accounts": {
                "ACC-100": {
                    "account_number": "100",
                    "broker_name": "Demo",
                    "server": "Demo-S",
                    "account_type": "DEMO",
                    "risk_profile": "prop_firm",
                    "engine_2_profile": "none",
                    "active": True,
                    "status": "CONNECTED",
                    "balance": 10000.0,
                    "equity": 10000.0,
                    "assigned_timeframes": ["M1", "M5"],
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(dash_server, "ACCOUNTS_CONFIG_PATH", tmp_accounts)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), dash_server.InstitutionalDashboardHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        # 1. Isolated Engine 2 endpoints
        st, r2 = _http_json(f"{base}/api/radar?engine=engine2")
        assert st == 200
        assert r2["engine_id"] == "engine2_pac"

        st, spec2 = _http_json(f"{base}/api/engine/spec?id=engine_2_slot")
        assert st == 200
        assert spec2["engine"]["alias"] == "engine2_pac"

        st, state2 = _http_json(f"{base}/api/state?engine=engine2")
        assert st == 200
        assert state2["engine_id"] == "engine2_pac"
        assert len(state2["tasks"]) == 6

        st, ledg2 = _http_json(f"{base}/api/performance-ledger?engine=engine2")
        assert st == 200 and ledg2["engine_id"] == "engine2_pac"

        st, bm2 = _http_json(f"{base}/api/benchmark-matrix?engine=engine2")
        assert st == 200 and bm2["engine_id"] == "engine2_pac"

        st, fwd2 = _http_json(f"{base}/api/forward-trades?engine=engine2")
        assert st == 200 and fwd2["engine_id"] == "engine2"

        st, kb2 = _http_json(f"{base}/api/kage-bunshin/history?engine=engine2&wave=1")
        assert st == 200 and kb2["engine_id"] == "engine2_pac"
        if (Path(__file__).resolve().parents[2] / "reports" / "engine2_kage_bunshin_history.json").exists():
            assert kb2["total_tournaments"] == 4

        # 2. Replay endpoint + 2026 OOS seal guard & custom range validation
        st_oos, err_oos = _http_json(f"{base}/api/engine2/replay?tf=M1&date=2026-02-01")
        assert st_oos == 400
        assert "OOS_SEAL_VIOLATION" in err_oos["error"]

        st_inv, err_inv = _http_json(f"{base}/api/engine2/replay?tf=M1&start_date=2024-01-20&end_date=2024-01-15")
        assert st_inv == 400
        assert "INVALID_DATE_RANGE" in err_inv["error"]

        if DEFAULT_PARQUET_PATH.exists():
            st_rep, rep = _http_json(f"{base}/api/engine2/replay?tf=M3&date=2024-01-15&bars=80&warmup=auto&closely=K4_F38_382&jalur_a=A_INTERLEAVED&r3_free=1&min_leg_out_atr=1.5")
            assert st_rep == 200
            assert rep["engine_id"] == "engine2_pac"
            assert rep["closely_rule"] == "K4_F38_382"
            assert rep["jalur_a"] == "A_INTERLEAVED"
            assert rep["r3_free"] is True
            assert rep["min_leg_out_atr"] == pytest.approx(1.5)
            assert rep["auto_warmup"] is True
            assert "display_summary" in rep
            assert len(rep["frames"]) >= 80
            if rep["frames"][-1]["controls"]:
                assert "has_pending_proving_pivot" in rep["frames"][-1]["controls"][0]

        # 3. R31 independent engine_2_active & engine_2_timeframes
        st, accs = _http_json(f"{base}/api/accounts")
        assert st == 200
        assert accs["accounts"]["ACC-100"]["engine_2_active"] is False
        assert accs["accounts"]["ACC-100"]["engine_2_timeframes"] == ["M1", "M3", "M5"]

        st, upd = _http_json(
            f"{base}/api/accounts/update-settings",
            method="POST",
            body={
                "account_id": "ACC-100",
                "engine_2_profile": "sweet_spot",
                "engine_2_active": True,
                "engine_2_timeframes": ["m1", "m15"],
            },
        )
        assert st == 200
        assert upd["account"]["active"] is True  # Engine 1 active untouched!
        assert upd["account"]["assigned_timeframes"] == ["M1", "M5"]  # Engine 1 TFs untouched!
        assert upd["account"]["engine_2_active"] is True
        assert upd["account"]["engine_2_timeframes"] == ["M1", "M15"]
        assert upd["account"]["engine_2_profile"] == "sweet_spot"

        st, saved = _http_json(
            f"{base}/api/accounts/save",
            method="POST",
            body={
                "account_number": "200",
                "risk_profile": "none",
                "active": False,
                "engine_2_profile": "prop_firm",
                "engine_2_active": True,
                "engine_2_timeframes": ["M3", "M5"],
            },
        )
        assert st == 200
        assert saved["data"]["engine_2_active"] is True
        assert saved["data"]["engine_2_timeframes"] == ["M3", "M5"]
        assert saved["data"]["active"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()
