"""Run real, isolated agent sessions with scripted model responses."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class SessionCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.scope = {"home": self.home, "workspace": self.root}
        self.model = Mock(complete=AsyncMock())
        self.policy = api.MemoryPolicy(strategy="cards", write="auto")
        self.now = 1800000000.0

    def clock(self):
        return self.now

    async def say(self, text, sid, policy):
        self.model.complete.return_value = api.AssistantMessage("收到")
        await api.run_agent(
            text,
            self.model,
            session_id=sid,
            now=self.clock,
            memory_policy=policy,
            **self.scope,
        )
        messages = self.model.complete.await_args.args[0]
        return messages[0].content

    async def record(self, sid, text, *entities, **fields):
        quotes = [text] if isinstance(text, str) else text
        self.now += 60
        for quote in quotes:
            await self.say(quote, sid, self.policy)
        card = {
            "kind": "fact",
            "title": "记录",
            "summary": quotes[-1],
            "sources": list(range(1, len(quotes) + 1)),
            "entities": [{"type": k, "name": n} for k, n in entities],
            **fields,
        }
        self.model.complete.return_value = api.AssistantMessage(
            json.dumps({"episodes": [card]}, ensure_ascii=False)
        )
        count = await api.consolidate_memory(
            self.model, **self.scope, policy=self.policy, now=self.clock
        )
        self.assertEqual(count, 1)

    async def view(self):
        return await api.session_memory(
            **self.scope, policy=self.policy, now=self.clock
        )

    async def ask(self, text, *, graph="auto", **options):
        policy = api.MemoryPolicy(
            strategy="cards",
            write="off",
            graph=graph,
            retrieval=api.RetrievalConfig(**options),
        )
        return await self.say(text, f"query-{self.model.complete.await_count}", policy)
