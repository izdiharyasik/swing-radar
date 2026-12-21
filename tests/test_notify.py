import notify


def test_lines_skip_noise_and_format():
    log = [{"ticker": "AAA", "event": "skipped", "qty": "", "price": "", "pnl_gbp": "", "note": "no cash"},
           {"ticker": "GEO", "event": "entry filled", "qty": 1.39, "price": 35.1, "pnl_gbp": "", "note": ""},
           {"ticker": "SOLV", "event": "target sell", "qty": 0.69, "price": 99.2, "pnl_gbp": 6.1, "note": "market sell"}]
    out = notify.lines(log)
    assert len(out) == 2
    assert out[0] == "✅ <b>GEO</b> entry filled 1.39 sh @ 35.1"
    assert "(£6.1)" in out[1] and out[1].startswith("💰")


def test_send_without_secrets_is_silent(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    notify.send("x", ["y"])  # no exception, no network
