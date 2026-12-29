import json
import threading

import fakeredis
import pytest
from fastapi.testclient import TestClient

from sales_ivr.errors import LLMCallFailed, SessionBusy, StoreUnavailable
from sales_ivr.web import app as web_app
from sales_ivr.web import limits, sessions
from sales_ivr.web.chat_service import create_chat, get_chat, handle_user_message
from sales_ivr.web.sessions import ChatSession, MemoryStore, RedisStore, get_store

PASSWORD = "a-long-test-password"
DETAILS = {
    "reply": "Let me price that.",
    "phone": "555-123-4001",
    "state": "CA",
    "zip_code": "90210",
    "insurance_need": "auto insurance",
    "quote_details": "2020 sedan, 12,000 miles a year",
    "run_pipeline": True,
}
CHOICE = {
    "selected_product_id": "auto-personal",
    "selected_tier_id": "auto-standard",
    "rating_attributes": {"vehicle_year": 2020, "annual_mileage": 12000},
}
COPY = {"headline": "Your estimate", "body": "It is $152.22 a month.", "disclaimer": "Estimate only."}


@pytest.fixture
def client():
    return TestClient(web_app.app)


def _quote(client, script, *, conversation=DETAILS, **answers):
    fake = script(
        FirstpassConversationAgent=conversation,
        **{"ProductRecommendationAgent": CHOICE, "CustomerPresentationAgent": COPY, **answers},
    )
    session_id = client.post("/api/chat/start").json()["session_id"]
    turn = client.post("/api/chat/message", json={"session_id": session_id, "message": "quote me"})
    assert turn.json()["pipeline_pending"] is True
    return fake, session_id, client.post("/api/chat/quote", json={"session_id": session_id})


def test_full_web_quote_is_engine_priced_with_exact_disclosures(client, script):
    fake, _, response = _quote(client, script)
    body = response.json()
    result = body["result"]

    assert body["quote_ready"] is True
    assert result["quote"]["monthly"] == 152.22
    assert result["status"] == "quoted"  # a price request is not an acceptance
    assert any("not a binding offer" in d["text"] for d in result["disclosures"])
    assert fake.agents == [
        "FirstpassConversationAgent",
        "ProductRecommendationAgent",
        "CustomerPresentationAgent",
    ]


def test_quote_response_carries_no_internal_data(client, script):
    _, session_id, response = _quote(client, script)
    for text in (response.text, client.get(f"/api/chat/{session_id}").text):
        for private in ("CUST-10001", "audit", "llm_calls", "tokens", "session_json", "verified"):
            assert private not in text


@pytest.mark.parametrize(
    "copy",
    [
        {"headline": "Great news", "body": "Only $1.23 a month!"},
        {"headline": "Guaranteed approval!", "body": "It is $152.22 a month."},
        LLMCallFailed("presentation timed out"),
    ],
)
def test_customer_copy_cannot_change_the_quote(client, script, copy):
    _, _, response = _quote(client, script, CustomerPresentationAgent=copy)
    summary = json.dumps(response.json()["result"]["customer_summary"])
    assert "152.22" in summary
    assert "1.23 " not in summary
    assert "uaranteed" not in summary


def test_failed_compliance_withholds_the_price(client, script, monkeypatch):
    import importlib

    from sales_ivr.models import ComplianceResult

    node = importlib.import_module("sales_ivr.agents.compliance")
    monkeypatch.setattr(node, "evaluate", lambda *_: ComplianceResult(violations=["x"]))
    _, _, response = _quote(
        client,
        script,
        HumanHandoffAgent={"summary": "INTERNAL", "recommended_queue": "sales"},
        CustomerPresentationAgent={"headline": "An agent can help", "body": "Talk to us."},
    )
    body = response.json()
    assert body["quote_ready"] is False
    assert body["result"]["quote"] is None
    assert "152.22" not in response.text
    assert "INTERNAL" not in response.text
    assert "ready" not in body["reply"]


def test_model_failure_gives_a_neutral_reply_and_the_next_try_works(client, script):
    _, session_id, response = _quote(client, script, ProductRecommendationAgent=LLMCallFailed("boom"))
    body = response.json()
    assert response.status_code == 200
    assert body["quote_ready"] is False
    assert "couldn't price" in body["reply"]
    assert "boom" not in response.text and "AZURE" not in response.text

    script(ProductRecommendationAgent=CHOICE, CustomerPresentationAgent=COPY)
    again = client.post("/api/chat/quote", json={"session_id": session_id}).json()
    assert again["result"]["quote"]["monthly"] == 152.22


def test_failed_turn_is_not_kept_in_history(script):
    script(FirstpassConversationAgent=LLMCallFailed("rate limited"))
    chat = create_chat()
    for _ in range(2):
        assert "try again" in handle_user_message(chat, "hi")["reply"]
    assert [m["role"] for m in chat.messages] == ["assistant"]


def test_chat_cannot_make_up_a_premium(script):
    script(FirstpassConversationAgent={"reply": "That would be about $40 a month."})
    assert "$40" not in handle_user_message(create_chat(), "how much?")["reply"]

    script(FirstpassConversationAgent={"reply": "You pay $200 a month today, got it."})
    assert "$200" in handle_user_message(create_chat(), "I pay $200 now")["reply"]


@pytest.mark.parametrize("code", ["OH", "IN", "OR", "ME", "HI", "OK"])
def test_state_codes_that_are_also_words_are_kept(script, code):
    script(FirstpassConversationAgent={"reply": "ok", "state": code})
    chat = create_chat()
    handle_user_message(chat, "that's my state")
    assert chat.state == code


def test_pulse_panel_needs_a_configured_strong_password(client, monkeypatch):
    def post(password):
        return client.post("/api/admin/pulse", json={"password": password}).status_code

    monkeypatch.delenv("PULSE_ADMIN_PASSWORD", raising=False)
    assert post("12345") == 404
    monkeypatch.setenv("PULSE_ADMIN_PASSWORD", "12345")
    assert post("12345") == 404
    monkeypatch.setenv("PULSE_ADMIN_PASSWORD", PASSWORD)
    assert post(PASSWORD) == 200
    codes = [post("wrong") for _ in range(limits.ADMIN_FAILURE.everyone + 1)]
    assert codes[0] == 401
    assert codes[-1] == 429


def test_client_limits_apply_only_with_a_trusted_header(client, monkeypatch):
    def start(ip):
        return client.post("/api/chat/start", headers={"X-Real-Ip": ip}).status_code

    for _ in range(limits.START.per_client + 5):
        assert start("1.1.1.1") == 200

    monkeypatch.setenv("CLIENT_IP_HEADER", "X-Real-Ip")
    assert {start("1.1.1.1") for _ in range(limits.START.per_client)} == {200}
    assert start("1.1.1.1") == 429
    assert start("2.2.2.2") == 200


def test_quotes_per_chat_are_capped(client):
    chat = create_chat()
    chat.quotes_requested = limits.MAX_QUOTES_PER_CHAT
    response = client.post("/api/chat/quote", json={"session_id": chat.session_id})
    assert response.status_code == 429


def test_health_readiness_and_removed_call_endpoint(client, monkeypatch):
    assert client.get("/api/ready").status_code == 200
    assert client.post("/api/call/human").status_code in (404, 405)

    def down():
        raise StoreUnavailable("x")

    monkeypatch.setattr(get_store(), "ping", down)
    assert client.get("/api/ready").status_code == 503
    assert client.get("/api/health").status_code == 200


@pytest.fixture(params=["memory", "redis"])
def store(request, monkeypatch):
    monkeypatch.setattr(sessions, "LOCK_WAIT_SECONDS", 0.05)
    if request.param == "memory":
        return MemoryStore()
    return RedisStore(fakeredis.FakeRedis(decode_responses=True))


def test_store_round_trip_lock_and_counter(store):
    chat = ChatSession(session_id="s1", phone="15551234001", quote_history=[{"quote": None}])
    store.save(chat)
    assert store.load("s1") == chat
    assert store.load("nope") is None

    outcome = []

    def contend():
        try:
            with store.lock("s1"):
                outcome.append("entered")
        except SessionBusy:
            outcome.append("busy")

    with store.lock("s1"):
        thread = threading.Thread(target=contend)
        thread.start()
        thread.join()
    contend()
    assert outcome == ["busy", "entered"]
    assert [store.hit("k", 60) for _ in range(3)] == [1, 2, 3]


def test_memory_store_expires_and_caps_sessions(monkeypatch):
    monkeypatch.setattr(sessions, "MAX_MEMORY_SESSIONS", 2)
    store = MemoryStore()
    for name in ("a", "b", "c"):
        store.save(ChatSession(session_id=name))
    assert store.load("a") is None
    assert store.load("c") is not None
    monkeypatch.setattr(sessions, "SESSION_TTL_SECONDS", -1)
    store.save(ChatSession(session_id="d"))
    assert store.load("d") is None


def test_a_chat_survives_moving_between_replicas(script, monkeypatch):
    shared = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(web_app, "get_store", lambda: RedisStore(shared))
    monkeypatch.setattr("sales_ivr.web.chat_service.get_store", lambda: RedisStore(shared))
    _, session_id, response = _quote(TestClient(web_app.app), script)
    assert response.json()["result"]["quote"]["monthly"] == 152.22
    assert get_chat(session_id).step == "quote_ready"
