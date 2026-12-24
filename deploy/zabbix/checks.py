"""The checks of the demo, shared by seed.py (which creates them) and fire.py (which trips them).

Every check is a trapper item that holds 0 (fine) or 1 (problem) and a trigger on it. The hosts are the
fictional CIs of servicenow_mcp/store.py. Severity is the Zabbix scale: 1 information, 2 warning,
3 average, 4 high, 5 disaster.
"""

CHECKS = [
    # host, item key, problem name, severity
    ("fw-pa-01", "demo.sessions", "Session table above 90 %", 3),
    ("vpn-gw-02", "demo.tunnel", "Partner VPN tunnel is down", 4),
    ("db-prod-01", "demo.unreachable", "Database server is unreachable", 5),
    ("db-prod-01", "demo.connections", "Database is not accepting connections", 4),
    ("db-prod-01", "demo.disk", "Disk space below 10 % on the data volume", 3),
    ("db-prod-03", "demo.replication", "Replication from db-prod-01 is broken", 4),
    ("db-prod-03", "demo.backup", "No backup for 48 hours", 2),
    ("app-payroll-01", "demo.db_connect", "Payroll cannot connect to its database", 4),
    ("app-payroll-01", "demo.jobs", "Payroll job queue is growing", 3),
    ("app-payroll-01", "demo.response", "Response time above 5 s", 2),
    ("mail-ex-01", "demo.journal", "Mail journal database is unreachable", 3),
    ("mail-ex-01", "demo.queue", "Mail queue above 500 messages", 3),
    ("mail-relay-02", "demo.queue", "Outbound mail queue above 500 messages", 3),
    ("mail-relay-02", "demo.certificate", "TLS certificate expires in 7 days", 2),
    ("web-portal-01", "demo.http", "Customer portal returns HTTP 5xx", 4),
    ("web-portal-01", "demo.db_pool", "Database connection pool is exhausted", 3),
    ("web-portal-01", "demo.logins", "Login failures above 20 %", 3),
    ("web-portal-01", "demo.response", "Response time above 5 s", 2),
    ("test-srv-07", "demo.disk", "Disk space below 10 % on the root volume", 1),
]

# An ordinary bad morning: four problems on three servers, two of them on the same one.
DEFAULT = [
    ("mail-relay-02", "demo.queue"),
    ("mail-relay-02", "demo.certificate"),
    ("db-prod-03", "demo.backup"),
    ("web-portal-01", "demo.response"),
]

# "03:12, one cause, twelve alerts": db-prod-01 goes down and everything that needs it complains.
STORM_CAUSE = "db-prod-01"
STORM = [
    ("db-prod-01", "demo.unreachable"),
    ("db-prod-01", "demo.connections"),
    ("db-prod-03", "demo.replication"),
    ("app-payroll-01", "demo.db_connect"),
    ("app-payroll-01", "demo.jobs"),
    ("app-payroll-01", "demo.response"),
    ("web-portal-01", "demo.http"),
    ("web-portal-01", "demo.db_pool"),
    ("web-portal-01", "demo.logins"),
    ("web-portal-01", "demo.response"),
    ("mail-ex-01", "demo.journal"),
    ("mail-ex-01", "demo.queue"),
]
