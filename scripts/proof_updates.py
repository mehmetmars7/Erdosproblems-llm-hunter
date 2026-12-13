"""Editorial reports of external results, kept separate from submissions and reviews."""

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
        for n in row['problems']:
            key = row['collection'], n, row['title']
            if key in seen:
                raise ValueError(f'Duplicate proof update {key}')
            seen.add(key)
        for link in row['links']:
            url = urlsplit(link['url'])
            if (not link['label'].strip() or url.scheme != 'https' or not url.hostname
                    or url.username is not None or re.search(r'[\s\\]', link['url'])):
                raise ValueError(f'Invalid proof link {link}')
            if url.hostname == 'github.com' and url.path.endswith('.lean'):
                if not re.fullmatch(r'/[^/]+/[^/]+/blob/[a-f0-9]{40}/.+\.lean', url.path):
                    raise ValueError(f'Unpinned Lean source {link}')
    return sorted(updates, key=lambda row: row['date'], reverse=True)


def attach_updates(erdos, ranked, updates):
    """Preserve source classifications and all original attempt metadata."""
    collections = {'erdos': erdos, 'open_problems': ranked}
    for row in updates:
        collection = row['collection']
        for n in row['problems']:
            problem = collections[collection].get(str(n))
            if problem is None:
                raise ValueError(f'Missing target for proof update {collection}/{n}')
            note = {k: v for k, v in row.items() if k not in {'collection', 'problems'}}
            problem.setdefault('proof_updates', []).append(note)
            if collection == 'erdos':
                # The database label, completion and historical LLM rule remain independent.
                continue
            if any('github.com/openai/math' in link['url'] for link in row['links']):
                problem['tags'] = list(dict.fromkeys([*problem.get('tags', []), 'openai']))
            if row['outcome'] in FULL:
                problem.setdefault('source_status', problem['status'])
                problem.update(status='solved', status_source='external_report',
                               llm_status='solved', llm_status_source='external_report',
                               completion=100, completion_source='external_report')
            elif (row['outcome'] in {'partial', 'conditional'}
                  and problem.get('llm_status') not in {'partial', 'solved'}):
                problem.update(llm_status='partial', llm_status_source='external_report')
