"""speech/api.py /ws/dialog: a page that goes away frees her session, whatever she is still working on.

One dialog session runs at a time. A speech recognition that took 219 s (2026-12-22) kept the session of a phone that
had long gone, and each of its reconnects was told "OpenAmika is open in another tab". The handler is lifted out of the
source, as in test_wipe_proxy.py: the server itself needs a GPU stack.
"""
import ast
import asyncio
import copy
import json
import re
import time
import unittest
from types import SimpleNamespace

from test_wipe_proxy import SOURCE, Connection, Socket

TREE = ast.parse(SOURCE.read_text(encoding='utf-8'))
GONE = {'type': 'websocket.disconnect'}
PCM = {'type': 'websocket.receive', 'bytes': b'pcm'}

MAY_WAIT = 10


def said(text):
    return {'type': 'websocket.receive', 'text': json.dumps({'type': 'text', 'text': text})}


class Page(Socket):
    """A page's socket: what it sends arrives when the test puts it there."""

    def __init__(self, *messages):
        super().__init__()
        self.sent = asyncio.Queue()
        for message in messages:
            self.sent.put_nowait(message)

    async def receive(self):
        return await self.sent.get()


class Link(Connection):
    _connected = True

    async def connect(self):
        pass


class DialogGoneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        test = self
        self.sessions, self.logged = [], []
        self.connecting = None                     # an Event: her brain answers its connect only once it is set

        class Dialog:
            SAMPLE_RATE, FRAME_SAMPLES = 16000, 512

            def __init__(self, ws):
                self.ws, self.hane, self.tts = ws, Link(), Link()
                self._pending_partial, self._peer = None, 'test'
                self.heard, self.started, self.finish = [], asyncio.Event(), asyncio.Event()
                if test.connecting is not None:
                    self.hane.connect = test.connecting.wait
                test.sessions.append(self)

            async def _send(self, event):
                pass

            async def feed_pcm(self, data):        # a recognition: it ends when the test says so
                self.started.set()
                await self.finish.wait()
                self.heard.append(data)

            async def on_text(self, data):
                if data['text'] == 'break':
                    raise RuntimeError('her work failed')
                self.heard.append(data['text'])

        def log(line, *args):
            self.logged.append(line)
        self.ns = {'asyncio': asyncio, 'json': json, 'WebSocket': Socket, 'DialogSession': Dialog,
                   'WebSocketDisconnect': type('WebSocketDisconnect', (Exception,), {}),
                   'logger': SimpleNamespace(warning=log, exception=log), '_dialog_sessions': set(),
                   '_wipe_in_progress': False, '_dialog_active': False, '_dialog_owner': None}
        nodes = [copy.deepcopy(n) for n in TREE.body
                 if isinstance(n, ast.AsyncFunctionDef) and n.name in {'ws_dialog', '_dialog_run', '_dialog_work'}]
        for node in nodes:
            node.decorator_list = []
        exec(compile(ast.Module(nodes, type_ignores=[]), '<dialog>', 'exec'), self.ns)

    def grace(self, seconds):
        self.ns['_dialog_run'].__defaults__ = (seconds, MAY_WAIT)

    async def recognizing(self, page):
        """ws_dialog on page, up to the moment her recognition runs: (the handler's task, her session)."""
        handler = asyncio.create_task(self.ns['ws_dialog'](page))
        while not self.sessions:
            await asyncio.sleep(0)
        await asyncio.wait_for(self.sessions[0].started.wait(), 5)
        return handler, self.sessions[0]

    def assert_free(self):
        self.assertFalse(self.ns['_dialog_active'])
        self.assertIsNone(self.ns['_dialog_owner'])
        self.assertEqual(self.ns['_dialog_sessions'], set())
        for session in self.sessions:
            self.assertTrue(session.hane.disconnected and session.tts.disconnected)

    async def test_a_page_that_goes_during_a_slow_recognition_frees_her_for_the_next(self):
        self.grace(0.05)
        page = Page(PCM)
        handler, session = await self.recognizing(page)
        page.sent.put_nowait(GONE)
        await asyncio.wait_for(handler, 5)         # its recognition never ends
        self.assert_free()
        self.assertEqual(session.heard, [])
        self.assertTrue(any('unfinished work' in line for line in self.logged))
        again = Page(said('hello again'), GONE)
        await asyncio.wait_for(self.ns['ws_dialog'](again), 5)
        self.assertEqual([m['type'] for m in again.messages], ['ready'])
        self.assertEqual(self.sessions[1].heard, ['hello again'])

    async def test_a_page_that_stays_keeps_her_however_slow_she_is(self):
        self.grace(0.01)
        page = Page(PCM)
        handler, session = await self.recognizing(page)
        await asyncio.sleep(0.1)                   # ten times the grace
        self.assertFalse(handler.done())
        other = Page()
        await self.ns['ws_dialog'](other)
        self.assertIn('another tab', other.messages[0]['message'])
        session.finish.set()
        while not session.heard:
            await asyncio.sleep(0)
        page.sent.put_nowait(GONE)
        await asyncio.wait_for(handler, 5)
        self.assertEqual(session.heard, [b'pcm'])
        self.assert_free()

    async def test_work_that_ends_within_the_grace_is_finished(self):
        self.grace(5)
        handler, session = await self.recognizing(Page(PCM, said('and this'), GONE))
        await asyncio.sleep(0.05)                  # the page has gone by now
        session.finish.set()
        await asyncio.wait_for(handler, 2)
        self.assertEqual(session.heard, [b'pcm', 'and this'])        # in order, nothing lost
        self.assertEqual(self.logged, [])
        self.assert_free()

    async def test_sound_that_piles_up_behind_slow_work_is_bounded_and_ends_the_session(self):
        self.grace(5)
        page = Page(PCM)
        page.close = lambda **how: self.closed(page, how)
        handler, session = await self.recognizing(page)
        for _ in range(MAY_WAIT + 5):
            page.sent.put_nowait(PCM)
        await asyncio.wait_for(handler, 2)         # no grace: nobody waits for the rest
        self.assertEqual(self.logged, ['[dlg test] too much waits behind her unfinished work; the page is let go'])
        self.assertGreater(page.sent.qsize(), 0)   # it stopped reading
        self.assertEqual(page.how, {'code': 1013})
        self.assertEqual(session.heard, [])
        self.assert_free()

    async def test_a_page_that_drops_during_slow_work_is_let_in_when_it_connects_again(self):
        use = (SOURCE.parents[1] / 'ui' / 'use.js').read_text(encoding='utf-8')
        again_s = int(re.search(r'reconnectTimer = setTimeout\(connect, (\d+)\)', use)[1]) / 1000
        page = Page(PCM)
        handler, _ = await self.recognizing(page)
        page.sent.put_nowait(GONE)
        await asyncio.sleep(again_s)
        self.assertTrue(handler.done())            # with the grace it ships with
        self.assert_free()

    async def test_a_page_that_goes_with_as_much_waiting_as_may_wait_has_gone(self):
        self.grace(5)
        page = Page(PCM)
        handler, session = await self.recognizing(page)
        for message in [PCM] * MAY_WAIT + [GONE]:
            page.sent.put_nowait(message)
        await asyncio.sleep(0.05)
        session.finish.set()
        await asyncio.wait_for(handler, 2)
        self.assertEqual((len(session.heard), self.logged), (MAY_WAIT + 1, []))
        self.assert_free()

    async def test_sound_she_keeps_up_with_is_never_too_much(self):
        self.grace(5)
        page = Page(PCM)
        handler, session = await self.recognizing(page)
        session.finish.set()
        for _ in range(3 * MAY_WAIT):                  # three times what may wait, and she takes each as it comes
            page.sent.put_nowait(PCM)
            await asyncio.sleep(0)
        page.sent.put_nowait(GONE)
        await asyncio.wait_for(handler, 5)
        self.assertEqual(len(session.heard), 3 * MAY_WAIT + 1)
        self.assert_free()

    async def closed(self, page, how):
        page.how = how

    async def test_an_idle_page_that_goes_is_let_go_at_once(self):
        self.grace(5)
        began = time.monotonic()
        await asyncio.wait_for(self.ns['ws_dialog'](Page(GONE)), 4)
        self.assertLess(time.monotonic() - began, 1)
        self.assert_free()

    async def test_a_page_that_goes_while_she_still_connects_frees_her(self):
        self.grace(0.05)
        self.connecting = asyncio.Event()          # never set
        await asyncio.wait_for(self.ns['ws_dialog'](Page(GONE)), 5)
        self.assert_free()

    async def test_failing_work_ends_the_session_and_is_logged(self):
        await asyncio.wait_for(self.ns['ws_dialog'](Page(said('break'))), 5)       # the page itself stays
        self.assertEqual(self.logged, ['OpenAmika dialog failed'])
        self.assert_free()

    async def test_a_cancelled_handler_leaves_nothing_running(self):
        before = asyncio.all_tasks()
        handler, _ = await self.recognizing(Page(PCM))
        handler.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await handler
        self.assertEqual(asyncio.all_tasks() - before, set())
        self.assert_free()


if __name__ == '__main__':
    unittest.main()
