"""Minimal stdio MCP: snapshot data and sandboxed probes, never GitHub or host access."""
import json
from pathlib import Path
import re
import sys
from ryt.common import confined, load_json, read_text, sha256, write_json
from ryt.probe import run_probe

PAGE_LINES = 240
PAGE_BYTES = 8000
OUTPUT_BYTES = 32768

# RYT issue 4850: the first accepted submission is the review, and GLM often sent a draft first ("placeholder - will be
# replaced before final submission"), which then stood as the review of 123 of 479 files in one day. The real analyses
# of that day had at least 170 characters and 21 different words; no draft had more than 62 characters or 9 words.
# The control's evidence check (scripts/pr-review-mirrobot-evidence.mjs in the application repository) applies the same rule.
ANALYSIS_CHARACTERS, ANALYSIS_WORDS = 80, 12
DRAFT_WORDS = 20
DRAFT = re.compile(r'place[\s_-]*holder|lorem ipsum|\b(?:tbd|todo|fixme)\b|^\W*(?:draft|dummy|test|wip)\W*$'
                   r'|\b(?:to|will) be (?:replaced|filled|written|completed|added|provided)\b'
                   r'|\bnot (?:a |the |yet )?(?:final|submitting)\b|\b(?:final|real) (?:submission|disposition|review)\b', re.I)


# RYT issue 5186: a longer text can say the same thing, "findings are being finalized and the real complete review follows
# in a later call". One that calls its own submission unfinished is refused at any length. None of the 832 real analyses
# of 2026-12-23 and 24 matches; the ten that match were all stand-ins.
UNFINISHED = re.compile('|'.join([
    r'\b(?:real|genuine|erroneous|probe|placeholder|separate\s+(?:full|complete))[\s-]+(?:[\w-]+\s+){0,2}'
    r'(?:submission|disposition)s?\b',
    # A product has a final submission too, so this one must speak of what comes later.
    r'\b(?:before|see|in|until)\s+(?:(?:the|my)\s+)?final\s+(?:submission|disposition)\b',
    r'\bfinal\s+(?:submission|disposition)\s+(?:to\s+follow|follows|will\s+follow)\b',
    r'\b(?:this|my)\s+(?:partial|rejected|draft|premature|incomplete|early|first)\s+(?:submission|disposition|attempt)\b',
    r'\bthis\s+attempt\b(?=[^.]{0,40}\b(?:verdict|review)\b)|\b(?:this|my)\s+submission\s+attempt\b',
    r'\bnot\s+(?:this\s+\w+\s+)?(?:as\s+)?(?:(?:a|the|my)\s+)?(?:final|real|complete)\s+(?:review|verdict)\b',
    r'\b(?:submission|disposition|review|probe)\b[^.;]{0,60}\bsent\s+in\s+error\b',
    r'\b(?:review|verdict|analysis|findings?)\s+(?:(?:will|to)\s+)?follows?\s+'
    r'(?:in\s+(?:an?|the|my)\s+(?:later|next|separate|second|final|following)|later|separately|after|once)\b',
    r'\bfindings?\s+(?:(?:are|is)\s+)?(?:still\s+)?(?:being\s+finali[sz]ed|pending)\b',
    r'\bwhile\s+(?:(?:the|my)\s+)?investigation\s+continues\b',
]), re.I)
# Only a text of a few words is held to this one: "pending", "None established yet."
NOT_YET = re.compile(r'^\W*(?:pending|in progress|(?:[\w-]+\W+){0,3}(?:yet|so far))\W*$', re.I)


def different_words(text):
    return len(set(re.findall(r'[^\W_]+', text.lower())))


def substantive(text):
    """Whether this text can be the review of one file. One that talks of itself as a draft needs more words."""
    if not isinstance(text, str) or len(text.strip()) < ANALYSIS_CHARACTERS or UNFINISHED.search(text):
        return False
    return different_words(text) >= (DRAFT_WORDS if DRAFT.search(text) else ANALYSIS_WORDS)


def filler(text):
    """Whether a section or a finding is a stand-in for text. "None" and "Low" are answers; "TBD" and "..." are not."""
    words = different_words(text)
    if words == 0 or UNFINISHED.search(text):
        return True
    return words < ANALYSIS_WORDS and (DRAFT.search(text) or NOT_YET.search(text)) is not None


def finished(text):
    """The end of a refusal: the words that call this submission unfinished, and what to send instead."""
    match = UNFINISHED.search(text) if isinstance(text, str) else None
    if match is None:
        return ''
    return (f'. The words "{match[0]}" speak of another submission. There is no later call and nothing was recorded: '
            'send the finished review now, about the code only, and name what you could not read as a limitation')


class SubmissionValidationError(ValueError):
    """Only trusted field names and codes may enter published tool diagnostics."""
    def __init__(self, code, field, message):
        super().__init__(message)
        self.diagnostic = {'code': code, 'field': field}


def integer(value, minimum=0, maximum=10000000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError('integer outside allowed range')
    return value


def finding_line(issue, key, index, minimum):
    try:
        return integer(issue.get(key), minimum)
    except ValueError:
        field = f'review.key_issues_to_review[{index}].{key}'
        raise SubmissionValidationError('finding_line_invalid', field,
            f'{field} is required and must be a positive integer no greater than 10000000; '
            'end_line must be at least start_line. Preserve the finding and correct this field.') from None


def schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}

S = {'type': 'string'}
I = {'type': 'integer', 'minimum': 0}
TOOLS = [
 {'name': 'review_context', 'description': 'Get mandatory changed-file list, prior bot findings and untrusted PR context.',
  'inputSchema': schema({})},
 {'name': 'read_context', 'description': 'Read paginated PR description, linked requirements, trusted repo guidance or prior findings as data. Follow next_offset for the complete section.',
  'inputSchema': schema({'section': S, 'offset': I, 'path': S, 'ordinal': I}, ['section'])},
 {'name': 'read_diff', 'description': 'Revisit a page of an assigned file diff when useful. The full diff was already delivered in the verified initial packet; redundant rereading is not required.',
  'inputSchema': schema({'path': S, 'offset': I}, ['path'])},
 {'name': 'list_files', 'description': 'Browse the immutable head repository snapshot; follow pagination.',
  'inputSchema': schema({'prefix': S, 'offset': I})},
 {'name': 'read_file', 'description': 'Read source outside the diff or surrounding callers/tests. Paths are relative to the read-only snapshot; head or base.',
  'inputSchema': schema({'path': S, 'offset': I, 'revision': {'type': 'string', 'enum': ['head', 'base']}}, ['path'])},
 {'name': 'search', 'description': 'Literal source search across head snapshot. Returns paginated line matches; no regex execution.',
  'inputSchema': schema({'query': S, 'prefix': S, 'offset': I}, ['query'])},
 {'name': 'run_probe', 'description': 'Run a bounded Python/JavaScript scratch probe with read-only /repo, NO NETWORK or credentials. No dependencies installed. Exit1 may demonstrate a bug; do not call a failed probe a passed test.',
  'inputSchema': schema({'language': {'type': 'string', 'enum': ['python', 'javascript']}, 'code': S}, ['language', 'code'])},
 {'name': 'submit_review', 'description': 'Submit the completed review once all assigned files are analyzed. Complete initial diff delivery counts; do not reread every diff just for accounting. Use exactly the declared fields. The first accepted submission is final and ends the review: never send a draft, a test or placeholder text. GitHub publication occurs outside the agent.',
  'inputSchema': schema({'files': {'type': 'array', 'minItems': 1,
       'items': schema({'path': S, 'analysis': {'type': 'string', 'minLength': ANALYSIS_CHARACTERS}}, ['path', 'analysis'])},
    'review': schema({
       'key_issues_to_review': {'type': 'array', 'items': schema({
          'relevant_file': S, 'issue_header': {'type': 'string', 'minLength': 1},
          'issue_content': {'type': 'string', 'minLength': 1},
          'start_line': {'type': 'integer', 'minimum': 1}, 'end_line': {'type': 'integer', 'minimum': 1}},
          ['relevant_file', 'issue_header', 'issue_content', 'start_line', 'end_line'])},
       'security_concerns': {'type': 'string', 'minLength': 1},
       'risk_level': {'type': 'string', 'minLength': 1},
       'merge_recommendation': {'type': 'string', 'minLength': 1},
       'relevant_tests': S, 'estimated_effort_to_review_[1-5]': {'type': 'integer', 'minimum': 1, 'maximum': 5}},
       ['key_issues_to_review', 'security_concerns', 'risk_level', 'merge_recommendation'])},
    ['files', 'review'])},
]


class RepositoryTools:
    def __init__(self, data, output, max_tools=384):
        if type(max_tools) is not int or not 1 <= max_tools <= 384:
            raise ValueError('invalid tool allocation')
        self.max_tools = max_tools
        self.data = Path(data)
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.context = load_json(read_text(self.data / 'context.json', 4 * 1024 * 1024))
        self.diffs = load_json(read_text(self.data / 'diffs.json', 16 * 1024 * 1024))
        self.coverage = {name: set() for name in self.diffs}
        self.events = []
        self.fatal = False
        self.submitted = False
        self.finding_count_attempted = 0

    def page(self, text, offset):
        lines = text.splitlines(keepends=True)
        integer(offset, maximum=len(lines))
        selected, size = [], 0
        for line in lines[offset:offset + PAGE_LINES]:
            size += len(json.dumps(line, ensure_ascii=False).encode())
            if size > PAGE_BYTES:
                if not selected:
                    raise ValueError('single line exceeds inspection budget')
                break
            selected.append(line)
        end = offset + len(selected)
        return {'text': ''.join(selected), 'offset': offset, 'end': end, 'total_lines': len(lines),
                'next_offset': end if end < len(lines) else None, 'sha256': sha256(text)}

    def available(self, prefix=''):
        if prefix:
            confined(self.data / 'head', prefix.rstrip('/'))
        return [p for p in sorted(self.context['snapshot_files']) if p.startswith(prefix)]

    def execute(self, name, args):
        if len(self.events) >= self.max_tools:
            raise ValueError('tool-call limit exceeded')
        if self.submitted:
            raise ValueError('review already finalized')
        if name == 'review_context':
            keys = ('head', 'base', 'required_files', 'review_type', 'history_limited', 'snapshot_unavailable')
            result = {key: self.context[key] for key in keys if key in self.context}
            result['context_sections'] = list(self.context.get('sections', {}))
            return result
        if name == 'read_context':
            section = args['section']
            if section not in self.context.get('sections', {}):
                raise ValueError('unknown context section')
            value = self.context['sections'][section]
            if 'ordinal' in args:
                if section != 'prior_findings' or not isinstance(value, list) or 'path' in args:
                    raise ValueError('ordinal selects one prior finding without a path filter')
                ordinal = integer(args['ordinal'], maximum=len(value)-1)
                finding = value[ordinal]
                return {**{k: v for k, v in finding.items() if k != 'body'}, 'section': section,
                        'ordinal': ordinal, **self.page(finding['body'], args.get('offset', 0))}
            if 'path' in args:
                if section != 'prior_findings' or not isinstance(value, list):
                    raise ValueError('path filter applies only to prior findings')
                confined(self.data / 'head', args['path'])
                value = [finding for finding in value if finding.get('path') == args['path']]
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            return {'section': section, **self.page(text, args.get('offset', 0))}
        if name == 'read_diff':
            path = args['path']; offset = args.get('offset', 0)
            if path not in self.diffs:
                raise ValueError('file is not in this required diff chunk')
            page = self.page(self.diffs[path], offset)
            return {'path': path, **page}
        if name == 'list_files':
            paths = self.available(args.get('prefix', ''))
            offset = integer(args.get('offset', 0), maximum=len(paths))
            return {'files': paths[offset:offset+20], 'total': len(paths),
                    'next_offset': offset + 20 if offset + 20 < len(paths) else None}
        if name == 'read_file':
            revision = args.get('revision', 'head')
            if revision not in ('head', 'base'):
                raise ValueError('unknown snapshot revision')
            path = confined(self.data / revision, args['path'])
            return {'path': args['path'], 'revision': revision, **self.page(read_text(path), args.get('offset', 0))}
        if name == 'search':
            query = args['query']
            if not isinstance(query, str) or not query or len(query) > 512:
                raise ValueError('invalid literal search')
            matches = []
            for path in self.available(args.get('prefix', '')):
                try:
                    text = read_text(confined(self.data / 'head', path))
                except (ValueError, UnicodeDecodeError):
                    continue
                for line, content in enumerate(text.splitlines(), 1):
                    if query in content:
                        matches.append({'path': path, 'line': line, 'excerpt': content[:300]})
                        if len(matches) >= 5000:
                            break
                if len(matches) >= 5000:
                    break
            offset = integer(args.get('offset', 0), maximum=len(matches))
            return {'matches': matches[offset:offset+20], 'matches_collected': len(matches),
                    'truncated': len(matches) >= 5000,
                    'next_offset': offset+20 if offset+20 < len(matches) else None}
        if name == 'run_probe':
            result = run_probe(args['language'], args['code'], self.data / 'head')
            if result['exit_code'] == 'timeout':
                self.fatal = True
            return result
        if name == 'submit_review':
            return self.submit(args)
        raise ValueError('unregistered tool')

    def submit(self, args):
        if self.fatal:
            raise ValueError('a fatal inspection/probe failure prevents completion')
        prefill_path = self.output / 'prefill.json'
        if prefill_path.exists():
            receipts = load_json(read_text(prefill_path))
            for path, text in self.diffs.items():
                receipt = receipts.get(path)
                if receipt is not None:
                    if receipt != {'sha256': sha256(text), 'lines': len(text.splitlines())}:
                        raise ValueError('trusted input receipt mismatch')
                    self.coverage[path].update(range(receipt['lines']))
        missing = {p: len(t.splitlines())-len(self.coverage[p]) for p, t in self.diffs.items()
                   if len(t.splitlines()) != len(self.coverage[p])}
        if missing:
            raise ValueError('undelivered diff pages: ' + json.dumps(missing))
        files = args['files']
        if not isinstance(files, list):
            raise SubmissionValidationError('file_dispositions_required', 'files',
                'files must be an array containing exactly one substantive disposition per assigned file')
        for index, item in enumerate(files):
            field = f'files[{index}]'
            if not isinstance(item, dict):
                raise SubmissionValidationError('file_disposition_object_required', field,
                    f'{field} must be an object with path and analysis; correct the record without dropping findings')
            path = item.get('path')
            if not isinstance(path, str) or path not in self.diffs:
                raise SubmissionValidationError('assigned_file_required', field + '.path',
                    f'{field}.path must identify an assigned file from review_context; correct this field')
            analysis = item.get('analysis')
            if not substantive(analysis):
                raise SubmissionValidationError('file_analysis_required', field + '.analysis',
                    f'{field}.analysis must say what you checked in this file and what you found, in at least '
                    f'{ANALYSIS_CHARACTERS} characters and {ANALYSIS_WORDS} different words. Nothing was submitted. '
                    'An accepted submission is final, so send the complete review, not a draft' + finished(analysis))
        if sorted(item['path'] for item in files) != sorted(self.diffs):
            raise SubmissionValidationError('file_dispositions_mismatch', 'files',
                'files must contain exactly one substantive disposition per assigned file; no missing or duplicate entries')
        if len({' '.join(item['analysis'].split()).lower() for item in files}) != len(files):
            raise SubmissionValidationError('file_analysis_repeated', 'files',
                'every file needs its own analysis; the same text was given for more than one file')
        review = args['review']
        if not isinstance(review, dict):
            raise SubmissionValidationError('review_object_required', 'review',
                'review must be an object containing the declared review sections')
        findings = review.get('key_issues_to_review')
        if not isinstance(findings, list):
            raise SubmissionValidationError('findings_array_required', 'review.key_issues_to_review',
                'review.key_issues_to_review must be an array; preserve attempted findings when correcting it')
        if len(findings) < self.finding_count_attempted:
            raise SubmissionValidationError('rejected_findings_discarded', 'review.key_issues_to_review',
                f'report cannot discard rejected findings: submitted {len(findings)}, '
                f'previously attempted {self.finding_count_attempted}; correct the finding fields and resubmit')
        for index, issue in enumerate(findings):
            field = f'review.key_issues_to_review[{index}]'
            if not isinstance(issue, dict):
                raise SubmissionValidationError('finding_object_required', field,
                    f'{field} must be an object containing the declared finding fields; preserve and correct it')
            anchor = issue.get('relevant_file')
            if not isinstance(anchor, str) or anchor not in self.diffs:
                raise SubmissionValidationError('finding_anchor_invalid', field + '.relevant_file',
                    f'{field}.relevant_file must identify a changed file assigned to this session; correct the anchor')
            for key in ('issue_header', 'issue_content'):
                if not isinstance(issue.get(key), str) or not issue[key].strip():
                    field = f'review.key_issues_to_review[{index}].{key}'
                    raise SubmissionValidationError('finding_text_required', field,
                        f'{field} must be a nonempty string; preserve the finding and correct this field')
            # "Placeholder is not translated" is a fine title, so a title is only held to the second rule.
            for key, stand_in in (('issue_header', UNFINISHED.search), ('issue_content', filler)):
                if stand_in(issue[key]):
                    field = f'review.key_issues_to_review[{index}].{key}'
                    raise SubmissionValidationError('finding_text_required', field,
                        f'{field} is a draft; describe the defect, or leave the finding out if there is none'
                        + finished(issue[key]))
            start = finding_line(issue, 'start_line', index, 1)
            finding_line(issue, 'end_line', index, start)
        for key in ('security_concerns', 'risk_level', 'merge_recommendation'):
            if not isinstance(review.get(key), str) or not review[key].strip():
                field = 'review.' + key
                raise SubmissionValidationError('review_section_required', field,
                    f'{field} must be a nonempty string; preserve the findings and correct this section')
            if filler(review[key]):
                raise SubmissionValidationError('review_section_required', 'review.' + key,
                    f'review.{key} is a draft; preserve the findings and write this section' + finished(review[key]))
        if isinstance(review.get('relevant_tests'), str) and UNFINISHED.search(review['relevant_tests']):
            raise SubmissionValidationError('review_section_required', 'review.relevant_tests',
                'review.relevant_tests is a draft; preserve the findings and write this section'
                + finished(review['relevant_tests']))
        record = {'schema': 1, 'review': review, 'files': files,
                  'coverage': {p: {'sha256': sha256(t), 'lines': len(t.splitlines()),
                                    'delivered_lines': len(self.coverage[p])} for p, t in self.diffs.items()}}
        write_json(self.output / 'result.json', record)
        self.submitted = True
        return {'accepted': True, 'files': len(files), 'findings': len(findings),
                'notice': 'Finish the session; trusted publisher still must verify current head/base and GitHub readback.'}

    def call(self, name, args):
        if name == 'submit_review' and isinstance(args, dict):
            review = args.get('review')
            findings = review.get('key_issues_to_review') if isinstance(review, dict) else None
            if isinstance(findings, list) and findings:
                # A draft's stand-in finding is not a finding: counting it would refuse a real review that has none.
                attempted = [item for item in findings if not (isinstance(item, dict) and (
                             (isinstance(item.get('issue_content'), str) and item['issue_content'].strip() and
                              filler(item['issue_content'])) or
                             (isinstance(item.get('issue_header'), str) and UNFINISHED.search(item['issue_header']))))]
                self.finding_count_attempted = max(self.finding_count_attempted, len(attempted))
        spec = next((tool['inputSchema'] for tool in TOOLS if tool['name'] == name), None)
        if (spec is None or not isinstance(args, dict) or set(args)-set(spec['properties']) or
                set(spec['required'])-set(args)):
            raise ValueError('invalid tool arguments')
        event = {'tool': name, 'arguments_sha256': sha256(json.dumps(args, sort_keys=True)),
                 'path': args.get('path'), 'status': 'failed'}
        self.events.append(event)
        try:
            result = self.execute(name, args)
            if len(json.dumps(result, ensure_ascii=False).encode()) > OUTPUT_BYTES:
                raise ValueError('tool output exceeds transport budget; narrow the request')
            if name == 'read_diff':
                self.coverage[args['path']].update(range(result['offset'], result['end']))
            event.update(status='success', output_sha256=sha256(json.dumps(result, sort_keys=True)),
                         offset=result.get('offset'), end=result.get('end'))
            return result
        except SubmissionValidationError as error:
            event['validation'] = error.diagnostic
            raise
        except (ValueError, FileNotFoundError, UnicodeDecodeError):
            raise
        except Exception:
            self.fatal = True
            raise
        finally:
            write_json(self.output / 'tools.json', self.events)



def main():
    tools = RepositoryTools(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 384)
    for line in sys.stdin:
        if len(line) > 1024 * 1024:
            raise ValueError('MCP input budget exceeded')
        request = load_json(line)
        identifier = request.get('id')
        if identifier is None:
            continue
        try:
            method = request['method']
            if method == 'initialize':
                result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                          'serverInfo': {'name': 'ryt-mirrobot-inspection', 'version': '1.0'}}
            elif method == 'tools/list':
                result = {'tools': TOOLS}
            elif method == 'ping':
                result = {}
            elif method == 'tools/call':
                params = request['params']
                try:
                    value = tools.call(params['name'], params.get('arguments', {}))
                    result = {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}]}
                except (KeyError, ValueError, OSError) as error:
                    result = {'isError': True, 'content': [{'type': 'text', 'text': str(error)[:800]}]}
            else:
                raise ValueError('unsupported MCP method')
            response = {'jsonrpc': '2.0', 'id': identifier, 'result': result}
        except Exception:
            response = {'jsonrpc': '2.0', 'id': identifier, 'error': {'code': -32602, 'message': 'invalid request'}}
        print(json.dumps(response), flush=True)


if __name__ == '__main__':
    main()
