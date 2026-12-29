"""Nested timeout and TLS verification regression tests using the offline seller."""

import asyncio
import ssl
import unittest
from unittest.mock import patch

import httpx
from test_goofish import DirectFixture

from app.goofish_transport import CONSIGN, LOGIN, SOLD, WebError
from app.recovery import temporary


def read_timeout():
    # AnyIO may be waiting for TLS data when the read deadline cancels the task.
    try:
        try:
            raise ssl.SSLWantReadError()
        except ssl.SSLWantReadError:
            raise asyncio.CancelledError()
    except asyncio.CancelledError as cancelled:
        deadline = TimeoutError()
        deadline.__cause__ = cancelled
        error = httpx.ReadTimeout("sensitive-timeout-detail")
        error.__cause__ = deadline
        return error


class ReadClassification(unittest.TestCase):
    def test_tls_flow_control_does_not_hide_timeouts_or_real_tls_errors(self):
        self.assertTrue(temporary(read_timeout()))
        connect = httpx.ConnectTimeout("connect")
        connect.__cause__ = ssl.SSLWantWriteError()
        self.assertTrue(temporary(connect))
        for cause in (ssl.SSLCertVerificationError(), ssl.SSLError()):
            connect.__cause__.__context__ = cause
            self.assertFalse(temporary(connect))
        self.assertFalse(temporary(ssl.SSLWantReadError()))
        self.assertFalse(temporary(WebError("manual")))


class ReadRecovery(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def test_repeated_timeouts_back_off_and_recover_in_read_only_mode(self):
        await self.login()
        with patch.object(self.svc.web.api, "_post", side_effect=read_timeout()):
            await self.svc.probe()
            first = await self.dash()
            self.assertFalse(first["online"] or first["connection"]["manual"])
            self.assertTrue(first["connection"]["retry_at"])
            self.svc.connection.due = 0
            await self.svc.reconnect()
        d = await self.dash()
        self.assertEqual(d["connection"]["failures"], 2)
        self.assertEqual(sum("网络中断" in n["message"] for n in d["notices"]), 1)
        trace = (await self.c.get("/api/diagnostics")).json()["trace"]
        self.assertEqual(trace[0]["outcome"], "读取超时")
        self.assertNotIn("sensitive-timeout-detail", str(trace))
        self.remote.reads.clear()
        self.svc.connection.due = 0
        await self.svc.reconnect()
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertFalse(d["web"]["enabled"] or d["connection"]["retry_at"])
        self.assertEqual(self.remote.reads, [LOGIN, SOLD])
        self.assertFalse(self.remote.sent or self.remote.consign)

    async def test_tls_verification_still_requires_manual_intervention(self):
        await self.login()
        err = httpx.ConnectError("private detail")
        err.__cause__ = ssl.SSLCertVerificationError()
        with patch.object(self.svc.web.api, "_post", side_effect=err):
            await self.svc.probe()
        d = await self.dash()
        self.assertTrue(d["connection"]["manual"])
        self.assertFalse(d["connection"]["retry_at"] or d["online"])
        self.assertIn("TLS", d["reason"])
        self.assertNotIn("private detail", d["reason"])

    async def test_lost_consign_response_never_replays_a_write(self):
        await self.enable()
        await self.enqueue()
        api = self.svc.web.api
        original = api._post

        async def lose_receipt(method, data):
            result = await original(method, data)
            if method == CONSIGN:
                raise read_timeout()
            return result

        with patch.object(api, "_post", side_effect=lose_receipt):
            await self.svc.step()
        d = await self.dash()
        self.assertEqual(d["jobs"][0]["status"], "im_only")
        self.assertTrue(d["connection"]["retry_at"])
        self.assertFalse(d["web"]["enabled"])
        self.svc.connection.due = 0
        await self.svc.reconnect()
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertFalse(d["web"]["enabled"])
        self.assertEqual(d["jobs"][0]["status"], "sent")
        self.assertEqual(
            (len(self.remote.sent), len(self.remote.consign), d["stock"]), (1, 1, 1)
        )
