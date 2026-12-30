#!/usr/bin/env python3
"""真官方 A2A SDK 联调（默认跳过，`AGENT_STACK_TEST_REAL_A2A_SDK=1`）。

真实证明线批次2（2026-12-30）：用官方 a2a-sdk（Python）起
echo agent 服务（FastAPI + JSON-RPC routes），项目 client 拉
纯 v1 card（无旧 url、端点只在 supportedInterfaces）→
SendMessage → GetTask 到 TASK_STATE_COMPLETED，artifact
文本回读。修复前 client 只 POST card.url，此 card 必被判
「只能发现不能发」。

前置：当前 python 装了 a2a-sdk[http-server] + fastapi +
uvicorn。缺条件 skip 并说明，不假绿。仍是本地官方 SDK 服务，
不是公网真第三方 agent；stream/push 回调未在此证明。
"""
from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
import time
import unittest

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.external import a2a_client as A2A  # noqa: E402

_ENV_FLAG = "AGENT_STACK_TEST_REAL_A2A_SDK"


def _deps_available() -> bool:
    return all(importlib.util.find_spec(name) is not None
               for name in ("a2a", "fastapi", "uvicorn"))


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _deps_available(),
    "真官方 A2A SDK 联调默认跳过（设 AGENT_STACK_TEST_REAL_A2A_SDK=1 "
    "且装 a2a-sdk[http-server]+fastapi+uvicorn）")
class OfficialA2aSdkTests(unittest.TestCase):
    def test_pure_v1_card_send_and_get(self):
        from a2a.server.agent_execution import AgentExecutor
        from a2a.server.request_handlers import DefaultRequestHandler
        from a2a.server.routes.agent_card_routes import (
            create_agent_card_routes)
        from a2a.server.routes.fastapi_routes import (
            add_a2a_routes_to_fastapi)
        from a2a.server.routes.jsonrpc_routes import (
            create_jsonrpc_routes)
        from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
        from a2a.types import (AgentCapabilities, AgentCard,
                               AgentInterface, AgentSkill, Part, Task,
                               TaskState, TaskStatus)
        from fastapi import FastAPI
        import uvicorn

        class Echo(AgentExecutor):
            async def execute(self, context, event_queue):
                if not context.current_task:
                    await event_queue.enqueue_event(Task(
                        id=context.task_id,
                        context_id=context.context_id,
                        status=TaskStatus(
                            state=TaskState.TASK_STATE_SUBMITTED)))
                updater = TaskUpdater(
                    event_queue, context.task_id, context.context_id)
                await updater.start_work()
                await updater.add_artifact(
                    [Part(text=f"echo:{context.get_user_input()}")],
                    name="result")
                await updater.complete()

            async def cancel(self, context, event_queue):
                updater = TaskUpdater(
                    event_queue, context.task_id, context.context_id)
                await updater.cancel()

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        base = f"http://127.0.0.1:{port}"
        card = AgentCard(
            name="official-echo", description="official SDK echo",
            version="1.0",
            capabilities=AgentCapabilities(streaming=False),
            default_input_modes=["text"],
            default_output_modes=["text"],
            skills=[AgentSkill(id="echo", name="echo",
                               description="echo", tags=["echo"])],
            supported_interfaces=[AgentInterface(
                url=base + "/", protocol_binding="JSONRPC",
                protocol_version="1.0")])
        handler = DefaultRequestHandler(
            agent_executor=Echo(), task_store=InMemoryTaskStore(),
            agent_card=card)
        app = FastAPI()
        add_a2a_routes_to_fastapi(
            app, agent_card_routes=create_agent_card_routes(card),
            jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"))
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        try:
            deadline = time.time() + 30
            while not server.started and time.time() < deadline:
                time.sleep(0.1)
            self.assertTrue(server.started)
            remote = A2A.fetch_card(base)
            self.assertEqual(remote.url, "")
            self.assertEqual(remote.task_endpoint(), base + "/")
            sent = A2A.send_task(remote, "hello official sdk")
            self.assertTrue(sent.task_id)
            got = sent
            for _ in range(30):
                if got.completed:
                    break
                time.sleep(0.2)
                got = A2A.get_task(remote, sent.task_id)
            self.assertTrue(got.completed, got)
            self.assertIn("echo:hello official sdk", got.text)
        finally:
            server.should_exit = True


if __name__ == "__main__":
    unittest.main()
