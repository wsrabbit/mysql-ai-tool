import asyncio
import threading

from mysql_ai.server import create_server
from mysql_ai.service import DatabaseService


def test_policy_rejection_never_calls_database(settings, monkeypatch):
    service = DatabaseService(settings)

    def fail(*args):
        raise AssertionError("must not reach database")

    monkeypatch.setattr(service, "_perform", fail)
    result = asyncio.run(service.dispatch("query", "dev", "shop", "DELETE FROM orders"))
    assert result["error"]["code"] == "SQL_REJECTED"
    result = asyncio.run(service.dispatch("query", "dev", "mysql", "SELECT 1"))
    assert result["error"]["code"] == "DATABASE_DENIED"
    service.close()


def test_explain_modes_validate_before_execution(settings, monkeypatch):
    service = DatabaseService(settings)
    server = create_server(service)
    executions = []

    def execute(profile, target, limits, sql, params, row_limit):
        executions.append((sql, params))
        return {"rows": []}

    monkeypatch.setattr("mysql_ai.db.execute", execute)

    async def scenario():
        args = {"connection": "dev", "database": "shop", "sql": "SELECT :n", "params": {"n": 1}}
        await server.call_tool("explain_query", args)
        await server.call_tool("explain_query", {**args, "analyze": True})
        _, result = await server.call_tool(
            "explain_query", {**args, "sql": "DELETE FROM orders", "analyze": True}
        )
        assert result["error"]["code"] == "SQL_REJECTED"
        assert result["error"]["node"] == "Delete"
        assert result["error"]["position"] == {"line": 1, "column": 1, "offset": 0}

    try:
        asyncio.run(scenario())
        assert executions == [
            ("EXPLAIN SELECT %(n)s", {"n": 1}),
            ("EXPLAIN ANALYZE SELECT %(n)s", {"n": 1}),
        ]
    finally:
        service.close()


def test_cancelled_work_keeps_concurrency_slot(settings, monkeypatch):
    settings.limits.concurrency = 1
    settings.limits.queue_size = 0
    started, finish = threading.Event(), threading.Event()
    service = DatabaseService(settings)

    def slow(*args):
        started.set()
        finish.wait(3)
        return {"ok": True}

    monkeypatch.setattr(service, "_perform", slow)

    async def scenario():
        task = asyncio.create_task(service.dispatch("test_connection", "dev"))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        busy = await service.dispatch("test_connection", "dev")
        assert busy["error"]["code"] == "BUSY"
        finish.set()

    try:
        asyncio.run(scenario())
    finally:
        finish.set()
        service.close()
