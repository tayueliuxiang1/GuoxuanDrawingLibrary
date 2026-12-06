"""只装 WPS 的机器上，总账写回要能自动退到 WPS 兼容接口。

覆盖：按序跳过未注册的 ProgID、强制首选（现场验证用）、回执记录实际服务名。
"""

from __future__ import annotations

import pytest

from modules import ledger_admission as ledger


class FakeComError(Exception):
    def __init__(self, hresult: int = -2147221005):
        super().__init__("com error")
        self.hresult = hresult


@pytest.fixture()
def fake_dispatch(monkeypatch):
    state = {"calls": [], "registered": {"Excel.Application"}, "apps": {}}

    class FakeApp:
        def __init__(self, progid):
            self.progid = progid

    def dispatch(progid, *args, **kwargs):
        state["calls"].append(progid)
        if progid not in state["registered"]:
            raise FakeComError()  # CO_E_CLASSSTRING：未注册
        state["apps"][progid] = FakeApp(progid)
        return state["apps"][progid]

    import win32com.client

    monkeypatch.setattr(win32com.client, "DispatchEx", dispatch)
    monkeypatch.setattr(ledger, "com_error", FakeComError, raising=False)
    monkeypatch.setattr("pywintypes.com_error", FakeComError, raising=False)
    monkeypatch.setattr(ledger, "_excel_progid_used", "")
    monkeypatch.delenv("GDL_FORCE_EXCEL_PROGID", raising=False)
    return state


def test_falls_back_to_wps_when_excel_not_registered(fake_dispatch):
    fake_dispatch["registered"] = {"KET.Application"}
    app = ledger._start_excel_application()
    assert app.progid == "KET.Application"
    assert fake_dispatch["calls"] == ["Excel.Application", "KET.Application"]
    assert ledger.excel_progid_used() == "KET.Application"


def test_prefers_real_excel_when_registered(fake_dispatch):
    app = ledger._start_excel_application()
    assert app.progid == "Excel.Application"
    assert fake_dispatch["calls"] == ["Excel.Application"]
    assert ledger.excel_progid_used() == "Excel.Application"


def test_forced_progid_goes_first(fake_dispatch, monkeypatch):
    monkeypatch.setenv("GDL_FORCE_EXCEL_PROGID", "Ket.Application")
    fake_dispatch["registered"] = {"KET.Application", "Ket.Application"}
    app = ledger._start_excel_application()
    assert app.progid == "Ket.Application"
    assert fake_dispatch["calls"][0] == "Ket.Application"


def test_raises_actionable_message_when_no_com_server(fake_dispatch):
    fake_dispatch["registered"] = set()
    with pytest.raises(RuntimeError) as excinfo:
        ledger._start_excel_application()
    message = str(excinfo.value)
    assert "WPS" in message and "Excel" in message
    assert "KET.Application" in message
