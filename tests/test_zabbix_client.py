import pytest

from tests.fake_zabbix import TOKEN, FakeZabbix
from zabbix_mcp import client


@pytest.fixture
def zabbix(monkeypatch):
    fake = FakeZabbix()
    monkeypatch.setenv("ZABBIX_URL", fake.start())
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    yield fake
    fake.stop()


def test_version_needs_no_token(zabbix, monkeypatch):
    monkeypatch.delenv("ZABBIX_TOKEN")
    assert client.version() == "7.0.33"


def test_version_sends_no_token_even_when_there_is_one(zabbix):
    client.version()
    client.open_problems()
    assert zabbix.authorizations == [("apiinfo.version", ""), ("problem.get", f"Bearer {TOKEN}")]


def test_open_problems_are_plain_dicts_with_cast_values(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5, tags=[("service", "postgres")])
    assert client.open_problems() == [{
        "event_id": event,
        "trigger_id": str(int(event) + 1),
        "host": "db-prod-01",
        "hosts": ["db-prod-01"],
        "name": "PostgreSQL is down",
        "severity": 5,
        "severity_name": "Disaster",
        "started": "2026-12-24T03:12:00Z",
        "acknowledged": False,
        "suppressed": False,
        "tags": [{"tag": "service", "value": "postgres"}],
    }]
    # problem.get has no selectHosts, so the host name must come from event.get
    assert zabbix.calls == ["problem.get", "event.get"]


def test_no_problem_means_one_call_and_an_empty_list(zabbix):
    assert client.open_problems() == []
    assert zabbix.calls == ["problem.get"]


def test_filters(zabbix):
    zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5)
    zabbix.add_problem("app-payroll-01", "Payroll cannot reach its database", severity=4, acknowledged=True)
    zabbix.add_problem("web-portal-01", "Disk 80 % full", severity=2)
    names = lambda **kw: [p["host"] for p in client.open_problems(**kw)]
    assert names() == ["db-prod-01", "app-payroll-01", "web-portal-01"]
    assert names(min_severity=4) == ["db-prod-01", "app-payroll-01"]
    assert names(unacknowledged_only=True) == ["db-prod-01", "web-portal-01"]
    assert names(host="app-payroll-01") == ["app-payroll-01"]
    assert names(limit=1) == ["db-prod-01"]
    assert client.open_problems(host="app-payroll-01")[0]["acknowledged"] is True


def test_suppressed_problems_are_left_out_unless_asked(zabbix):
    zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5)
    zabbix.add_problem("mail-ex-01", "Mail queue above 500 messages", suppressed=True)
    assert [p["host"] for p in client.open_problems()] == ["db-prod-01"]
    both = client.open_problems(include_suppressed=True)
    assert [(p["host"], p["suppressed"]) for p in both] == [("db-prod-01", False), ("mail-ex-01", True)]


def test_a_problem_on_several_hosts_keeps_them_all_in_a_stable_order(zabbix):
    zabbix.add_host("db-prod-01")
    zabbix.add_host("db-prod-03")
    # event.get lists db-prod-03 first here, the lowest host id still wins
    zabbix.add_problem("db-prod-01", "Replication is broken", other_hosts=["db-prod-03"])
    problem = client.open_problems()[0]
    assert problem["host"] == "db-prod-01" and problem["hosts"] == ["db-prod-01", "db-prod-03"]


def test_unknown_host_filter_is_an_error(zabbix):
    with pytest.raises(client.ZabbixError, match="ghost-99"):
        client.open_problems(host="ghost-99")


def test_host_lookup(zabbix):
    zabbix.add_host("db-prod-01", groups=["Databases"], tags=[("env", "production")])
    found = client.host("db-prod-01")
    assert found["host"] == "db-prod-01" and found["enabled"] is True and found["in_maintenance"] is False
    assert found["groups"] == ["Databases"] and found["tags"] == [{"tag": "env", "value": "production"}]
    assert client.host("ghost-99") is None


def test_acknowledge_records_the_message(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5)
    assert client.acknowledge(event, "Tracked in INC0010009") == [event]
    assert zabbix.acknowledgements == [{"eventid": event, "action": 6, "message": "Tracked in INC0010009"}]
    assert client.open_problems()[0]["acknowledged"] is True


def test_acknowledge_needs_a_message_and_a_known_event(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down")
    with pytest.raises(client.ZabbixError, match="message"):
        client.acknowledge(event, "  ")
    with pytest.raises(client.ZabbixError, match="event.acknowledge"):
        client.acknowledge("999999", "hello")
    assert zabbix.acknowledgements == []


def test_missing_settings_are_named(monkeypatch):
    monkeypatch.delenv("ZABBIX_URL", raising=False)
    monkeypatch.delenv("ZABBIX_TOKEN", raising=False)
    with pytest.raises(client.ZabbixError, match="ZABBIX_URL"):
        client.open_problems()
    monkeypatch.setenv("ZABBIX_URL", "http://127.0.0.1:1")
    with pytest.raises(client.ZabbixError, match="ZABBIX_TOKEN"):
        client.open_problems()


def test_wrong_token_is_a_clear_error_without_the_token_in_it(zabbix, monkeypatch):
    monkeypatch.setenv("ZABBIX_TOKEN", "not-the-right-one")
    with pytest.raises(client.ZabbixError) as exc:
        client.open_problems()
    assert "Not authorized" in str(exc.value) and "not-the-right-one" not in str(exc.value)


def test_http_error_bad_json_and_unknown_method(zabbix):
    with pytest.raises(client.ZabbixError, match='Method not found. Incorrect API "nope"'):
        client.call("nope.get")
    with pytest.raises(client.ZabbixError, match='Incorrect method "problem.nope"'):
        client.call("problem.nope")
    zabbix.raw_body = b"<html>login page</html>"
    with pytest.raises(client.ZabbixError, match="JSON"):
        client.open_problems()
    zabbix.raw_body = None
    zabbix.http_status = 500
    with pytest.raises(client.ZabbixError, match="HTTP 500"):
        client.open_problems()


def test_a_redirect_is_refused_so_the_token_stays_on_the_configured_host(zabbix, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    target = client.api_url()

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("ZABBIX_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    try:
        with pytest.raises(client.ZabbixError, match="redirected to .*Set ZABBIX_URL"):
            client.open_problems()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert zabbix.calls == []


def test_url_must_be_http_and_plain_http_only_on_this_machine(monkeypatch):
    monkeypatch.setenv("ZABBIX_URL", "file:///etc/hosts")
    with pytest.raises(client.ZabbixError, match="http:// or https://"):
        client.api_url()
    monkeypatch.setenv("ZABBIX_URL", "http://zabbix.example.com")
    with pytest.raises(client.ZabbixError, match="ZABBIX_ALLOW_HTTP"):
        client.api_url()
    monkeypatch.setenv("ZABBIX_ALLOW_HTTP", "1")
    assert client.api_url() == "http://zabbix.example.com/api_jsonrpc.php"
    monkeypatch.delenv("ZABBIX_ALLOW_HTTP")
    for url in ("https://zabbix.example.com", "http://localhost:8080", "http://[::1]:8080"):
        monkeypatch.setenv("ZABBIX_URL", url)
        assert client.api_url() == url + "/api_jsonrpc.php"


def test_unreachable_server(zabbix, monkeypatch):
    zabbix.stop()
    with pytest.raises(client.ZabbixError, match="Cannot reach Zabbix"):
        client.version()
    zabbix.start()  # so the fixture can stop it again


def test_url_may_already_point_at_the_api(zabbix, monkeypatch):
    monkeypatch.setenv("ZABBIX_URL", client.api_url())
    assert client.api_url().count("api_jsonrpc.php") == 1
    assert client.version() == "7.0.33"


# What a real Zabbix 7.0.33 and 8.0.1 answered, word for word, so the fake cannot be more forgiving than they are.

def test_version_with_a_token_is_refused_like_on_zabbix_7(zabbix, monkeypatch):
    monkeypatch.setattr(client, "NO_AUTH", set())  # what the client would do if it sent the token everywhere
    with pytest.raises(client.ZabbixError, match='"apiinfo.version" method must be called without authorization header'):
        client.version()


def test_unknown_parameter_is_refused_except_by_host_get(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down")
    with pytest.raises(client.ZabbixError, match='Invalid parameter "/": unexpected parameter "selectHosts"'):
        client.call("problem.get", {"output": ["eventid"], "selectHosts": ["host"]})  # the host comes from event.get
    with pytest.raises(client.ZabbixError, match='unexpected parameter "nonsense"'):
        client.call("event.get", {"eventids": [event], "nonsense": 1})
    with pytest.raises(client.ZabbixError, match='unexpected parameter "nonsense"'):
        client.call("event.acknowledge", {"eventids": [event], "action": 4, "message": "m", "nonsense": 1})
    assert zabbix.acknowledgements == []
    assert client.call("host.get", {"filter": {"host": ["db-prod-01"]}, "nonsense": 1})[0]["host"] == "db-prod-01"
    assert client.open_problems(3, "db-prod-01", True, 5)[0]["event_id"] == event  # every parameter the client sends passes


def test_acknowledge_names_the_missing_parameter(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down")
    with pytest.raises(client.ZabbixError, match='the parameter "eventids" is missing'):
        client.call("event.acknowledge", {"action": 4, "message": "m"})
    with pytest.raises(client.ZabbixError, match='the parameter "action" is missing'):
        client.call("event.acknowledge", {"eventids": [event]})
