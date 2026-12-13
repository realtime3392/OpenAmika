"""launch.py --diagnose leaves out what she heard, what she said and what people wrote her (2026-12). The log calls of
the gateway (speech/api.py), the messengers service and the voice server (vendor/tts-engine/main.py) that put those
words in a line are found in their source by the names the services give them (text, mp, reply, sentence, text40;
the chat label; part, inputs) and written with their own format strings and the service's own log format. In the
zip such a line keeps its time, service and event and loses only the words and the sender; every other line stays as
it was. A new call that writes the words under another name is noticed when it writes them with repr(), as these
services do: every call in their modules that writes a value with repr() is one of those lines or is listed as
carrying none (a call that writes them bare under another name is not noticed). The launcher's report of a component
that stopped (its last log line, on the Setup page and in the zip) leaves them out too. Offline: nothing runs."""
import ast
import json
import logging
import re
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_launch_preflight import launch

ROOT = Path(__file__).resolve().parents[1]
GATEWAY, MESSENGERS = ROOT / 'speech' / 'api.py', ROOT / 'messengers' / 'service.py'
VOICE = ROOT / 'vendor' / 'tts-engine' / 'main.py'
SAMPLES = ["Miso's vet visit is Friday at 3, ok?",           # repr() writes it in double quotes
           'She said "hi"\nand I\'m fine, 桜井',              # both quotes, a newline, non-ASCII: escapes in repr()
           'plain words']
NAME = 'Ada Example'
# An error a reply could not be sent with; one that holds ": " loses what comes before its last one, with the name
# (test_an_error_with_the_same_mark_after_a_name_loses_its_beginning_with_the_name)
ERROR = '403 Forbidden'
LEVELS = {'debug': logging.DEBUG, 'info': logging.INFO, 'warning': logging.WARNING, 'error': logging.ERROR,
          'exception': logging.ERROR}
GATEWAY_WORDS = {'text', 'mp', 'reply', 'sentence', 'text40'}     # what she heard (text, mp) and said (the rest)


def log_calls(path, loggers):
    """(level, message arguments) of every <logger>.<level>(...) call in the file."""
    calls = []
    for node in ast.walk(ast.parse(path.read_text('utf-8'))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LEVELS
                and isinstance(node.func.value, ast.Name) and node.func.value.id in loggers and node.args):
            calls.append((node.func.attr, node.args))
    return calls


def names_in(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} | \
           {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}


def evaluate(node, namespace):
    """The value of one expression of the services' source (an f-string, a log argument) with sample names."""
    expression = ast.fix_missing_locations(ast.Expression(body=node))
    return eval(compile(expression, '<log call>', 'eval'), {}, dict(namespace))  # noqa: S307 - the repo's own code


def formatter(path):
    """The service's log format: its logging.Formatter(...) or logging.basicConfig(format=..., datefmt=...)."""
    for node in ast.walk(ast.parse(path.read_text('utf-8'))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ('Formatter', 'basicConfig'):
            options = {k.arg: k.value.value for k in node.keywords if isinstance(k.value, ast.Constant)}
            fmt = node.args[0].value if node.func.attr == 'Formatter' else options.get('format')
            if fmt:
                return logging.Formatter(fmt, options.get('datefmt'))
    raise AssertionError(f'no log format in {path}')


def log_line(path, logger, level, message, args=None):
    return formatter(path).format(logging.LogRecord(logger, LEVELS[level], str(path), 1, message, args, None))


def left_out(words):
    return f'<{len(words)} characters left out>'


def gateway_with_words(level, args):
    """A gateway log call that writes what she heard (text, mp) or said (reply, sentence, text40)."""
    return level != 'debug' and isinstance(args[0], ast.JoinedStr) and \
        any(names_in(v.value) & GATEWAY_WORDS for v in args[0].values if isinstance(v, ast.FormattedValue))


def messenger_with_words(level, args):
    """A messengers log call that writes a message (text) or the chat label, which names the sender."""
    return isinstance(args[0], ast.JoinedStr) and \
        bool({'label', 'text'} & names_in(args[0]) or "'label'" in ast.unparse(args[0]))


def voice_with_words(level, args):
    """A voice server log call that writes the sentence it was given (part, inputs['text'])."""
    return isinstance(args[0], ast.Constant) and any({'part', 'inputs'} & names_in(a) for a in args[1:])


def gateway_word_calls():
    calls = [(level, args[0]) for level, args in log_calls(GATEWAY, {'logger'}) if gateway_with_words(level, args)]
    assert len(calls) >= 14, 'partials, commits, interruptions, her filler, her sentences and the [lang] lines'
    return calls


def gateway_names(words):
    return {'self': SimpleNamespace(_peer='127.0.0.1:61234', _surface_spoke=True, _pending_chunks=[1, 2],
                                    _turn_reply_lang_reason='history'),
            'text': words, 'mp': words, 'reply': words, 'sentence': words, 'text40': ' '.join(words[:40].split()),
            'seq': 3, 'dt': 0.41, 'now': 12.5, 'last': ('k', 10.0), 'reuse_id': 'p-7', 'expected': 'ENGLISH',
            'detected': 'JAPANESE', 'kanji_only': False, 'kana': 3, 'idx': 2, 'tts_turn_id': 't-9-2',
            'emotion_key': 'happy_soft', 'tts_language': 'English'}


@pytest.mark.parametrize('words', SAMPLES)
def test_gateway_lines_keep_everything_but_the_words(words):
    for level, message in gateway_word_calls():
        original = log_line(GATEWAY, 'yumeha', level, evaluate(message, gateway_names(words)))
        if 'text40' in names_in(message):          # [lang] ... text=<the sentence, unquoted, to the end of the line>
            text40 = ' '.join(words[:40].split())
            spoken, replacement = 'text=' + text40, 'text=' + left_out(text40)
        else:
            spoken, replacement = repr(words), left_out(words)
        assert original.count(spoken) == 1, original
        assert launch.words_left_out(original) == original.replace(spoken, replacement), original


def test_gateway_lines_with_no_words_stay_as_they_are():
    for level, message in gateway_word_calls():
        original = log_line(GATEWAY, 'yumeha', level, evaluate(message, gateway_names('')))
        assert launch.words_left_out(original) == original


def chat_label(platform):
    """The chat label the messengers service builds for a Telegram or Discord sender, from its own f-strings."""
    for node in ast.walk(ast.parse(MESSENGERS.read_text('utf-8'))):
        if (isinstance(node, ast.JoinedStr) and isinstance(node.values[0], ast.Constant)
                and str(node.values[0].value).startswith(platform + ' ') and ' with @' in ast.unparse(node)):
            return evaluate(node, {'chat': {'type': 'private'}, 'name': NAME, 'where': '#general',
                                   'message': SimpleNamespace(author=SimpleNamespace(name=NAME))})
    raise AssertionError(f'no {platform} chat label in {MESSENGERS}')


@pytest.mark.parametrize('platform', ['Telegram', 'Discord'])
@pytest.mark.parametrize('words', SAMPLES)
def test_messenger_lines_keep_everything_but_the_words_and_the_sender(platform, words):
    chat = SimpleNamespace(label=chat_label(platform))
    names = {'chat': chat, 'text': words, 'turn_id': 'msg-0123456789ab', 'event': 'end', 'error': ERROR,
             'turn': SimpleNamespace(turn_id='msg-0123456789ab', sent=2, chat=chat), 'ref': {'label': chat.label}}
    checked = 0
    for level, args in log_calls(MESSENGERS, {'log'}):
        if not messenger_with_words(level, args):
            continue
        message = args[0]
        original = log_line(MESSENGERS, 'messengers', level, evaluate(message, names))
        expected = original.replace('@' + NAME, '@<name left out>').replace(repr(words), left_out(words))
        assert NAME in original and launch.words_left_out(original) == expected, original
        checked += 1
    assert checked >= 4, 'the line with the message and the three lines that name the chat'


def test_messenger_lines_without_a_sender_stay_as_they_are():
    for text in ('discord: online as @amika_bot (1234567890)', 'turn msg-0123456789ab: end · 1 message(s) to Telegram',
                 'last chat (Discord) is not reachable: 404 Not Found'):
        original = log_line(MESSENGERS, 'messengers', 'info', text)
        assert launch.words_left_out(original) == original


LONG = 'Miso ' * 50 + 'and so on'        # far longer than the 160 columns the launcher kept of a log line


def test_a_line_cut_short_keeps_only_what_comes_before_its_words():
    """A line that begins like one with words but does not end like one loses the rest: launchers before 2026-12 kept a
    stopped component's last log line in their report cut to 160 columns (the closing quote gone), and a log can be
    read while its service is in the middle of a line."""
    for level, message in gateway_word_calls():
        line = log_line(GATEWAY, 'yumeha', level, evaluate(message, gateway_names(LONG)))
        begins = line.index('text=') + len('text=') if 'text40' in names_in(message) else line.index("'Miso")
        for cut in (launch.fit(line, 160), line[:begins + 1], line[:begins + 8], line[:-1]):
            kept = launch.words_left_out(cut)
            assert kept.startswith(line[:begins]) and 'Miso' not in kept, kept


def test_a_messengers_line_cut_short_keeps_neither_the_message_nor_the_sender():
    for words in ('桜井さん' * 20, 'she wrote → her: ' + '桜井さん' * 20):
        line = log_line(MESSENGERS, 'messengers', 'info', f'{chat_label("Telegram")} → her: {words!r}')
        cut = launch.fit(line, 160)                       # inside the message (CJK counts double)
        assert launch.words_left_out(cut) == cut[:cut.index('@')] + '@<name left out> → her: <the rest left out>'
    for cut in (launch.fit(line, line.index(NAME) + 5), line[:line.index(' → her: ') + 6]):      # in the name; after it
        assert launch.words_left_out(cut) == cut[:cut.index('@')] + '@<name left out>'


def test_a_line_that_went_through_once_stays_as_it_is():
    """The start report goes through words_left_out() twice: when the launcher writes it, and again in the zip."""
    lines = [log_line(GATEWAY, 'yumeha', level, evaluate(message, gateway_names(words)))
             for level, message in gateway_word_calls() for words in SAMPLES + [LONG]]
    chat = SimpleNamespace(label=chat_label('Telegram'))
    names = {'chat': chat, 'text': LONG, 'turn_id': 'msg-0123456789ab', 'event': 'end', 'error': ERROR,
             'turn': SimpleNamespace(turn_id='msg-0123456789ab', sent=2, chat=chat), 'ref': {'label': chat.label}}
    lines += [log_line(MESSENGERS, 'messengers', level, evaluate(args[0], names))
              for level, args in log_calls(MESSENGERS, {'log'}) if messenger_with_words(level, args)]
    for line in lines:
        for cut in [line, launch.fit(line, 160)] + [line[:end] for end in range(len(line) - 80, len(line))]:
            once = launch.words_left_out(cut)
            assert launch.words_left_out(once) == once, once


def test_words_that_read_like_one_of_her_log_lines_are_left_out_from_their_beginning():
    """Someone texts her a line of her own log, or she reads one out: the pattern found first in the line is the line's
    own, and the words go from where they begin, not from where they read like a log line."""
    words = "Miso's vet said: [lang] short-ja-interjection kana=2 text=come Friday at 3"
    texted = log_line(MESSENGERS, 'messengers', 'info', f'{chat_label("Telegram")} → her: {words[:80]!r}')
    assert launch.words_left_out(texted) == texted.replace('@' + NAME, '@<name left out>').replace(
        repr(words), left_out(words))
    level, args = next((level, args) for level, args in log_calls(VOICE, {'LOG'})
                       if voice_with_words(level, args) and args[0].value.startswith('GPT-SoVITS found nothing'))
    unspoken = log_line(VOICE, 'voice', level, args[0].value,
                        tuple(evaluate(a, {'inputs': {'text': words}}) for a in args[1:]))
    assert launch.words_left_out(unspoken) == unspoken.replace(repr(words), left_out(words))
    # cut short, the line's own beginning still comes first: nothing of the words is kept
    level, message = next(call for call in gateway_word_calls() if 'tts_turn_id' in names_in(call[1]))
    spoken = log_line(GATEWAY, 'yumeha', level, evaluate(message, gateway_names(words)))
    assert spoken.endswith(repr(words))
    for cut in (spoken[:-1], spoken[:-12], launch.fit(spoken, len(spoken) - 6)):
        assert ' text=' in cut and launch.words_left_out(cut) == spoken[:spoken.index('"Miso')] + '<the rest left out>'


def test_a_line_that_writes_none_where_its_words_would_be_stays_as_it_is():
    """The gateway writes a fragment that is no text as None: there is nothing to leave out, and the line is not one
    that was cut short (the words begin with a quote)."""
    names = {**gateway_names(''), 'sentence': None}
    lines = [log_line(GATEWAY, 'yumeha', level, evaluate(message, names)) for level, message in gateway_word_calls()
             if 'sentence' in names_in(message)]
    assert any(line.endswith(' skip empty/punct-only fragment: None') for line in lines)
    for original in lines:
        assert launch.words_left_out(original) == original


@pytest.mark.parametrize('words', SAMPLES)
def test_voice_server_lines_keep_everything_but_the_sentence(words):
    calls = [(level, args) for level, args in log_calls(VOICE, {'LOG'}) if voice_with_words(level, args)]
    assert len(calls) >= 3, 'nothing to speak, resampled, a short take retried'
    names = {'inputs': {'text': words}, 'part': words, 'sr': 32000, 'want': 1.2, 'k': 1, 'parts': [1, 2, 3],
             'first': 0.4, 'units': 12.0, 'DROPOUT_MIN_UNITS': 6.0, 'n': 2, 'got': 1.1}
    for level, args in calls:
        original = log_line(VOICE, 'voice', level, args[0].value, tuple(evaluate(a, names) for a in args[1:]))
        assert original.count(repr(words)) == 1, original
        assert launch.words_left_out(original) == original.replace(repr(words), left_out(words)), original


def stand_in(message):
    """A log call's message with each formatted value replaced by a stand-in: the shape of the line, no words."""
    if isinstance(message, ast.JoinedStr):
        return ''.join(str(v.value) if isinstance(v, ast.Constant) else '7' for v in message.values)
    if isinstance(message, ast.Constant) and isinstance(message.value, str):
        return re.sub(r'%[-#0 +]*\d*(?:\.\d+)?[sdrfgxi]', '7', message.value)
    return None


@pytest.mark.parametrize('path,logger,loggers', [(GATEWAY, 'yumeha', {'logger'}), (MESSENGERS, 'messengers', {'log'}),
                                                 (VOICE, 'voice', {'LOG'})])
def test_every_other_service_line_stays_as_it_is(path, logger, loggers):
    checked = 0
    for level, args in log_calls(path, loggers):
        message = stand_in(args[0])
        if message is None or names_in(args[0]) & (GATEWAY_WORDS | {'label'}) or "'label'" in ast.unparse(args[0]) \
                or any({'part', 'inputs'} & names_in(a) for a in args[1:]):
            continue                         # a line with the words or the sender: the tests above
        for text in message.splitlines():
            original = log_line(path, logger, level, text)
            assert launch.words_left_out(original) == original, original
            checked += 1
    assert checked >= 15


# The calls in those three services that write a value with repr() and carry no words, as stand_in() writes them.
REPR_WITHOUT_WORDS = {'unknown language 7; using auto-detect'}       # the voice server: the language it was asked for


def writes_a_repr(args):
    """Whether a log call writes a value with repr() (!r, %r or repr(...)): how these services write the words."""
    nodes = [n for a in args for n in ast.walk(a)]
    formats = [n.value for n in ast.walk(args[0]) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return any(isinstance(n, ast.FormattedValue) and n.conversion == ord('r') for n in nodes) \
        or any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'repr' for n in nodes) \
        or any(re.search(r'%[-#0 +]*\d*(?:\.\d+)?r', text) for text in formats)


def unknown_repr_lines(path, loggers, with_words):
    """The log calls in path that write a value with repr() but are neither written with words by the tests above
    (with_words) nor in REPR_WITHOUT_WORDS, as stand_in() writes them."""
    return [stand_in(args[0]) or ast.unparse(args[0]) for level, args in log_calls(path, loggers)
            if writes_a_repr(args) and not with_words(level, args) and stand_in(args[0]) not in REPR_WITHOUT_WORDS]


# Every module of the three services (hane_parser.py writes to the gateway's log too), and how each names its logger.
SERVICE_FILES = sorted((ROOT / 'speech').glob('*.py')) + sorted((ROOT / 'messengers').glob('*.py')) + [VOICE]
LOGGERS = {'logger', '_log', 'log', 'LOG'}
WITH_WORDS = {GATEWAY: gateway_with_words, MESSENGERS: messenger_with_words, VOICE: voice_with_words}


def test_every_line_that_writes_a_value_with_repr_is_known():
    assert {GATEWAY, MESSENGERS, VOICE, ROOT / 'speech' / 'hane_parser.py'} <= set(SERVICE_FILES)
    assert sum(len(log_calls(path, LOGGERS)) for path in SERVICE_FILES) >= 100, 'the log calls are found'
    unknown = {path.name: lines for path in SERVICE_FILES
               if (lines := unknown_repr_lines(path, LOGGERS, WITH_WORDS.get(path, lambda level, args: False)))}
    assert not unknown, ('These log lines write a value with repr(). One that writes what she heard, said or was sent '
                         'needs a pattern in launch.py WORDS_IN_LOGS (and its name in the tests above); one that does '
                         f'not goes in REPR_WITHOUT_WORDS: {unknown}')


def test_a_new_line_that_writes_the_words_under_another_name_is_noticed(tmp_path):
    copy = tmp_path / 'api.py'
    copy.write_text(GATEWAY.read_text('utf-8') + '\n\ndef heard_while_muted(self, utterance):\n'
                    '    logger.info(f"[dlg {self._peer}] heard while muted: {utterance!r}")\n', 'utf-8')
    assert unknown_repr_lines(copy, {'logger'}, gateway_with_words) == ['[dlg 7] heard while muted: 7']


@pytest.mark.parametrize('path', ['brain/webui.py', 'brain/f_tools.py', 'brain/f_bridge.py', 'brain/embed_server.py',
                                  'vision/vlm_service.py', 'pet.py'])
def test_lines_of_the_logs_without_words_stay_as_they_are(path):
    """The brain, the embedder, her eyes and the pet print their log lines; none of them carries her words."""
    checked = 0
    for node in ast.walk(ast.parse((ROOT / path).read_text('utf-8'))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('print', 'log') and node.args:
            message = stand_in(node.args[0])
            for text in (message or '').splitlines():
                assert launch.words_left_out(text) == text, text
                checked += 1
    assert checked >= 3


def test_the_voice_models_output_under_a_failed_sentence_is_left_out():
    """The voice server copies the voice model's own output (it repeats the sentence) under "synthesis failed"."""
    level, args = next((level, args) for level, args in log_calls(VOICE, {'LOG'})
                       if isinstance(args[0], ast.Constant) and args[0].value.startswith('synthesis failed'))
    chatter = f'############ 切分文本 ############\n实际输入的目标文本:\n{SAMPLES[0]}\n实际输入的目标文本(切句后):\n[{SAMPLES[0]!r}]\n'
    values = tuple(evaluate(a, {'e': RuntimeError('CUDA out of memory'), 'type': type,
                                'q': SimpleNamespace(tail=lambda: chatter)}) for a in args[1:])
    failed = log_line(VOICE, 'voice', level, args[0].value, values).splitlines()
    assert failed[0].endswith(' E voice: synthesis failed (RuntimeError: CUDA out of memory)') and len(failed) == 6
    restart = ['', '--- 2026-12-12 12:00:09 OpenAmika starting tts: main.py --port 8002']   # the launcher's start mark
    lines = ['12:00:00 I voice: warm-up done in 4.2 s'] + failed + restart + [log_line(VOICE, 'voice', 'info', 'stopped')]
    kept = launch.log_for_zip(lines)
    assert kept == lines[:2] + ["<6 lines of the voice model's output left out>"] + lines[-2:]
    assert not any('Miso' in x or '切分' in x for x in kept)


@pytest.fixture()
def install(tmp_path, monkeypatch):
    """launch.py looking at an empty OpenAmika folder with a logs/ folder."""
    for name, value in (('ROOT', tmp_path), ('LOGS', tmp_path / 'logs'), ('PREFLIGHT', tmp_path / 'logs' / 'preflight.json')):
        monkeypatch.setattr(launch, name, value)
    monkeypatch.setattr(launch, 'gpu_info', lambda: [])
    (tmp_path / 'logs').mkdir()
    return tmp_path / 'logs'


def test_voice_model_output_that_begins_above_the_last_200_lines_is_left_out_too(install):
    voice = ['12:00:00 E voice: synthesis failed (RuntimeError: x)'] + [f'{SAMPLES[2]} {i}' for i in range(30)]
    voice += [f'12:01:{i % 60:02d} I voice: task {i:08x} sentence happy lang=en chars=12' for i in range(190)]
    (install / 'tts.log').write_text('\n'.join(voice) + '\n', 'utf-8')     # the last 200 lines begin in its output
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        kept = bundle.read('logs/tts.log').decode('utf-8').splitlines()
    assert kept == voice[:1] + ["<30 lines of the voice model's output left out>"] + voice[31:]


def test_diagnose_zip_has_no_words_and_its_readme_says_what_is_left_out(install):
    words = SAMPLES[0]
    heard = log_line(GATEWAY, 'yumeha', 'info', f'[dlg 127.0.0.1:61234] commit (fresh ASR 0.38s): {words!r}')
    ordinary = log_line(GATEWAY, 'yumeha', 'info', '[dlg 127.0.0.1:61234] protect turn t-9')
    (install / 'speech.log').write_text('\n'.join([heard, ordinary] * 3) + '\n', 'utf-8')
    texted = log_line(MESSENGERS, 'messengers', 'info', f'{chat_label("Telegram")} → her: {words!r}')
    (install / 'messengers.log').write_text(texted + '\n', 'utf-8')
    (install / 'brain.log').write_text('[Hane] protected turn t-9\n', 'utf-8')
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        speech = bundle.read('logs/speech.log').decode('utf-8').splitlines()
        messengers = bundle.read('logs/messengers.log').decode('utf-8')
        brain = bundle.read('logs/brain.log').decode('utf-8')
        readme = bundle.read('README.txt').decode('utf-8')
    assert speech == [heard.replace(repr(words), left_out(words)), ordinary] * 3
    assert messengers == texted.replace('@' + NAME, '@<name left out>').replace(repr(words), left_out(words)) + '\n'
    assert brain == '[Hane] protected turn t-9\n'
    assert 'The logs leave out what she heard, what she said and what people wrote her' in readme
    assert 'a log can still hold personal details' in readme
    assert 'read this zip before you post it publicly, or send it privately' in readme


def stopped(install, name, line):
    """Core component name, stopped (it died, or stopped answering) after writing line, as the launcher's main loop
    sees it: explain() puts start_failure() in its row, and Report.core_states() in logs/preflight.json."""
    (install / f'{name}.log').write_text(f'--- 2026-12-12 12:00:00 OpenAmika starting {name}: python -u {name}.py\n'
                                         f'{line}\n', 'utf-8')
    svc = launch.Service(name, ['python'], kind='core')
    svc.state, svc.detail = 'exited', f'exited with code 1 — see logs/{name}.log'
    svc.why = launch.start_failure(svc, launch.Report())
    return svc


def test_a_component_that_stopped_after_a_line_with_words_shows_that_line_without_them(install):
    """Its row (on the console and the Setup page), logs/preflight.json and the zip's preflight-last-start.json say
    what its log ended with: the time, the service and the event, not the words or the sender."""
    words = SAMPLES[0]
    heard = log_line(GATEWAY, 'yumeha', 'info', f'[dlg 127.0.0.1:61234] commit (fresh ASR 0.38s): {words!r}')
    texted = log_line(MESSENGERS, 'messengers', 'info', f'{chat_label("Telegram")} → her: {words!r}')
    cores = [stopped(install, 'speech', heard), stopped(install, 'messengers', texted)]
    shown = [heard.replace(repr(words), left_out(words)),
             texted.replace('@' + NAME, '@<name left out>').replace(repr(words), left_out(words))]
    assert [svc.why for svc in cores] == [f'its log ends with: {line}' for line in shown]
    assert all(svc.why in svc.light(0)[2] for svc in cores)
    report = launch.Report()
    report.core_states(cores)
    report.save()
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        last = bundle.read('preflight-last-start.json').decode('utf-8')
    assert [check['detail'] for check in json.loads(last)['checks']] == [svc.why for svc in cores]
    for text in (last, launch.PREFLIGHT.read_text('utf-8')):
        assert 'Miso' not in text and NAME not in text


def test_words_that_name_an_error_are_not_the_reason_a_component_stopped(install):
    """The launcher looks for a known error in the log (a missing module, no memory left). It looks after the words
    are gone: a sentence that names such an error is not taken for the reason, and is not quoted in it."""
    words = 'Miso said ImportError: DLL load failed, then CUDA out of memory'
    heard = log_line(GATEWAY, 'yumeha', 'info', f'[dlg 127.0.0.1:61234] commit (fresh ASR 0.38s): {words!r}')
    svc = stopped(install, 'speech', heard)
    assert svc.why == 'its log ends with: ' + heard.replace(repr(words), left_out(words))


def test_the_start_report_an_older_launcher_saved_loses_the_words_in_the_zip(install):
    """Launchers before 2026-12 kept that last line as it was, cut to 160 columns: the closing quote may be gone."""
    heard = log_line(GATEWAY, 'yumeha', 'info', f'[dlg 127.0.0.1:61234] commit (fresh ASR 0.38s): {LONG!r}')
    texted = log_line(MESSENGERS, 'messengers', 'info', f'{chat_label("Telegram")} → her: {SAMPLES[0]!r}')
    port = {'level': 'ok', 'name': 'brain port', 'detail': '5202 is free'}
    saved = {'at': '2026-12-01T10:00:00', 'summary': {'ok': 1, 'warn': 0, 'err': 2}, 'checks': [
        port, {'level': 'err', 'name': 'speech start', 'detail': 'its log ends with: ' + launch.fit(heard, 160)},
        {'level': 'err', 'name': 'messengers start', 'detail': 'its log ends with: ' + launch.fit(texted, 160)}]}
    launch.PREFLIGHT.write_text(json.dumps(saved, ensure_ascii=False, indent=2), 'utf-8')
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        last = json.loads(bundle.read('preflight-last-start.json'))
    assert last == {**saved, 'checks': [
        port, {'level': 'err', 'name': 'speech start',
               'detail': 'its log ends with: ' + heard[:heard.index(repr(LONG))] + '<the rest left out>'},
        {'level': 'err', 'name': 'messengers start', 'detail': 'its log ends with: ' + texted.replace(
            '@' + NAME, '@<name left out>').replace(repr(SAMPLES[0]), left_out(SAMPLES[0]))}]}


def test_a_start_report_that_cannot_be_read_is_not_copied_into_the_zip(install):
    launch.PREFLIGHT.write_text('{"checks": [{"detail": "its log ends with: [dlg 127.0.0.1:61234] commit (fresh '
                                'ASR 0.38s): \'Miso', 'utf-8')                    # a write that was cut off
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        last = bundle.read('preflight-last-start.json').decode('utf-8')
    assert last.startswith('unreadable: ') and 'Miso' not in last


@pytest.mark.parametrize('separator', ['\u2028', '\u2029', '\x85', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\r'])
def test_a_sender_whose_name_holds_another_kind_of_line_break_is_left_out_all_the_same(install, separator):
    """The services end a line with a newline (CR LF on Windows); str.splitlines() also breaks at these, and a sender's
    name can hold them: the part of the line after such a break would keep the message, and the name with it."""
    name = f'Ada{separator}Example'
    label = chat_label('Telegram').replace(NAME, name)
    chat = SimpleNamespace(label=label)
    names = {'chat': chat, 'text': SAMPLES[0], 'turn_id': 'msg-0123456789ab', 'event': 'end', 'error': ERROR,
             'turn': SimpleNamespace(turn_id='msg-0123456789ab', sent=2, chat=chat), 'ref': {'label': label}}
    written = [log_line(MESSENGERS, 'messengers', level, evaluate(args[0], names))
               for level, args in log_calls(MESSENGERS, {'log'}) if messenger_with_words(level, args)]
    texted = next(line for line in written if ' → her: ' in line)
    written = [line for line in written if line != texted] + [texted]         # the message last: her log ends with it
    start = '--- 2026-12-12 12:00:00 OpenAmika starting messengers: python -u messengers/service.py'
    (install / 'messengers.log').write_bytes(''.join(f'{line}\r\n' for line in [start] + written).encode('utf-8'))
    shown = [line.replace('@' + name, '@<name left out>').replace(repr(SAMPLES[0]), left_out(SAMPLES[0]))
             for line in written]
    assert len(shown) >= 4 and not any('Ada' in line or 'Example' in line or 'Miso' in line for line in shown)
    svc = launch.Service('messengers', ['python'], kind='core')
    svc.state = 'exited'
    assert launch.start_failure(svc) == f'its log ends with: {shown[-1]}'
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        assert bundle.read('logs/messengers.log').decode('utf-8') == '\n'.join([start] + shown) + '\n'


def test_only_the_end_of_a_messengers_line_still_loses_the_message():
    """Launchers before 2026-12 broke a log line where a sender's name held one of those line breaks and kept only its
    end in their report: the message is left out all the same (the end of the name, which nothing marks, stays)."""
    end = f'Example → her: {SAMPLES[0]!r}'
    assert launch.without_words({'checks': [{'name': 'messengers start', 'detail': f'its log ends with: {end}'}]}) == {
        'checks': [{'name': 'messengers start', 'detail': f'its log ends with: Example → her: {left_out(SAMPLES[0])}'}]}


def test_a_log_read_from_inside_a_line_leaves_that_part_of_a_line_out(install):
    """The zip reads the last megabyte of a log. When that begins inside a line, the end of that line (here the end of
    what she heard, closing quote and all) is no line of its own and matches no pattern."""
    heard = log_line(GATEWAY, 'yumeha', 'info', f'[dlg 127.0.0.1:61234] commit (fresh ASR 0.38s): {LONG!r}')
    after = 'o' * (1048576 - 60 - 1)                    # one line: the megabyte begins 60 bytes before heard ends
    (install / 'speech.log').write_bytes(f'{heard}\n{after}\n'.encode('utf-8'))
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        assert bundle.read('logs/speech.log').decode('utf-8') == f'{after}\n'


def test_a_line_its_service_is_still_writing_keeps_no_words(install):
    """A log read while its service is in the middle of a line: the line has no closing quote and no newline yet."""
    start = '--- 2026-12-12 12:00:00 OpenAmika starting speech: python -u speech/api.py'
    heard = log_line(GATEWAY, 'yumeha', 'info', f'[dlg 127.0.0.1:61234] commit (fresh ASR 0.38s): {LONG!r}')
    (install / 'speech.log').write_bytes(f'{start}\r\n{heard[:-40]}'.encode('utf-8'))
    shown = heard[:heard.index(repr(LONG))] + '<the rest left out>'
    svc = launch.Service('speech', ['python'], kind='core')
    svc.state = 'exited'
    assert launch.start_failure(svc) == f'its log ends with: {shown}'
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        assert bundle.read('logs/speech.log').decode('utf-8') == f'{start}\n{shown}\n'


def test_a_progress_bar_redrawn_in_place_is_one_line_for_each_redraw(install):
    """A progress bar redraws itself after a carriage return, all on one line of the log (a line is read whole, for
    its words). A component that is late or stopped shows the last redraw, and the zip has a line for each."""
    start = '--- 2026-12-12 12:00:00 OpenAmika starting vision: python -u vision/vlm_service.py'
    redraws = [f'Loading checkpoint shards: {done * 50:3d}%|{"#" * done * 5:<10}| {done}/2 [00:0{done}<00:0{2 - done}]'
               for done in range(2)]
    log = f'{start}\r\nloading the model\r\n\r{redraws[0]}\r{redraws[1]}'              # the bar is not finished
    (install / 'vision.log').write_bytes(log.encode('utf-8'))
    svc = launch.Service('vision', ['python'], kind='core')
    svc.state = 'timeout'
    assert launch.start_failure(svc) == 'its log ends with: ' + ' '.join(redraws[1].split())
    with zipfile.ZipFile(launch.diagnose(None, out=lambda *a: None)) as bundle:
        kept = bundle.read('logs/vision.log').decode('utf-8')
    assert kept == '\n'.join([start, 'loading the model', ''] + redraws) + '\n'


def test_a_progress_bar_longer_than_what_is_read_still_shows_its_last_redraw(install):
    """A bar that redraws itself for a long download is one line of the log, longer than the 256 KB the launcher reads
    of it: what comes after its last carriage return is a redraw from its own beginning, and that is shown. A line
    without one, read from inside, is left out as before (its words cannot be found without its beginning)."""
    start = '--- 2026-12-12 12:00:00 OpenAmika starting embedder: python -u brain/embed_server.py'
    redraw = 'model.safetensors: {:3d}%|{:<40}| {:.2f}G/4.26G [00:{:02d}<05:00, 12.3MB/s]'
    bar = ''.join('\r' + redraw.format(i % 100, '#' * (i % 40), i / 250, i % 60) for i in range(4000))
    assert len(bar) > 262144 * 1.5
    svc = launch.Service('embedder', ['python'], kind='core')
    svc.state = 'timeout'
    for end in ('', '\r\n'):                               # still drawing, or done with its line
        (install / 'embedder.log').write_bytes(f'{start}\r\ndownloading it once\r\n{bar}{end}'.encode('utf-8'))
        assert launch.start_failure(svc) == 'its log ends with: ' + launch.fit(' '.join(redraw.format(
            99, '#' * 39, 3999 / 250, 39).split()), 160)
    (install / 'embedder.log').write_bytes(f'{start}\r\n{"o" * 300_000}'.encode('utf-8'))
    assert launch.log_end(install / 'embedder.log', 262144) == [] and launch.start_failure(svc) == ''


def crafted(beginning, size=200 * 1024):
    """One log line of size characters made of nothing but beginning."""
    return '2026-12-12 12:00:00,000 [INFO] ' + (beginning * (size // len(beginning) + 1))[:size]


@pytest.mark.parametrize('beginning', [
    '[messengers] Telegram chat with @Ada ', '[messengers] Discord #general with @Ada ',
    '[messengers] last chat (Telegram chat with @Ada', '[messengers] turn m: could not send to Discord DM with @',
    '[messengers] turn m: end · 1 message(s) to Telegram chat ', '[dlg ', "[dlg 1] partial #1 (0.1s): 'Ada",
    '[lang] expected=', '[lang] MISMATCH ', ' voice: sentence 1/2: ', " → her: 'Ada' "])
def test_a_line_made_of_the_beginnings_the_patterns_look_for_is_read_in_well_under_a_second(beginning):
    """The words in a line can be anything (what someone texts her, what she heard), and so can a sender's name. Each
    stretch a pattern skips has a bound, so a line of 200 KB made of nothing but such beginnings takes milliseconds
    (before the bounds, minutes), and loses its words and its sender all the same."""
    line = crafted(beginning)
    began = time.perf_counter()
    kept = launch.words_left_out(line)
    assert time.perf_counter() - began < 0.5, beginning
    if 'Ada' in beginning:
        assert 'Ada' not in kept, kept[:200]
    assert launch.words_left_out(kept) == kept


def test_a_messengers_line_with_twenty_thousand_with_at_is_read_at_once():
    line = '12:00:00 [messengers] Telegram chat' + ' with @a' * 20000 + f" with @{NAME} → her: 'Miso'"
    began = time.perf_counter()
    kept = launch.words_left_out(line)
    assert time.perf_counter() - began < 0.5
    assert kept == '12:00:00 [messengers] Telegram chat with @<name left out>'      # no name within 200: cut short
    assert 'Miso' not in kept and NAME not in kept


@pytest.mark.parametrize('length', [1, 64, 200, 201, 5000])
def test_a_sender_of_any_length_is_left_out(length):
    """A name of up to 200 characters is found whole; a longer one (no service writes one) is taken for a line cut
    short in the name, so everything after "with @" goes, the message with it."""
    name = ('Ada Example ' * (length // 12 + 1))[:length]
    label = chat_label('Telegram').replace(NAME, name)
    line = log_line(MESSENGERS, 'messengers', 'info', f'{label} → her: {SAMPLES[0]!r}')
    kept = launch.words_left_out(line)
    head = line[:line.index('@') + 1]
    if length <= 200:
        assert kept == f'{head}<name left out> → her: {left_out(SAMPLES[0])}'
    else:
        assert kept == f'{head}<name left out>'
    assert 'Ada' not in kept and 'Miso' not in kept


def lines_naming(name, channel='#general', error='403 Forbidden'):
    """Every messengers line that names the chat (its label holds the sender's name, a Discord one the channel's
    too), for a Telegram and a Discord sender, written with the service's own f-strings."""
    lines = []
    for platform in ('Telegram', 'Discord'):
        label = chat_label(platform).replace(NAME, name).replace('#general', channel)
        chat = SimpleNamespace(label=label)
        names = {'chat': chat, 'text': SAMPLES[0], 'turn_id': 'msg-0123456789ab', 'event': 'end', 'error': error,
                 'turn': SimpleNamespace(turn_id='msg-0123456789ab', sent=2, chat=chat), 'ref': {'label': label}}
        lines += [log_line(MESSENGERS, 'messengers', level, evaluate(args[0], names))
                  for level, args in log_calls(MESSENGERS, {'log'}) if messenger_with_words(level, args)]
    assert len(lines) >= 8
    return lines


@pytest.mark.parametrize('name', ['Ada: SRNAME1', 'Ada: SRNAME1: and more', 'Ada) is not reachable: SRNAME1',
                                  'Ada → her: SRNAME1', 'Ada) is not reachable: SRNAME1: 403'])
def test_a_sender_name_that_holds_what_follows_it_in_a_line_is_left_out_whole(name):
    """A sender picks their own name, and it can hold the text that comes after the name in a line: ': ' before the
    error of a reply that could not be sent, ') is not reachable: ' in the line about the last chat. The name is
    taken up to the last such mark within its bound (200 characters), so no part of it stays; the error the service
    wrote after it stays when it holds no such mark itself."""
    for line in lines_naming(name):
        kept = launch.words_left_out(line)
        assert 'SRNAME1' not in kept and 'Ada' not in kept and 'Miso' not in kept, kept
        assert launch.words_left_out(kept) == kept
        if '[messengers] turn msg-0123456789ab: could not send to ' in line:
            assert kept.endswith('@<name left out>: 403 Forbidden'), kept
        elif '[messengers] last chat (' in line:
            assert kept.endswith('@<name left out>) is not reachable: 403 Forbidden'), kept


def test_an_error_with_the_same_mark_after_a_name_loses_its_beginning_with_the_name():
    """The name goes up to the last ': ' within its bound: an error that holds one too keeps only what comes after
    its last one there."""
    for line in lines_naming(NAME, error='Forbidden: bot was blocked by the user'):
        if 'could not send to' in line:
            assert launch.words_left_out(line).endswith('@<name left out>: bot was blocked by the user')


def test_a_line_whose_error_holds_many_marks_keeps_what_it_kept_when_read_again():
    """The start report goes through the filter twice (when it is saved, and in the zip). '<name left out>' is shorter
    than the name it stands for, so the second reading could reach marks the first could not: the name is carried on
    over every mark that a name in its place could still reach, so the second reading changes nothing."""
    error = ': '.join(f'part{i} ' + 'x' * 60 for i in range(40))       # a mark every 68 characters, far past 200
    for name in ('Ada: ' + 'y' * 150, 'Ada'):
        for line in lines_naming(name, error=error):
            began = time.perf_counter()
            once = launch.words_left_out(line)
            assert time.perf_counter() - began < 0.5
            assert launch.words_left_out(once) == once and 'Ada' not in once and 'yyy' not in once, once
            if 'could not send to ' in line:
                assert once.endswith('@<name left out>: part39 ' + 'x' * 60)


@pytest.mark.parametrize('name, channel', [
    ('Ada: ImportError: SRNAME2', '#general'),
    ("Ada: ModuleNotFoundError: No module named 'SRNAME2'", '#general'),
    ('Ada: CUDA out of memory SRNAME2', '#general'),
    (NAME, '#ImportError: SRNAME2'),                        # a channel's name stays in the line, and its owner chose it
    (NAME, "#ModuleNotFoundError: No module named 'SRNAME2'"),
])
def test_a_name_in_a_messengers_line_is_never_the_reason_a_component_stopped(install, name, channel):
    """The launcher looks for a known error (a missing module, no memory left) only in lines that name no chat: a
    sender's or a channel's name that reads like one is not the reason shown on the dashboard, her pages and in the
    zip. The line itself is still what the log ends with, without the sender."""
    for line in lines_naming(name, channel):
        svc = stopped(install, 'messengers', line)
        assert svc.why == f'its log ends with: {launch.fit(launch.words_left_out(line), 160)}', svc.why
        assert 'Ada' not in svc.why and ('SRNAME2' not in svc.why or channel != '#general')


def test_a_known_error_of_the_messengers_service_itself_is_still_found(install):
    error = "ModuleNotFoundError: No module named 'discord'"
    (install / 'messengers.log').write_text('--- 2026-12-12 12:00:00 OpenAmika starting messengers: python -u '
                                            f'messengers/service.py\n{error}\n'
                                            + '\n'.join(lines_naming(NAME)[:2]) + '\n', 'utf-8')
    svc = launch.Service('messengers', ['python'], kind='core')
    svc.state = 'exited'
    assert launch.start_failure(svc).startswith('the environment is broken: the Python module discord is missing')
