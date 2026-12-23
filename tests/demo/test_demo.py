"""The hosted demo's guards and its Anthropic backend, with no network: every model call is a fake."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from apolaki.agent import agent as A
from apolaki.agent import config
from apolaki.demo import server as S
from apolaki.demo.limits import Limits, Settings
from apolaki.demo.memory import EmptyMemory

BRIEF = {"brief": "Announce our free seed swap this Saturday at the library.", "type": "social"}


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(settings=None, runner=None, clock=None):
    usage = [(0, 0)]
    calls = []

    def fake_runner(brief, content_type, max_tokens):
        calls.append((brief, content_type, max_tokens))
        usage.append((usage[-1][0] + 1000, usage[-1][1] + 200))
        return {"draft": "A draft.", "status": "queued", "ethics": {"verdict": "approved"}}

    demo = S.Demo(settings or Settings(), runner or fake_runner, meter=lambda: usage[-1], clock=clock)
    return demo, calls


def test_a_good_brief_gets_a_draft_and_is_metered():
    demo, calls = make()
    status, body = demo.draft("1.1.1.1", BRIEF)
    assert status == 200 and body["draft"] == "A draft." and "Not sent or published" in body["note"]
    assert calls == [(BRIEF["brief"], "social", 500)]
    assert demo.limits.drafts_today == 1 and demo.limits.usd_today == pytest.approx(0.003 + 0.003)


@pytest.mark.parametrize("body", [None, [], {}, {"brief": 5, "type": "social"}, {"brief": "x" * 20, "type": "../x"},
                                  {"brief": "x" * 20}, {"brief": "short", "type": "social"},
                                  {"brief": "x" * 601, "type": "social"}, {"brief": "x" * 20, "type": []},
                                  {"brief": "x" * 20, "type": {"social": 1}}])
def test_bad_requests_are_refused_before_any_model_call(body):
    demo, calls = make()
    assert demo.draft("1.1.1.1", body)[0] == 400 and calls == []


def test_the_per_visitor_hourly_limit_and_its_reset():
    clock = Clock()
    demo, calls = make(Settings(per_ip_per_hour=2), clock=clock)
    assert [demo.draft("a", BRIEF)[0] for _ in range(3)] == [200, 200, 429]
    assert demo.draft("b", BRIEF)[0] == 200                 # another visitor is not affected
    clock.t += 3601
    assert demo.draft("a", BRIEF)[0] == 200
    assert len(calls) == 4


def test_the_daily_draft_cap_and_the_midnight_reset():
    clock = Clock()
    demo, calls = make(Settings(max_drafts_per_day=2, per_ip_per_hour=99), clock=clock)
    assert [demo.draft(str(i), BRIEF)[0] for i in range(3)] == [200, 200, 429]
    clock.t += 86400
    assert demo.draft("z", BRIEF)[0] == 200


def test_the_spending_cap_is_checked_against_the_worst_case_before_the_call():
    s = Settings(max_usd_per_day=0.05, per_ip_per_hour=99)
    assert s.worst_case(500) == pytest.approx(2 * (6000 / 1e6 * 3 + 500 / 1e6 * 15))     # 0.051 > 0.05
    demo, calls = make(s)
    status, body = demo.draft("a", BRIEF)
    assert status == 429 and "spending limit" in body["error"] and calls == []


def test_a_failed_draft_is_charged_the_worst_case_of_both_calls():
    def boom(*a):
        raise RuntimeError("secret detail that must not reach the visitor")
    demo, _ = make(runner=boom)
    status, body = demo.draft("a", BRIEF)
    assert status == 502 and "secret" not in json.dumps(body)
    assert demo.limits.drafts_today == 1 and demo.limits.usd_today == pytest.approx(demo.settings.worst_case(500))


def test_a_draft_whose_model_call_failed_keeps_its_full_reservation():
    # chat() returns "[LLM Error: ...]" for a timeout or a 5xx instead of raising, so the runner returns normally
    def timed_out(*a):
        return {"draft": "[LLM Error: Read timed out]", "status": "blocked", "generation": {"truncated": False},
                "ethics": {"verdict": "blocked", "reason": "empty or failed generation", "stage": "generation"}}
    demo, _ = make(runner=timed_out)
    status, body = demo.draft("a", BRIEF)
    assert status == 200 and body["draft"] == ""
    assert demo.limits.usd_today == pytest.approx(demo.settings.worst_case(500))


def test_a_draft_whose_lint_revision_failed_keeps_its_full_reservation():
    # the first call succeeded and the draft stands, but the revision call failed and may still be billed
    def revision_failed(*a):
        return {"draft": "A draft.", "status": "queued_for_review", "ethics": {"verdict": "approved", "stage": "draft"},
                "style": {"revision_failed": "[LLM Error: Read timed out]"}}
    demo, _ = make(runner=revision_failed)
    status, body = demo.draft("a", BRIEF)
    assert status == 200 and body["draft"] == "A draft."
    assert demo.limits.usd_today == pytest.approx(demo.settings.worst_case(500))


def test_the_demo_refuses_a_model_it_has_no_price_for():
    assert S.price_problem({}) is None
    assert S.price_problem({"APOLAKI_MODEL": "claude-haiku-5-5"}) is None
    problem = S.price_problem({"APOLAKI_MODEL": "claude-opus-5-5"})
    assert "APOLAKI_DEMO_USD_PER_MTOK_IN" in problem and "APOLAKI_DEMO_USD_PER_MTOK_OUT" in problem
    assert "APOLAKI_DEMO_USD_PER_MTOK_IN" not in S.price_problem(
        {"APOLAKI_MODEL": "claude-opus-5-5", "APOLAKI_DEMO_USD_PER_MTOK_IN": "4"})
    assert S.price_problem({"APOLAKI_MODEL": "claude-opus-5-5", "APOLAKI_DEMO_USD_PER_MTOK_IN": "4",
                            "APOLAKI_DEMO_USD_PER_MTOK_OUT": "20"}) is None


def test_main_will_not_start_on_an_unpriced_model(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("APOLAKI_MODEL", "claude-fable-5-2")
    monkeypatch.delenv("APOLAKI_DEMO_USD_PER_MTOK_IN", raising=False)
    monkeypatch.delenv("APOLAKI_DEMO_USD_PER_MTOK_OUT", raising=False)
    assert S.main() == 2 and "sized for claude-haiku-5-5" in capsys.readouterr().out


def test_a_finished_draft_is_settled_to_its_measured_cost():
    demo, _ = make()
    assert demo.draft("a", BRIEF)[0] == 200
    assert demo.limits.usd_today == pytest.approx(demo.settings.cost(1000, 200))


def test_a_burst_cannot_pass_the_caps_together():
    s = Settings(per_ip_per_hour=3, max_drafts_per_day=99)
    limits = Limits(s)
    start = threading.Barrier(20)
    results = []

    def one():
        start.wait()
        results.append(limits.reserve("a", 500)[1])
    threads = [threading.Thread(target=one) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(r is not None for r in results) == 3 and limits.drafts_today == 3


def test_a_request_during_a_draft_gets_429_and_reserves_nothing():
    inside, release = threading.Event(), threading.Event()
    calls = []

    def slow(brief, content_type, max_tokens):
        calls.append(1)
        inside.set()
        release.wait(5)
        return {"draft": "A draft.", "status": "queued", "ethics": {"verdict": "approved"}}
    demo = S.Demo(Settings(per_ip_per_hour=99), slow, meter=lambda: (0, 0), run_lock=threading.Lock())
    first = threading.Thread(target=demo.draft, args=("a", BRIEF))
    first.start()
    assert inside.wait(5)
    status, body = demo.draft("b", BRIEF)
    assert status == 429 and "another draft" in body["error"]
    assert demo.limits.drafts_today == 1 and "b" not in demo.limits.by_ip
    release.set()
    first.join()
    assert calls == [1]


def test_addresses_with_nothing_in_the_last_hour_are_dropped():
    clock = Clock()
    limits = Limits(Settings(per_ip_per_hour=99, max_drafts_per_day=10_000, max_usd_per_day=1e9), clock=clock)
    for i in range(500):
        limits.reserve(f"10.0.{i // 250}.{i % 250}", 500)
    assert len(limits.by_ip) == 500
    clock.t += 3601
    limits.reserve("1.1.1.1", 500)
    assert list(limits.by_ip) == ["1.1.1.1"]


def test_the_off_switch(monkeypatch, tmp_path):
    demo, calls = make()
    monkeypatch.setenv("APOLAKI_DEMO_OFF", "1")
    assert demo.draft("a", BRIEF)[0] == 503
    monkeypatch.delenv("APOLAKI_DEMO_OFF")
    stop = tmp_path / "STOP"
    monkeypatch.setenv("APOLAKI_DEMO_STOP_FILE", str(stop))
    assert demo.draft("a", BRIEF)[0] == 200
    stop.write_text("x")
    assert demo.draft("a", BRIEF)[0] == 503 and len(calls) == 1


def test_a_model_outage_and_a_cut_off_draft_get_their_own_message():
    outage = S.shape({"draft": "[LLM Error: overloaded]", "status": "blocked", "generation": {"truncated": False},
                      "ethics": {"verdict": "blocked", "reason": "empty or failed generation, not reviewable",
                                 "stage": "generation"}})
    assert outage["draft"] == "" and "didn't answer" in outage["note"]
    assert "declined" not in outage["note"] and "overloaded" not in json.dumps(outage)
    cut = S.shape({"draft": "Half a", "status": "blocked", "generation": {"truncated": True},
                   "ethics": {"verdict": "blocked", "reason": "truncated", "stage": "generation"}})
    assert cut["draft"] == "" and "length limit" in cut["note"] and "declined" not in cut["note"]


def test_a_blocked_brief_shows_the_reason_and_no_draft():
    shown = S.shape({"draft": "", "status": "blocked",
                     "ethics": {"verdict": "blocked", "reason": "makes a false claim"}})
    assert shown["draft"] == "" and "declined" in shown["note"] and "false claim" in shown["note"]


def test_the_empty_memory_reads_nothing_and_refuses_to_keep_anything():
    m = EmptyMemory()
    assert m.list_by_type(["brand"]) == [] and m.search("x") == []
    with pytest.raises(RuntimeError):
        m.store("a visitor's text")


def serve(demo, trust_proxy=False):
    httpd = S.DemoServer(("127.0.0.1", 0), S.make_handler(demo, trust_proxy))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def post(url, data, headers=None):
    req = urllib.request.Request(url + "/draft", data=data,
                                 headers={"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_over_http_the_page_the_draft_and_the_size_limit():
    demo, _ = make()
    httpd, url = serve(demo)
    try:
        with urllib.request.urlopen(url + "/") as r:
            page = r.read().decode()
            assert "An AI wrote what you see here" in page and "textContent" in page and "innerHTML" not in page
            assert "default-src 'none'" in r.headers["Content-Security-Policy"]
        assert post(url, json.dumps(BRIEF).encode())[0] == 200
        assert post(url, b"x" * 5000)[0] == 413
        assert post(url, b"not json")[0] == 400
        assert urllib.request.urlopen(url + "/health").read() == b"ok"
        for shared in ("/?utm_source=newsletter", "/?fbclid=IwAR0x", "/index.html?ref=mail"):
            with urllib.request.urlopen(url + shared) as r:      # a shared link's tracking tag still gets the page
                assert r.status == 200 and "An AI wrote what you see here" in r.read().decode()
        assert urllib.request.urlopen(url + "/health?probe=1").read() == b"ok"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_handler_error_writes_nothing_about_the_visitor(capsys):
    httpd = S.DemoServer(("127.0.0.1", 0), S.make_handler(make()[0], False))
    try:
        try:
            raise ConnectionResetError("visitor closed the tab")
        except ConnectionResetError:
            httpd.handle_error(None, ("203.0.113.7", 50122))
        out = capsys.readouterr()
        assert out.err == "" and out.out == ""
    finally:
        httpd.server_close()


def test_only_a_json_post_is_drafted():
    # a form or text/plain post needs no CORS preflight, so another site could send one from its visitors' browsers
    demo, calls = make()
    httpd, url = serve(demo)
    try:
        body = json.dumps(BRIEF).encode()
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", ""):
            assert post(url, body, {"content-type": ctype})[0] == 415
        assert calls == [] and demo.limits.drafts_today == 0
        assert post(url, body, {"content-type": "application/json; charset=utf-8"})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_deeply_nested_body_is_a_bad_request():
    demo, calls = make()
    httpd, url = serve(demo)
    try:
        assert post(url, b"[" * 4000)[0] == 400 and calls == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_silent_connection_is_closed(monkeypatch):
    import socket
    import time
    monkeypatch.setattr(S, "READ_TIMEOUT_S", 0.5)
    demo, _ = make()
    httpd, _url = serve(demo)
    try:
        with socket.create_connection(httpd.server_address, timeout=5) as sock:
            started = time.monotonic()
            assert sock.recv(1) == b""
            assert time.monotonic() - started < 4
    finally:
        httpd.shutdown()


def test_the_visitor_address_comes_from_the_proxy_only_when_trusted():
    seen = []
    demo, _ = make(Settings(per_ip_per_hour=99))
    real = demo.draft
    demo.draft = lambda ip, body: (seen.append(ip), real(ip, body))[1]
    for trust, expect in ((False, "127.0.0.1"), (True, "9.9.9.9")):
        httpd, url = serve(demo, trust)
        try:
            post(url, json.dumps(BRIEF).encode(), {"X-Forwarded-For": "1.2.3.4, 9.9.9.9"})
        finally:
            httpd.shutdown()
        assert seen[-1] == expect


# ---- the Anthropic backend ------------------------------------------------------------------------------------------

def test_backend_setting(monkeypatch):
    monkeypatch.delenv("APOLAKI_BACKEND", raising=False)
    monkeypatch.delenv("APOLAKI_MODEL", raising=False)
    assert config.backend() == "ollama" and config.model() == "qwen3.8:27b-mxfp8"
    monkeypatch.setenv("APOLAKI_BACKEND", "anthropic")
    assert config.model() == "claude-haiku-5-5"
    monkeypatch.setenv("APOLAKI_BACKEND", "nonsense")
    with pytest.raises(ValueError):
        config.backend()


class FakeResponse:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def test_chat_with_the_anthropic_backend(monkeypatch):
    sent = {}

    def fake_post(url, headers, json, timeout):
        sent.update(url=url, headers=headers, body=json)
        return FakeResponse({"content": [{"type": "text", "text": "Hello."}], "stop_reason": "end_turn",
                             "usage": {"input_tokens": 12, "output_tokens": 3}})
    monkeypatch.setenv("APOLAKI_BACKEND", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(A.requests, "post", fake_post)
    before = dict(A.USAGE)
    out = A.chat([{"role": "system", "content": "Be plain."}, {"role": "user", "content": "Hi"}], max_tokens=50)
    assert out == "Hello." and sent["url"] == A.ANTHROPIC_URL and sent["headers"]["x-api-key"] == "test-key"
    assert sent["body"]["system"] == "Be plain." and sent["body"]["messages"] == [{"role": "user", "content": "Hi"}]
    assert sent["body"]["max_tokens"] == 50 and "temperature" not in sent["body"]
    assert A.USAGE["input_tokens"] - before["input_tokens"] == 12
    assert A.USAGE["output_tokens"] - before["output_tokens"] == 3


def test_anthropic_errors_truncation_and_a_missing_key(monkeypatch):
    monkeypatch.setenv("APOLAKI_BACKEND", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(A.requests, "post",
                        lambda *a, **k: FakeResponse({"type": "error", "error": {"message": "overloaded"}}))
    assert A.chat([{"role": "user", "content": "Hi"}]).startswith("[LLM Error: overloaded")
    monkeypatch.setattr(A.requests, "post", lambda *a, **k: FakeResponse(
        {"content": [{"type": "text", "text": "Cut off"}], "stop_reason": "max_tokens", "usage": {}}))
    assert A.chat([{"role": "user", "content": "Hi"}]) == "Cut off" and A.LAST_RESPONSE["truncated"] is True
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert "needs ANTHROPIC_API_KEY" in A.chat([{"role": "user", "content": "Hi"}])


def test_the_model_is_read_on_each_call_and_thinking_is_disabled(monkeypatch):
    sent = []
    monkeypatch.delenv("APOLAKI_MODEL", raising=False)
    monkeypatch.setenv("APOLAKI_BACKEND", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(A, "MODEL", "qwen3.8:27b-mxfp8")          # as when the module was imported under Ollama
    monkeypatch.setattr(A.requests, "post", lambda url, headers, json, timeout: (sent.append(json), FakeResponse(
        {"content": [{"type": "text", "text": "Hi."}], "stop_reason": "end_turn", "usage": {}}))[1])
    A.chat([{"role": "user", "content": "Hi"}], max_tokens=50)
    A.chat([{"role": "user", "content": "Hi"}], max_tokens=50, think=True)
    assert [b["model"] for b in sent] == ["claude-haiku-5-5", "claude-haiku-5-5"]
    assert sent[0]["thinking"] == {"type": "disabled"} and "thinking" not in sent[1]


def test_the_demo_as_started_sends_the_anthropic_model(monkeypatch):
    sent = []
    monkeypatch.delenv("APOLAKI_MODEL", raising=False)
    monkeypatch.delenv("APOLAKI_BACKEND", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(A, "MODEL", "qwen3.8:27b-mxfp8")
    text = "Join us Saturday at the library for a free seed swap, 10am to 1pm."
    monkeypatch.setattr(A.requests, "post", lambda url, headers, json, timeout: (sent.append(json), FakeResponse(
        {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 900, "output_tokens": 40}}))[1])
    demo = S.Demo(Settings(), run_lock=threading.Lock())
    status, body = demo.draft("a", BRIEF)
    assert status == 200 and body["draft"] == text
    assert sent and all(b["model"] == "claude-haiku-5-5" and b["thinking"] == {"type": "disabled"} for b in sent)
    assert demo.limits.usd_today == pytest.approx(demo.settings.cost(900 * len(sent), 40 * len(sent)))


def test_an_agent_can_be_given_its_own_memory():
    mem = EmptyMemory()
    assert A.ApolakiAgent(memory=mem).memory is mem


def test_a_model_that_rejects_thinking_disabled_gets_one_retry_without_it(monkeypatch):
    sent = []

    class Resp(FakeResponse):
        def __init__(self, body, status):
            super().__init__(body)
            self.status_code = status

    def fake_post(url, headers, json, timeout):
        sent.append(dict(json))
        if "thinking" in json:
            return Resp({"type": "error", "error": {"type": "invalid_request_error",
                         "message": '"thinking.type.disabled" is not supported for this model.'}}, 400)
        return Resp({"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {}}, 200)
    monkeypatch.setenv("APOLAKI_BACKEND", "anthropic")
    monkeypatch.setenv("APOLAKI_MODEL", "claude-opus-5-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(A.requests, "post", fake_post)
    assert A.chat([{"role": "user", "content": "Hi"}]) == "ok"
    assert len(sent) == 2 and "thinking" in sent[0] and "thinking" not in sent[1]
    monkeypatch.setattr(A.requests, "post", lambda *a, **k: Resp({"type": "error", "error": {"message": "overloaded"}}, 400))
    assert A.chat([{"role": "user", "content": "Hi"}]).startswith("[LLM Error: overloaded")    # other 400s: no retry


def test_the_queue_records_the_model_actually_used(monkeypatch):
    monkeypatch.setenv("APOLAKI_BACKEND", "anthropic")
    monkeypatch.delenv("APOLAKI_MODEL", raising=False)
    assert A.active_model() == "claude-haiku-5-5"
    monkeypatch.setenv("APOLAKI_BACKEND", "ollama")
    assert A.active_model() == A.MODEL
