"""The demo scripts of deploy/zabbix, as far as they can be checked without Docker."""

import pytest

from deploy.zabbix import fire, seed
from deploy.zabbix.checks import DEFAULT, STORM
from tests.fake_zabbix import TOKEN, FakeZabbix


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
