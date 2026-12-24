"""Interactive chat with the service desk agent. Writes to ServiceNow and Zabbix need your approval.
Zabbix is connected only when ZABBIX_URL and ZABBIX_TOKEN are set.

Run with: python -m agent.cli
"""

import asyncio
import uuid

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from servicenow_mcp import store

from .graph import build_graph, mcp_client, text_of
from .llm import default_spec, make_llm


async def main():
    store.reset()
    client = mcp_client()
    tools = await client.get_tools()
    graph = build_graph(make_llm(), tools, approval="ask", checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": str(uuid.uuid4())}, "recursion_limit": 40}
    zabbix = " Zabbix connected." if any("zabbix" in t.name for t in tools) else ""
    print(f"Service desk agent ({default_spec()}). Fresh demo data loaded.{zabbix} Empty line to quit.\n")
    while True:
        text = input("you> ").strip()
        if not text:
            return
        result = await graph.ainvoke({"messages": [("user", text)]}, config)
        while "__interrupt__" in result:
            for write in result["__interrupt__"][0].value["pending_writes"]:
                print(f"  approve {write['tool']}({write['args']})?")
            answer = input("  [y/N] ").strip().lower()
            result = await graph.ainvoke(Command(resume="approve" if answer == "y" else "deny"), config)
        print(f"agent> {text_of(result['messages'][-1])}\n")


if __name__ == "__main__":
    asyncio.run(main())
