"""Authenticated, fixed-upstream provider bridge. Provider key never enters OpenCode."""
import hmac
from http.server import BaseHTTPRequestHandler
import json
import secrets
import socketserver
import tempfile
import os
import threading
import urllib.error
import urllib.request
from ryt.common import load_json, sha256, write_json
from ryt.diagnostics import BridgeFailure, safe_failure
from ryt.planning import INITIAL_INPUT_LIMIT
from ryt.providers import profile
from ryt.upstream import open_with_retry
from pathlib import Path

LIMITS = load_json((Path(__file__).with_name('locks.json')).read_text())
OUTPUT_TOKENS = LIMITS['output_tokens']
CONTEXT_TOKENS = LIMITS['context_tokens']
# RYT issue 5186: the reading tools closed without a warning, and GLM then asked for its next file through the only tool
# left, the submission. It is told WRAP_UP_TOKENS input tokens, or WRAP_UP_CALLS requests, before they close, and
# CLOSING_TOKENS stay free for the submission. Of 109 sessions on 2026-12-23 and 24 one used more after its tools closed.
CLOSING_TOKENS, CLOSING_CALLS = 25280, 8
WRAP_UP_TOKENS, WRAP_UP_CALLS = 16000, 4


class NoProviderRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise BridgeFailure('provider_redirect')


def open_provider(request, timeout):
    return urllib.request.build_opener(NoProviderRedirect()).open(request, timeout=timeout)


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True



class ProviderBridge:
    def __init__(self, api_key, count_tokens, *, endpoint=None, socket_path=None, profile_id='zai', max_calls=64,
                 submission_path=None, closing_path=None):
        self.profile = profile(profile_id)
        if endpoint is not None and endpoint != self.profile.endpoint:
            raise ValueError('provider endpoint is immutable')
        if type(max_calls) is not int or not 1 <= max_calls <= 64:
            raise ValueError('invalid provider call allocation')
        self.max_calls = max_calls
        self.finalizing = False
        self.submission_path = submission_path
        self.closing_path = closing_path
        self.notices = []
        self.key = api_key
        self.token = secrets.token_hex(32)
        self.count_tokens = count_tokens
        self.records = []
        self.prefill = None
        self.prefill_nonce = secrets.token_hex(16)
        self.receipt_path = None
        self.failed = threading.Event()
        self.closing = threading.Event()
        self.lock = threading.Lock()
        self._socket_temp = None
        if socket_path is None:
            self._socket_temp = tempfile.TemporaryDirectory(prefix='ryt-provider-')
            socket_path = Path(self._socket_temp.name) / 'provider.sock'
        self.socket_path = Path(socket_path)
        self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            raise ValueError('provider bridge socket path already exists')
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                if (self.path != '/v1/chat/completions' or
                        not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + bridge.token)):
                    self.send_error(403, 'endpoint or credential rejected')
                    return
                if bridge.failed.is_set():
                    self.send_error(503, 'provider route retired; session terminated')
                    return
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 0 < length <= 4 * 1024 * 1024:
                        raise BridgeFailure('request_size')
                    payload = load_json(self.rfile.read(length))
                    record = bridge.validate(payload)
                    request = urllib.request.Request(bridge.profile.endpoint, data=json.dumps(payload).encode(),
                        headers={'Authorization': 'Bearer ' + bridge.key, 'Content-Type': 'application/json'})
                    with bridge.open_upstream(request, record) as response:
                        self.send_response(200)
                        self.send_header('Content-Type', response.headers.get('Content-Type', 'text/event-stream'))
                        self.send_header('Cache-Control', 'no-cache')
                        self.end_headers()
                        size = 0
                        for line in response:
                            size += len(line)
                            if size > 16 * 1024 * 1024:
                                raise BridgeFailure('response_size')
                            bridge.observe(record, line)
                            self.wfile.write(line)
                            self.wfile.flush()
                        if not record['finish_reasons']:
                            raise BridgeFailure('missing_terminal')
                except Exception as error:
                    with bridge.lock:
                        if not bridge.failed.is_set():
                            bridge.error = safe_failure(error)
                            bridge.failed.set()
                    try:
                        self.send_error(502, 'provider request failed; session terminated')
                    except OSError:
                        pass

        # GitHub's dedicated runner root plus nested session/attempt directories
        # exceeds sockaddr_un.sun_path. Bind relative to an owned directory FD;
        # the socket still lives in the same private, swept session directory.
        directory_fd = os.open(self.socket_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            address = f'/proc/self/fd/{directory_fd}/{self.socket_path.name}'
            self.server = ThreadingUnixHTTPServer(address, Handler)
        finally:
            os.close(directory_fd)
        os.chmod(self.socket_path, 0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def wait(self, seconds):
        """Back off before resending; True means the bridge is closing and the retry is abandoned."""
        return self.closing.wait(seconds)

    def open_upstream(self, request, record):
        return open_with_retry(lambda: open_provider(request, timeout=600), record, self.wait)

    @staticmethod
    def receipts(messages):
        receipts = set()
        for message in messages:
            if message.get('role') != 'tool':
                continue
            content = message.get('content', '')
            if isinstance(content, str):
                content = [content]
            if not isinstance(content, list):
                continue
            for part in content:
                text = part.get('text', '') if isinstance(part, dict) else part
                if not isinstance(text, str):
                    continue
                try:
                    data = load_json(text)
                except (ValueError, TypeError):
                    continue
                # Every successful MCP tool result is JSON from the trusted tool server.
                # Hash the complete normalized object, not only paginated file reads,
                # so the external verifier can prove context/search/probe/submission
                # results reached an actual provider request unchanged as well.
                if isinstance(data, dict):
                    receipts.add(sha256(json.dumps(data, sort_keys=True)))
        return sorted(receipts)

    def input_packet(self, packet, receipt_path):
        self.prefill = packet
        self.receipt_path = receipt_path
        return ('RYT_REVIEW_PACKET_BEGIN_' + self.prefill_nonce + '\n' +
                json.dumps(packet, ensure_ascii=False) + '\nRYT_REVIEW_PACKET_END_' + self.prefill_nonce)

    def prefill_receipts(self, messages):
        if self.prefill is None:
            return {}
        begin = 'RYT_REVIEW_PACKET_BEGIN_' + self.prefill_nonce + '\n'
        end = '\nRYT_REVIEW_PACKET_END_' + self.prefill_nonce
        for message in messages:
            if message.get('role') != 'user':
                continue
            content = message.get('content', '')
            parts = [content] if isinstance(content, str) else content
            if not isinstance(parts, list):
                continue
            for part in parts:
                text = part.get('text', '') if isinstance(part, dict) else part
                if not isinstance(text, str) or begin not in text:
                    continue
                raw = text.split(begin, 1)[1]
                if end not in raw:
                    raise ValueError('initial input packet truncated')
                actual = load_json(raw.split(end, 1)[0])
                if actual != self.prefill:
                    raise ValueError('initial input packet modified')
                return {path: {'sha256': sha256(diff), 'lines': len(diff.splitlines())}
                        for path, diff in actual['diffs'].items()}
        raise ValueError('complete initial input packet missing from provider request')

    def budget_notice(self, payload, remaining):
        calls = max(0, self.max_calls - len(self.records) - 1)
        reading = remaining - CLOSING_TOKENS
        if reading <= 0 or calls <= CLOSING_CALLS:
            self.finalizing = True
        notice = f' After this request, at most {calls} provider requests remain in this session allocation.'
        if not self.finalizing and (reading <= WRAP_UP_TOKENS or calls <= CLOSING_CALLS + WRAP_UP_CALLS):
            notice += (f' WRAP UP: the reading tools close in about {reading} more input tokens or {calls - CLOSING_CALLS} more '
                'requests, whichever comes first, and do not open again. Read only what a finding or a file '
                'disposition still needs, several reads in one turn, then call ryt_submit_review with the finished review.')
        if self.finalizing:
            # Only the trusted MCP server writes this file, after all submission checks.
            submitted = self.submission_path is not None and self.submission_path.is_file()
            # The tool list stays whole: it stands in front of the messages, so a shorter one made all of the input new.
            # The tool server refuses the reading tools from here on, because of this file.
            if self.closing_path is not None:
                self.closing_path.touch()
            if isinstance(payload.get('tools'), list):
                payload['tool_choice'] = ('none' if submitted else
                    {'type': 'function', 'function': {'name': 'ryt_submit_review'}})
            notice += (' FINALIZATION PHASE: investigation tools are now closed to reserve context for the '
                'structured result and its receipt. All existing messages and complete assigned diffs remain. '
                'Use ryt_submit_review with every assigned file disposition and supported findings, then finish. '
                'The reading tools do not open again and a submission cannot read a file: the first accepted one is the '
                'review, so write it now from what you have read. '
                'Disclose unresolved uncertainty and limitations honestly; never invent a clean result or '
                'claim unfinished inspection completed. A chat-only response does not complete this review.')
            if submitted:
                notice += ' The trusted submission was accepted. Read its tool receipt and finish with a brief acknowledgment.'
        return notice

    def replay_notices(self, messages):
        """Put each notice back where it stood. OpenCode does not keep them, and without them the input is the same as in
        the call before only up to the first one that is gone."""
        places = {}
        for position, digest, notice in self.notices:
            if position <= len(messages) and sha256(json.dumps(messages[:position], sort_keys=True)) == digest:
                places.setdefault(position, []).append(notice)
        result = list(places.get(0, []))
        for position, message in enumerate(messages, 1):
            result += [message, *places.get(position, [])]
        return result

    def validate(self, payload):
        if payload.get('model') != self.profile.model or not isinstance(payload.get('messages'), list):
            raise ValueError('wrong model or messages')
        if payload.get('stream') is not True:
            raise ValueError('streaming required for completion evidence')
        # The bridge owns provider routing. OpenCode and reviewed text cannot select
        # another OpenRouter endpoint, even if they supply a provider field.
        payload.pop('provider', None)
        routing = None
        if self.profile.provider_only is not None:
            routing = {'only': [self.profile.provider_only], 'allow_fallbacks': False}
            payload['provider'] = routing
        requested = payload.pop('max_completion_tokens', payload.get('max_tokens', OUTPUT_TOKENS))
        if type(requested) is not int or requested < 1:
            raise BridgeFailure('output_limit')
        payload['reasoning_effort'] = self.profile.reasoning_effort
        payload.pop('enable_thinking', None)
        payload['max_tokens'] = min(requested, OUTPUT_TOKENS)
        payload['stream_options'] = {'include_usage': True}
        # A trusted budget notice is never a replacement for history: OpenCode retains its full original conversation.
        # It stands LAST: its numbers differ in every call, and the provider reuses (and bills at a quarter) only a start
        # that is the same as before. At the front it made 99.5% of the input new, of which 85% was the call before.
        # The notices of the calls before go back to their places, so each request starts with the whole one before it.
        # Only the first one holds the standing advice: it stays in the conversation, and room for reading is kept.
        original = payload['messages']
        place = len(original), sha256(json.dumps(original, sort_keys=True))
        payload['messages'] = self.replay_notices(original)
        before_notice = self.count_tokens(json.dumps(payload))
        remaining = CONTEXT_TOKENS - OUTPUT_TOKENS - 1024 - before_notice
        finalization = self.budget_notice(payload, remaining)
        advice = ('' if len(payload['messages']) > len(original) else
            ' Investigate only this session assigned files and relevant '
            'cross-file contracts. If fewer than 20000 remain, avoid redundant broad reads and '
            'finalize supported findings and file dispositions. Never invent a clean result '
            'or claim unfinished inspection completed. Do not ask for repeated full repository dumps.')
        notice = {'role': 'system', 'content':
            f'RYT SESSION CONTEXT: approximately {remaining} input tokens remain after the full '
            '32K output reservation.' + advice + finalization}
        payload['messages'].append(notice)
        # Bound context without secretly clipping/compacting the model's inputs.
        tokens = self.count_tokens(json.dumps(payload))
        if tokens > CONTEXT_TOKENS - OUTPUT_TOKENS - 1024:
            raise BridgeFailure('context_limit')
        if not self.records and self.prefill is not None and tokens > INITIAL_INPUT_LIMIT:
            # A bad plan is rejected before spending a model request, not halfway through review.
            raise BridgeFailure('context_limit')
        prefilled = self.prefill_receipts(payload['messages'])
        with self.lock:
            if self.failed.is_set():
                raise BridgeFailure('route_retired')
            if prefilled and self.receipt_path is not None:
                write_json(self.receipt_path, prefilled)
            if len(self.records) >= self.max_calls:
                raise BridgeFailure('call_limit')
            record = {'model': payload['model'], 'provider': self.profile.provider,
                      'reasoning_effort': self.profile.reasoning_effort,
                      'thinking_enabled': self.profile.thinking_enabled,
                      'finalization_only': self.finalizing,
                      'request_sha256': sha256(json.dumps(payload, sort_keys=True)),
                      'estimated_input_tokens': tokens,
                      'remaining_input_tokens': CONTEXT_TOKENS - OUTPUT_TOKENS - 1024 - tokens, 'max_output_tokens': payload['max_tokens'], 'finish_reasons': [], 'usage': {}, 'reported_models': [],
                      'tool_results_sha256': self.receipts(payload['messages']), 'prefilled_files': prefilled}
            if routing is not None:
                record['provider_routing'] = routing
            self.records.append(record)
            self.notices.append((*place, notice))
        return record

    def observe(self, record, line):
        if not line.startswith(b'data:'):
            return
        text = line[5:].strip()
        if text == b'[DONE]':
            return
        try:
            data = load_json(text)
        except (ValueError, TypeError):
            raise BridgeFailure('stream_json') from None
        if not isinstance(data, dict):
            raise BridgeFailure('stream_json')
        if data.get('error'):
            raise BridgeFailure('stream_error')
        model = data.get('model')
        if model and model.lower() != self.profile.model:
            raise BridgeFailure('reported_model')
        if model and model not in record['reported_models']:
            record['reported_models'].append(model)
        if data.get('usage'):
            record['usage'] = data['usage']
        for choice in data.get('choices', []):
            reason = choice.get('finish_reason')
            if reason:
                record['finish_reasons'].append(reason)
                if reason not in ('stop', 'tool_calls'):
                    raise BridgeFailure('finish_length' if reason == 'length' else
                                        'finish_filter' if reason == 'content_filter' else 'finish_other')

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.key = ''
        try:
            self.socket_path.unlink(missing_ok=True)
        finally:
            if self._socket_temp is not None:
                self._socket_temp.cleanup()

    @property
    def url(self):
        return 'http://127.0.0.1:8765/v1'
