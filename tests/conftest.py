import pytest


@pytest.fixture(autouse=True)
def no_zabbix_from_the_shell(monkeypatch):
    """After the demo the shell holds ZABBIX_URL and ZABBIX_TOKEN of a real Zabbix: tests must never reach it.

    The fixtures that start the fake set both again after this one.
    """
    monkeypatch.delenv("ZABBIX_URL", raising=False)
    monkeypatch.delenv("ZABBIX_TOKEN", raising=False)
    monkeypatch.delenv("ZABBIX_ALLOW_HTTP", raising=False)
