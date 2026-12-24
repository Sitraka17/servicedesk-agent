"""The demo scripts of deploy/zabbix, as far as they can be checked without Docker."""

import pytest

from deploy.zabbix import fire, metrics, native, seed
from deploy.zabbix.checks import DEFAULT, STORM
from predict import series
from tests.fake_zabbix import TOKEN, FakeZabbix
from zabbix_mcp import client


@pytest.fixture
def zabbix(monkeypatch):
    fake = FakeZabbix()
    monkeypatch.setenv("ZABBIX_URL", fake.start())
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    yield fake
    fake.stop()


def raise_checks(zabbix, checks):
    name_of = {(host, key): (name, severity) for host, key, name, severity in fire.CHECKS}
    for host, key in checks:
        zabbix.add_problem(host, *name_of[host, key])


def test_fire_counts_the_demo_problems_only(zabbix, monkeypatch):
    monkeypatch.setattr(fire, "SETTLE_WAIT", 0)
    raise_checks(zabbix, DEFAULT)
    zabbix.add_problem("Zabbix server", "Zabbix agent is not available", 3)
    problems, others = fire.open_problems([(host, key, 1) for host, key in DEFAULT])
    assert len(problems) == 4 and len({p["host"] for p in problems}) == 3 and others == 1


def test_fire_waits_for_the_checks_it_sent_not_for_a_total(zabbix, monkeypatch):
    raise_checks(zabbix, DEFAULT)
    raise_checks(zabbix, [c for c in STORM if c not in DEFAULT])
    monkeypatch.setattr(fire.time, "sleep", lambda s: pytest.fail("everything sent is open, nothing to wait for"))
    problems, others = fire.open_problems([(host, key, 1) for host, key in STORM])
    assert len(problems) == 15 and others == 0  # 4 + 12, one check is in both lists


def test_seed_help_does_not_wait_for_zabbix(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["seed", "--help"])
    monkeypatch.setattr(seed, "wait_for_api", lambda: pytest.fail("--help must answer at once"))
    with pytest.raises(SystemExit) as stop:
        seed.main()
    assert stop.value.code == 0 and "ZABBIX_TRAPPER_HOSTS" in capsys.readouterr().out


def test_seed_opens_the_trapper_items_only_on_this_machine(monkeypatch):
    monkeypatch.delenv("ZABBIX_TRAPPER_HOSTS", raising=False)
    monkeypatch.setattr(seed, "URL", "http://127.0.0.1:8080")
    assert seed.trapper_hosts() == seed.ANY_SENDER
    monkeypatch.setattr(seed, "URL", "https://zabbix.example.com")
    with pytest.raises(SystemExit, match="ZABBIX_TRAPPER_HOSTS"):
        seed.trapper_hosts()
    monkeypatch.setenv("ZABBIX_TRAPPER_HOSTS", "10.0.0.5")
    assert seed.trapper_hosts() == "10.0.0.5"


def test_seed_logs_out_when_a_step_fails(monkeypatch, capsys):
    calls = []

    def login():
        seed.os.environ["ZABBIX_TOKEN"] = "session"

    def broken():
        raise seed.client.ZabbixError("Zabbix API error on hostgroup.create: no permission")

    monkeypatch.setattr("sys.argv", ["seed"])
    monkeypatch.setattr(seed, "URL", "http://127.0.0.1:8080")
    monkeypatch.setattr(seed, "wait_for_api", lambda: "8.0.1")
    monkeypatch.setattr(seed, "login", login)
    monkeypatch.setattr(seed, "ensure_group", broken)
    monkeypatch.setattr(seed.client, "call", lambda method, params=None: calls.append(method))
    with pytest.raises(SystemExit, match="no permission"):
        seed.main()
    assert calls == ["user.logout"] and "export" not in capsys.readouterr().out


# the numeric items and their history (metrics.py), and the comparison with Zabbix itself (native.py)

NOW = 1798099200 + 1234   # 2026-12-24 08:20:34 UTC, a Thursday


@pytest.fixture
def trapper(zabbix, monkeypatch):
    monkeypatch.setattr(fire, "SERVER", "127.0.0.1")
    monkeypatch.setattr(fire, "PORT", zabbix.start_trapper())
    for host in ("db-prod-01", "db-prod-03", "mail-ex-01", "web-portal-01"):
        zabbix.add_host(host)
    return zabbix


def test_send_gives_a_value_its_own_time_only_when_asked(trapper):
    item = trapper.add_item("db-prod-01", "demo.metric")
    answer = fire.send([("db-prod-01", "demo.metric", 1.5, 1700000000), ("db-prod-01", "demo.metric", 2.5),
                        ("db-prod-01", "unknown.key", 1)])
    assert answer == {"response": "success", "processed": 2, "failed": 1, "total": 3}
    assert [(clock, value) for clock, _ns, value in trapper.history[item]] == [(1700000000, 1.5), (1798081920, 2.5)]


def test_window_ends_at_this_hour_and_keeps_the_weekday():
    disk = series.disk_used()
    points = metrics.window(disk, 8 * 168, NOW)
    assert points[-1][0] == NOW - NOW % 3600 and len(points) == 1257
    assert all(b[0] - a[0] == 3600 for a, b in zip(points, points[1:]))
    assert [v for _clock, v in points] == disk.values[:1257]
    assert (points[0][0] - disk.start) % series.WEEK == 0         # moved by whole weeks
    built = metrics.build_up(points)
    assert built[:-3] == points[:-3] and [b[1] - p[1] for b, p in zip(built[-3:], points[-3:])] == [150.0] * 3


def test_metrics_creates_the_items_sends_the_history_once_and_says_what_it_injected(trapper, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["metrics"])
    monkeypatch.setattr(metrics.time, "time", lambda: NOW)
    metrics.main()
    out = capsys.readouterr().out
    assert "db-prod-01 vfs.fs.pused[/var/lib/postgresql]: sent 1257 hourly values from 2026-11-02 00:00 to 2026-12-24 08:00 UTC" in out
    assert "1257 processed, 1257 readable through history.get" in out
    assert "Injected on purpose: 150 more messages on the last 3 hours of mail-ex-01 mail.queue.size." in out
    disk = client.get_item("db-prod-01", "vfs.fs.pused[/var/lib/postgresql]")
    queue = client.get_item("mail-ex-01", "mail.queue.size")
    assert (disk["value_type"], disk["units"], queue["value_type"]) == ("0", "%", "3")
    assert trapper.items[disk["item_id"]]["history"] == "90d" and trapper.items[disk["item_id"]]["type"] == "2"
    stored = client.history(queue, 0)
    expected = series.mail_queue().values
    assert len(stored) == 921 and stored[-1] == (NOW - NOW % 3600, expected[920] + 150) and stored[0][1] == expected[0]

    monkeypatch.setattr(fire, "send", lambda values: pytest.fail("nothing newer, nothing to send"))
    metrics.main()
    again = capsys.readouterr().out
    assert again.count("values already there, nothing newer to send.") == 4 and "Injected" not in again
    replica = client.history(client.get_item("db-prod-03", "vfs.fs.pused[/var/lib/postgresql]"), 0)
    assert len(replica) == 1257 and replica != client.history(disk, 0)   # the same shape, other noise


def test_metrics_stops_when_zabbix_refuses_the_values(trapper, monkeypatch):
    monkeypatch.setattr(fire, "CACHE_WAIT", 0)
    monkeypatch.setattr(metrics.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit, match="Zabbix refused values of db-prod-01 no.such.item"):
        metrics.backfill(series.Series("db-prod-01", "no.such.item", "x", "", 0, 3600, [1.0]), 0, [(NOW, 1.0)])


def test_native_prints_what_zabbix_answered_and_when_the_series_really_gets_there(trapper, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["native"])
    monkeypatch.setattr(metrics.time, "time", lambda: NOW)      # the same clock for both modules
    monkeypatch.setattr(native, "FIRST_VALUE_WAIT", 0)
    with pytest.raises(SystemExit, match="Run python -m deploy.zabbix.metrics first"):
        native.main()
    monkeypatch.setattr("sys.argv", ["metrics"])
    metrics.main()
    capsys.readouterr()
    monkeypatch.setattr("sys.argv", ["native"])
    native.main()                                               # the fake computes nothing, so no value comes
    out = capsys.readouterr().out
    assert "Zabbix timeleft(/db-prod-01/vfs.fs.pused[/var/lib/postgresql],14d,95): no value after 0 s." in out
    assert "The invented series reaches 95 % 210 h from now." in out
    item = client.get_item("db-prod-01", "demo.native.timeleft56")
    assert trapper.items[item["item_id"]]["type"] == "15"       # a calculated item
    trapper.add_history(item["item_id"], [(NOW - 5, 882612.1)])
    native.main()
    assert "56d,95): 882612 s, about 245 h, no interval." in capsys.readouterr().out
    assert native.said(-1.0).startswith("-1,") and native.said(1.7976931348623157e308).startswith("never")
    assert trapper.calls.count("item.create") == 6              # four by metrics, two by native, none twice
