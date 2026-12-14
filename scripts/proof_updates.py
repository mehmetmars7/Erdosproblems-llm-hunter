"""Import credited external work as contributions in the existing attempt history."""

from datetime import date
import json
import re
from urllib.parse import urlsplit


FULL = {'proved', 'disproved', 'solved'}
OUTCOMES = FULL | {'partial', 'conditional', 'announced', 'related', 'pending', 'classification'}


def load_updates(path):
    updates = json.loads(path.read_text(encoding='utf-8'))
    seen = set()
    for row in updates:
        if (row['collection'] not in {'erdos', 'open_problems'} or row['outcome'] not in OUTCOMES
                or not row['title'].strip() or not row['summary'].strip() or not row['links']
                or not row['problems'] or any(type(n) is not int or n < 1 for n in row['problems'])):
            raise ValueError(f'Invalid proof update {row!r}')
        date.fromisoformat(row['date'])
        if 'date_posted' in row:
            date.fromisoformat(row['date_posted'])
        if 'model' in row and (not isinstance(row['model'], str) or not row['model'].strip()):
            raise ValueError('Invalid model credit')
        for n in row['problems']:
            key = row['collection'], n, row['title']
            if key in seen:
                raise ValueError(f'Duplicate proof update {key}')
            target = row['we_solve'][str(n)]
            if (not re.fullmatch(r'https://we-solve\.github\.io/contributions/[a-z0-9-]+/attempt-[1-9]\d*/r1/', target['url'])
                    or not re.fullmatch(r'https://github\.com/we-solve/research/blob/main/problems/[a-f0-9]{2}/prb_[a-f0-9]{32}/contributions/con_[a-f0-9]{32}/files/attempt\.md', target['source_url'])):
                raise ValueError('Invalid contribution target')
            seen.add(key)
        for link in row['links']:
            url = urlsplit(link['url'])
            if (not link['label'].strip() or url.scheme != 'https' or not url.hostname
                    or url.username is not None or re.search(r'[\s\\]', link['url'])):
                raise ValueError(f'Invalid proof link {link}')
            if url.hostname == 'github.com' and url.path.endswith('.lean'):
                if not re.fullmatch(r'/[^/]+/[^/]+/blob/[a-f0-9]{40}/.+\.lean', url.path):
                    raise ValueError(f'Unpinned Lean source {link}')
    # Shared import dates keep complete results together, earliest published credit first.
    return sorted(updates, key=lambda row: (row['outcome'] not in FULL, row['date']))


def _contribution(row, number):
    outcome = row['outcome']
    cited = row['title'] + ' ' + row['summary']
    if row.get('model'):
        model = row['model']
    elif 'Claude' in cited:
        model = 'Claude Opus 5.5' if 'Claude Opus 5.5' in cited else 'Claude'
    elif 'OpenAI' in cited or any(link['label'] == 'openai/math' for link in row['links']):
        model = 'OpenAI'
    elif 'GPT-6.3 Astra' in cited:
        model = 'GPT-6.3 Astra'
    else:
        model = None
    status = 'solved' if outcome in FULL else 'partial' if outcome in {'partial', 'conditional'} else 'unresolved'
    kind = 'statement_only' if outcome in {'announced', 'classification'} else 'external_claim'
    return dict(entry_kind=kind, status=status, model=model or 'Unspecified',
                date_posted=row.get('date_posted', '2026-12-13'), completion=100 if outcome in FULL else None,
                raw=row['summary'], title=row['title'], outcome=outcome, source_date=row['date'],
                links=row['links'], we_solve=row['we_solve'][str(number)])


def attach_updates(erdos, ranked, updates):
    """Keep the source decision separate from the site's current whole-problem claim."""
    collections = {'erdos': erdos, 'open_problems': ranked}
    for row in updates:
        collection = collections[row['collection']]
        for n in row['problems']:
            problem = collection.get(str(n))
            if problem is None:
                raise ValueError(f'Missing target for proof update {row["collection"]}/{n}')
            attempt = _contribution(row, n)
            if any(a.get('we_solve', {}).get('url') == attempt['we_solve']['url'] for a in problem['attacks']):
                continue
            problem['attacks'].append(attempt)
            if row['collection'] == 'open_problems' and attempt['model'] == 'OpenAI':
                problem['tags'] = list(dict.fromkeys([*problem.get('tags', []), 'openai']))
            if row['outcome'] in FULL:
                problem.setdefault('source_status', problem['status'])
                if row['collection'] == 'erdos':
                    problem.setdefault('source_is_solved', problem.get('is_solved', False))
                    problem['is_solved'] = True
                problem.update(status='solved', status_source='external_claim',
                               llm_status='solved', llm_status_source='external_claim',
                               completion=100, completion_source='external_claim')
            elif (row['outcome'] in {'partial', 'conditional'}
                  and problem.get('llm_status') not in {'partial', 'solved'}):
                problem.update(llm_status='partial', llm_status_source='external_claim')
