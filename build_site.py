#!/usr/bin/env python3
"""
Build script for Erdosproblems-llm-hunter website.
Reads TeX files from the attacks directory and saved problem catalogs,
generates JSON data files for the static site.
"""

import os
import json
import csv
import html
import hashlib
import re
import subprocess
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from scripts.economics_catalog import generate_economics_data
from scripts.we_solve_links import attach_we_solve_links
from scripts.catalogue_data import write_catalogue_data
from scripts.proof_updates import attach_updates, load_updates

# Directories
BASE_DIR = Path(__file__).parent
ATTACKS_DIR = BASE_DIR / "attacks"
LISTS_DIR = BASE_DIR / "lists"
DATA_DIR = BASE_DIR / "docs" / "data"
REVIEWS_DIR = BASE_DIR / "reviews"
ERDOS_STATUS_PATH = LISTS_DIR / "erdos_status.json"
OPEN_PROBLEMS_PATH = ATTACKS_DIR / "open_problems" / "top_problems"
UNSOLVEDMATH_PATH = LISTS_DIR / "unsolvedmath" / "problems.json"
DISPLAY_ORDER_PATH = LISTS_DIR / "unsolvedmath" / "display_order.json"
OPENAI_MANIFEST_PATH = LISTS_DIR / "openai_math" / "manifest.json"
OPENAI_SOURCE_REPO = 'https://github.com/openai/math'
# Tao's database includes independence results in its total solved count.
RESOLVED_ERDOS_STATUSES = {'proved', 'disproved', 'solved', 'independent'}
# Requested display rule for the Erdos LLM Claim column. This deliberately
# differs from the database's resolved categories and from individual attempts.
UNRESOLVED_ERDOS_CLAIM_STATUSES = {'open', 'falsifiable', 'decidable'}


def load_erdos_status():
    """Load the versioned upstream snapshot; ordinary builds work offline."""
    with ERDOS_STATUS_PATH.open(encoding='utf-8') as f:
        return json.load(f)


def apply_erdos_status(problems, snapshot):
    """Apply the database display rule while preserving actual attempt claims."""
    statuses = snapshot['problems']
    missing = sorted(set(problems) - set(statuses), key=int)
    if missing:
        raise ValueError(
            'Missing upstream status for Erdos problems: '
            + ', '.join(missing)
            + '. Run python scripts/sync_erdos_status.py before building.'
        )

    for number, problem in problems.items():
        upstream = statuses[number]
        has_attempts = any(
            attack.get('entry_kind') != 'statement_only'
            for attack in problem.get('attacks', [])
        )
        problem['attempt_status'] = problem['status'] if has_attempts else 'none'
        problem['llm_status'] = (
            'unresolved'
            if upstream['informal_status'] in UNRESOLVED_ERDOS_CLAIM_STATUSES
            else 'solved'
        )
        problem['llm_status_source'] = 'database_rule'
        problem['status'] = upstream['status']
        problem['status_updated'] = upstream['status_updated']
        problem['is_solved'] = upstream['informal_status'] in RESOLVED_ERDOS_STATUSES
        problem['statement_formalization'] = upstream['statement_formalization']
        problem['solution_formalization'] = upstream['solution_formalization']
        problem['database_url'] = snapshot['database_url']
        if isinstance(problem.get('completion'), (int, float)):
            problem['llm_completion'] = problem['completion']
            problem['completion_source'] = 'llm'
        if problem['is_solved']:
            problem['completion'] = 100
            problem['completion_source'] = 'database'
    return problems


def read_tex_file(filepath):
    """Read a TeX file and return its content."""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception as e:
        print(f"Error reading {filepath}: {e}")
        return ""


def extract_completion(content):
    """Extract completion estimate percentage from TeX content.

    Looks for 'COMPLETION ESTIMATE' and scans that line plus the next 3 lines.
    If multiple blocks are present, the latest block with a valid value wins.
    Returns a float percentage (0-100) or None.
    """
    lines = content.splitlines()
    last_value = None
    confidence_re = re.compile(r'\bconfiden\w*\b', re.IGNORECASE)

    def is_confidence_context(text, start, end, window=80):
        left = max(0, start - window)
        right = min(len(text), end + window)
        return confidence_re.search(text[left:right]) is not None

    def is_rejected_value(text, start, end):
        # Reviews may quote a completion claim only to reject it. Match the
        # rejection next to that value, without discarding a corrected estimate.
        formatting = r'\\[A-Za-z]+\*?|[{}\'"`“”‘’$]'
        before = re.sub(formatting, '', text[:start])
        after = re.sub(formatting, '', text[end:])
        return (
            re.search(r'\b(?:not|rather than)\s*$', before, re.IGNORECASE)
            or re.match(
                r'\s*(?:(?:is|was|would be)\s+)?'
                r'(?:false|incorrect|invalid|wrong|rejected|unsupported|unjustified)\b',
                after, re.IGNORECASE,
            )
        )

    for idx, line in enumerate(lines):
        if not re.search(r'COMPLETION\s*(?:RATE\s*)?ESTIMATE', line, re.IGNORECASE):
            continue

        window = lines[idx:idx + 4]
        window_text = "\n".join(window)

        # Prefer explicit percentages.
        local_values = []
        for match in re.finditer(r'(\d+(?:\.\d+)?)\s*\\?%', window_text):
            if is_confidence_context(window_text, match.start(), match.end()):
                continue
            if is_rejected_value(window_text, match.start(), match.end()):
                continue
            try:
                local_values.append(float(match.group(1)))
            except ValueError:
                continue

        if local_values:
            last_value = local_values[-1]
            continue

        # Fallback: decimal fraction (e.g., 0.10) -> convert to percent.
        for match in re.finditer(r'\b0?\.\d+\b', window_text):
            if re.match(r'\s*\\?%', window_text[match.end():]):
                continue
            if is_confidence_context(window_text, match.start(), match.end()):
                continue
            if is_rejected_value(window_text, match.start(), match.end()):
                continue
            try:
                decimal_value = float(match.group(0))
            except ValueError:
                continue
            if decimal_value <= 1:
                last_value = decimal_value * 100

    return last_value


@lru_cache(maxsize=None)
def load_first_posted_dates(repo_dir):
    """Read first additions once, avoiding one history scan per attempt."""
    result = subprocess.run(
        ['git', '-c', 'core.quotePath=false', 'log', '--no-renames',
         '--diff-filter=A', '--format=POSTED:%aI', '--name-only', '--', 'attacks'],
        capture_output=True, text=True, cwd=repo_dir
    )
    if result.returncode != 0:
        return {}
    dates = {}
    date = None
    for line in result.stdout.splitlines():
        if line.startswith('POSTED:'):
            date = datetime.fromisoformat(line[7:].replace('Z', '+00:00')).date().isoformat()
        elif line.startswith('attacks/') and date:
            dates[line] = min(date, dates.get(line, date))
    return dates


def get_file_date(filepath):
    """First recorded repository posting, not the last edit or checkout time.

    Preserve the known Erdos directory migration even when substantial rewrites
    prevent Git's similarity-based rename detection. Model/version filenames
    remain separate; an Astra copy does not inherit another model's date.
    Files without repository history have no inferred posting date.
    """
    try:
        relative = Path(filepath).resolve().relative_to(BASE_DIR.resolve()).as_posix()
        dates = load_first_posted_dates(str(BASE_DIR.resolve()))
        candidates = [relative]
        prefix = 'attacks/open_problems/erdos/'
        if relative.startswith(prefix):
            candidates.append('attacks/erdos/' + relative[len(prefix):])
        astra_prefix = 'attacks/open_problems/top_problems/gpt_6_astra_ultra/'
        if relative.startswith(astra_prefix):
            candidates.append('attacks/open_problems/top_problems/GPT_6_Astra_Ultra/'
                              + relative[len(astra_prefix):])
        known = [dates[path] for path in candidates if path in dates]
        return min(known) if known else None
    except (OSError, ValueError):
        return None


def parse_collection_metadata(content):
    """Read an attributed collection record without treating its header as prose.

    Invalid metadata stops the build: silently discarding attribution could
    misrepresent an imported writeup as a new mathematical attempt.
    """
    first_line, separator, remainder = content.partition('\n')
    marker = re.match(r'^\s*%\s*COLLECTION_METADATA:\s*(.*)$', first_line)
    if not marker:
        return None, content
    try:
        metadata = json.loads(marker.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError('Invalid COLLECTION_METADATA JSON') from exc
    if not isinstance(metadata, dict) or metadata.get('schema_version') != 1:
        raise ValueError('Unsupported COLLECTION_METADATA schema_version')
    kind = metadata.get('kind')
    if kind not in {'reused_writeup', 'statement_only'}:
        raise ValueError('Invalid COLLECTION_METADATA kind')
    if metadata.get('independently_reviewed') is not False:
        raise ValueError('Collection imports must explicitly be independently_reviewed: false')
    if kind == 'reused_writeup':
        for key in ('source_model', 'primary_source'):
            if not isinstance(metadata.get(key), str) or not metadata[key].strip():
                raise ValueError(f'COLLECTION_METADATA requires {key}')
        paths = metadata.get('source_paths')
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
            raise ValueError('COLLECTION_METADATA requires source_paths')
        if metadata.get('source_claim') not in {'solved', 'unresolved'}:
            raise ValueError('Invalid COLLECTION_METADATA source_claim')
        completion = metadata.get('source_completion')
        if completion is not None and (
            type(completion) not in (int, float) or not 0 <= completion <= 100
        ):
            raise ValueError('Invalid COLLECTION_METADATA source_completion')
    else:
        urls = metadata.get('source_urls')
        if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
            raise ValueError('COLLECTION_METADATA requires source_urls')
    return metadata, remainder if separator else ''


def current_collection_provenance(metadata):
    """Resolve migrated source links in site data while retaining source records."""
    if metadata['kind'] != 'reused_writeup':
        return metadata

    def current_path(path):
        for collection in ('erdos', 'mo'):
            old_prefix = f'attacks/{collection}/'
            if path.startswith(old_prefix):
                return f'attacks/open_problems/{collection}/' + path[len(old_prefix):]
        return path

    return {
        **metadata,
        'primary_source': current_path(metadata['primary_source']),
        'source_paths': [current_path(path) for path in metadata['source_paths']],
    }


def declared_attempt_status(content):
    """Read the optional shared status marker, rejecting ambiguous declarations."""
    values = re.findall(r'^[ \t]*%[ \t]*ATTEMPT_STATUS:[ \t]*([^\r\n]*)',
                        content, re.MULTILINE | re.IGNORECASE)
    statuses = set()
    for value in values:
        value = value.strip().lower()
        if value not in {'solved', 'unresolved', 'partial'}:
            raise ValueError(f'Invalid ATTEMPT_STATUS: {value!r}')
        statuses.add('unresolved' if value == 'partial' else value)
    if len(statuses) > 1:
        raise ValueError('Conflicting ATTEMPT_STATUS declarations')
    return next(iter(statuses), None)


def load_openai_manifest():
    """Read the committed path inventory; validating claims requires no network."""
    try:
        manifest = json.loads(OPENAI_MANIFEST_PATH.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError('Cannot read OpenAI manifest') from exc
    return manifest


def parse_openai_claim(content, manifest=None):
    """Validate a pinned external claim before giving it a solved label.

    These headers describe OpenAI's unreviewed claim and the scope of our
    statement match. The original catalogue status is retained separately.
    Paths must belong to the claimed family and manuscript, not just exist in
    the same upstream repository.
    """
    markers = re.findall(r'^[ \t]*%[ \t]*OPENAI_CLAIM:[^\r\n]*', content,
                         re.MULTILINE)
    if not markers:
        return None, content
    if len(markers) != 1:
        raise ValueError('Duplicate OPENAI_CLAIM declarations')

    lines = content.splitlines(keepends=True)
    header_keys = ('TOP_PROBLEM', 'FIRST_POSTED', 'ATTEMPT_STATUS', 'OPENAI_CLAIM')
    headers = {}
    for index, key in enumerate(header_keys):
        marker = re.fullmatch(r'% ' + key + r': ([^\r\n]+)\r?\n?',
                              lines[index] if len(lines) > index else '')
        if not marker:
            raise ValueError(f'OPENAI_CLAIM requires ordered {key} header')
        headers[key] = marker[1]
        if len(re.findall(r'^[ \t]*%[ \t]*' + key + r':', content,
                          re.MULTILINE)) != 1:
            raise ValueError(f'Duplicate {key} in OPENAI_CLAIM record')
    if re.search(r'^[ \t]*%[ \t]*(?:ENTRY_KIND|COLLECTION_METADATA):', content,
                 re.MULTILINE):
        raise ValueError('OPENAI_CLAIM cannot also declare collection metadata or ENTRY_KIND')
    try:
        problem_header = json.loads(headers['TOP_PROBLEM'])
        metadata = json.loads(headers['OPENAI_CLAIM'])
    except json.JSONDecodeError as exc:
        raise ValueError('Invalid OPENAI_CLAIM JSON or TOP_PROBLEM JSON') from exc
    if not isinstance(problem_header, dict) or type(problem_header.get('id')) is not int \
            or problem_header['id'] < 1:
        raise ValueError('OPENAI_CLAIM requires a canonical TOP_PROBLEM ID')

    def object_fields(value, keys, label, optional=()):
        if not isinstance(value, dict) or not set(keys).issubset(value) \
                or not set(value).issubset(set(keys) | set(optional)):
            raise ValueError(f'Invalid OPENAI_CLAIM {label} fields')

    def text_field(value, label):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'Invalid OPENAI_CLAIM {label}')
        return value

    def date_field(value, label):
        text_field(value, label)
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError(f'Invalid OPENAI_CLAIM {label}')
        try:
            datetime.strptime(value, '%Y-%m-%d')
        except ValueError as exc:
            raise ValueError(f'Invalid OPENAI_CLAIM {label}') from exc

    def string_list(value, label, nonempty=False):
        if not isinstance(value, list) or (nonempty and not value):
            raise ValueError(f'Invalid OPENAI_CLAIM {label}')
        for item in value:
            text_field(item, label)
        if len(set(value)) != len(value):
            raise ValueError(f'Duplicate OPENAI_CLAIM {label}')

    object_fields(metadata, ('schema_version', 'source_repo', 'source_commit',
                             'release_date', 'match', 'resolution',
                             'independently_reviewed', 'second_pass', 'families'), 'metadata')
    if type(metadata['schema_version']) is not int or metadata['schema_version'] != 1:
        raise ValueError('Unsupported OPENAI_CLAIM schema_version')
    if metadata['source_repo'] != OPENAI_SOURCE_REPO:
        raise ValueError('Invalid OPENAI_CLAIM source_repo')
    if metadata['independently_reviewed'] is not False:
        raise ValueError('OPENAI_CLAIM must explicitly be independently_reviewed: false')
    if metadata['match'] not in ('full', 'stronger', 'partial', 'related'):
        raise ValueError('Invalid OPENAI_CLAIM match')
    solved = metadata['match'] in {'full', 'stronger'}
    resolutions = ('proved', 'disproved') if solved else (
        ('partial', 'withdrawn') if metadata['match'] == 'related' else ('partial',))
    if metadata['resolution'] not in resolutions:
        raise ValueError('Invalid OPENAI_CLAIM resolution for match')
    if metadata['second_pass'] != ('agreed' if solved else 'n/a'):
        raise ValueError('Invalid OPENAI_CLAIM second_pass for match')
    if headers['ATTEMPT_STATUS'] != ('solved' if solved else 'unresolved'):
        raise ValueError('OPENAI_CLAIM match conflicts with ATTEMPT_STATUS')
    date_field(metadata['release_date'], 'release_date')
    if headers['FIRST_POSTED'] != metadata['release_date']:
        raise ValueError('OPENAI_CLAIM release_date conflicts with FIRST_POSTED')

    if manifest is None:
        manifest = load_openai_manifest()
    if not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int \
            or manifest.get('schema_version') != 1 \
            or manifest.get('source_repo') != OPENAI_SOURCE_REPO \
            or not isinstance(manifest.get('families'), list):
        raise ValueError('Invalid OpenAI manifest')
    source_commit = manifest.get('source_commit')
    if not isinstance(source_commit, str) or not re.fullmatch(r'[0-9a-f]{40}', source_commit) \
            or metadata['source_commit'] != source_commit:
        raise ValueError('OPENAI_CLAIM source_commit does not match manifest')
    eligible = manifest.get('eligible_paths')
    string_list(eligible, 'manifest eligible_paths', nonempty=True)
    eligible = set(eligible)

    def checked_path(value, label):
        text_field(value, label)
        if value.startswith('/') or '\\' in value \
                or any(part in {'', '.', '..'} for part in value.split('/')) \
                or value not in eligible:
            raise ValueError(f'OPENAI_CLAIM {label} path missing from manifest: {value!r}')

    family_map = {}
    for family in manifest['families']:
        if not isinstance(family, dict) or not isinstance(family.get('family'), str) \
                or family['family'] in family_map:
            raise ValueError('Invalid OpenAI manifest family')
        family_map[family['family']] = family
    families = metadata['families']
    if not isinstance(families, list) or not families:
        raise ValueError('OPENAI_CLAIM requires families')
    seen_families, seen_papers = set(), set()
    for family in families:
        object_fields(family, ('family', 'title', 'subject', 'manuscripts', 'lean',
                              'reasoning_trace'), 'family')
        number = family['family']
        if not isinstance(number, str) or not re.fullmatch(r'\d{3}', number) \
                or number not in family_map or number in seen_families:
            raise ValueError('Invalid or duplicate OPENAI_CLAIM family')
        seen_families.add(number)
        inventoried = family_map[number]
        for key in ('title', 'subject'):
            text_field(family[key], key)
            if family[key] != inventoried.get(key):
                raise ValueError(f'OPENAI_CLAIM family {key} does not match manifest')
        if family['reasoning_trace'] != inventoried.get('reasoning_trace'):
            raise ValueError('OPENAI_CLAIM reasoning_trace does not match manifest family')
        if family['reasoning_trace'] is not None:
            checked_path(family['reasoning_trace'], 'reasoning_trace')
        papers = family['manuscripts']
        if not isinstance(papers, list) or not papers:
            raise ValueError('OPENAI_CLAIM family requires manuscripts')
        inventory_papers = inventoried.get('manuscripts')
        if not isinstance(inventory_papers, list):
            raise ValueError('Invalid OpenAI manifest manuscripts')
        paper_map = {}
        for paper in inventory_papers:
            if not isinstance(paper, dict) or not isinstance(paper.get('pdf_path'), str) \
                    or paper['pdf_path'] in paper_map:
                raise ValueError('Invalid OpenAI manifest manuscript')
            paper_map[paper['pdf_path']] = paper
        for paper in papers:
            object_fields(paper, ('title', 'pdf_path', 'readme_path', 'date',
                                 'theorem_ref'), 'manuscript', optional=('statement_sources',))
            checked_path(paper['pdf_path'], 'pdf_path')
            checked_path(paper['readme_path'], 'readme_path')
            if paper['pdf_path'] not in paper_map or paper['pdf_path'] in seen_papers:
                raise ValueError('OPENAI_CLAIM manuscript does not belong to its manifest family')
            seen_papers.add(paper['pdf_path'])
            for key in ('title', 'readme_path', 'date'):
                if paper[key] != paper_map[paper['pdf_path']].get(key):
                    raise ValueError(f'OPENAI_CLAIM manuscript {key} does not match manifest')
            date_field(paper['date'], 'manuscript date')
            text_field(paper['title'], 'manuscript title')
            text_field(paper['theorem_ref'], 'theorem_ref')
            if 'statement_sources' in paper:
                sources = paper['statement_sources']
                if not isinstance(sources, list):
                    raise ValueError('Invalid OPENAI_CLAIM statement_sources')
                source_prefix = paper['pdf_path'].rsplit('/', 1)[0] + '/build/'
                seen_sources = set()
                for source in sources:
                    object_fields(source, ('path', 'line', 'label'), 'statement source')
                    checked_path(source['path'], 'statement source')
                    if not source['path'].startswith(source_prefix) or not source['path'].endswith('.tex'):
                        raise ValueError('OPENAI_CLAIM statement source does not match selected manuscript build directory')
                    if type(source['line']) is not int or source['line'] < 1:
                        raise ValueError('Invalid OPENAI_CLAIM statement source line')
                    text_field(source['label'], 'statement source label')
                    identity = (source['path'], source['line'], source['label'])
                    if identity in seen_sources:
                        raise ValueError('Duplicate OPENAI_CLAIM statement source')
                    seen_sources.add(identity)
        lean = family['lean']
        if inventoried.get('lean_doc') is None:
            if lean is not None:
                raise ValueError('OPENAI_CLAIM Lean scope absent from manifest family')
        else:
            object_fields(lean, ('doc_path', 'comparators', 'declarations',
                                 'covers_main_theorem'), 'lean')
            checked_path(lean['doc_path'], 'lean doc_path')
            if lean['doc_path'] != inventoried['lean_doc']:
                raise ValueError('OPENAI_CLAIM Lean scope does not match manifest family')
            if lean['covers_main_theorem'] is not None \
                    and type(lean['covers_main_theorem']) is not bool:
                raise ValueError('Invalid OPENAI_CLAIM covers_main_theorem')
            string_list(lean['comparators'], 'comparators')
            string_list(lean['declarations'], 'declarations')
            if lean['covers_main_theorem'] is True and not lean['comparators']:
                raise ValueError('OPENAI_CLAIM main-theorem coverage requires a selected manuscript Comparator')
            allowed_comparators = {
                comparator[key]
                for paper in papers
                for comparator in paper_map[paper['pdf_path']].get('comparators', [])
                for key in ('json', 'lean') if comparator.get(key)
            }
            for path in lean['comparators']:
                checked_path(path, 'comparator')
                if path not in allowed_comparators:
                    raise ValueError('OPENAI_CLAIM comparator does not match selected manuscript in manifest family')
            allowed_declarations = set()
            for paper in papers:
                for comparator in paper_map[paper['pdf_path']].get('comparators', []):
                    declaration = comparator.get('declaration') or []
                    allowed_declarations.update([declaration] if isinstance(declaration, str) else declaration)
            if not set(lean['declarations']).issubset(allowed_declarations):
                raise ValueError('OPENAI_CLAIM declaration does not match selected manuscript')
    return metadata, ''.join(lines[4:])


def infer_attempt_status(content):
    """Keep explicit partial submissions out of the legacy solved fallback.

    This extracts author claims, not mathematical correctness. Recognize status
    headings and standalone partial labels without interpreting ordinary prose
    about partial sums/results as a declaration that a full proof is incomplete.
    """
    declared = declared_attempt_status(content)
    if declared:
        return declared
    if re.search(r'\bunresolved\b|\bremains\s+open\b', content, re.IGNORECASE):
        return 'unresolved'
    labels = re.sub(r'\\(?:textbf|textit|emph|section|subsection|paragraph|noindent)\*?',
                    '', content)
    labels = re.sub(r'[{}*]', '', labels)
    if re.search(r'^[ \t]*OUTCOME\s*:\s*(?:CONDITIONAL\s+REDUCTION|'
                 r'COUNTEREXAMPLE\s+CANDIDATE|(?:NEW\s+)?PARTIAL\s+RESULT)\b',
                 labels, re.MULTILINE | re.IGNORECASE):
        return 'unresolved'
    partial = re.search(
        r'^[ \t]*(?:\d+[.)][ \t]*)?'
        r'(?:(?:FINAL[ \t]+)?(?:STATUS|LABEL)[ \t]*:?[ \t]*)?'
        r'PARTIAL(?:[ \t]*(?:[.:;/()—–-]|$)|'
        r'[ \t]+(?:formalization|progress|solution|results?|proof)\b)',
        labels, re.MULTILINE | re.IGNORECASE,
    )
    return 'unresolved' if partial else 'solved'


def parse_attack(content, model_name, date_posted=None, *, metadata_content=None,
                 openai_manifest=None):
    """Parse an attack TeX file and extract structured data."""
    original = content if metadata_content is None else metadata_content
    openai, body = parse_openai_claim(original, openai_manifest)
    # Preserve published source paths when a submitter corrects model attribution.
    preamble = original.split(r'\begin{document}', 1)[0]
    model_headers = re.findall(r'^% MODEL_NAME: ([^\r\n]+)$', preamble, re.MULTILINE)
    if len(model_headers) > 1 or (model_headers and not model_headers[0].strip()):
        raise ValueError('Require at most one nonempty MODEL_NAME header')
    if model_headers:
        if openai:
            raise ValueError('External OpenAI claims cannot override their model attribution')
        model_name = model_headers[0].strip()
    if openai and original == content:
        content = body
    provenance, content = parse_collection_metadata(content)
    # Look for section markers
    sections = {}
    current_section = 'preamble'
    current_content = []

    for line in content.split('\n'):
        line_stripped = line.strip()
        # Check for section headers (numbered or named)
        section_match = re.match(r'^(\d+)\)\s*(.*)', line_stripped)
        if section_match:
            if current_content:
                sections[current_section] = '\n'.join(current_content).strip()
            current_section = section_match.group(2).upper() if section_match.group(2) else f"SECTION_{section_match.group(1)}"
            current_content = []
        elif line_stripped.startswith('PROBLEM') or line_stripped.startswith('OUTPUT'):
            if current_content:
                sections[current_section] = '\n'.join(current_content).strip()
            current_section = line_stripped.split()[0]
            current_content = [line_stripped.replace(current_section, '').strip()]
        else:
            current_content.append(line)

    if current_content:
        sections[current_section] = '\n'.join(current_content).strip()

    status = infer_attempt_status(content)

    completion = extract_completion(content)
    if provenance:
        if provenance['kind'] == 'statement_only':
            status, completion = 'unresolved', 0
        else:
            status = provenance['source_claim']
            # Other included versions may quote incompatible estimates. Only
            # the attributed primary source supplies this record's estimate.
            completion = provenance.get('source_completion')
    if openai:
        model_name = 'OpenAI'
        status = 'solved' if openai['match'] in {'full', 'stronger'} else 'unresolved'
        completion = 100 if status == 'solved' else None
        date_posted = openai['release_date']

    attack_data = {
        'model': model_name,
        'sections': sections,
        'status': status,
        'raw': content
    }

    if provenance:
        attack_data['provenance'] = current_collection_provenance(provenance)
        attack_data['entry_kind'] = provenance['kind']
    if openai:
        attack_data.update(entry_kind='external_claim', claimant='OpenAI', openai=openai)

    if completion is not None:
        attack_data['completion'] = completion
    
    if date_posted:
        attack_data['date_posted'] = date_posted
    
    return attack_data


def load_erdos_problems_list():
    """Load the Erdos problems list CSV."""
    csv_path = LISTS_DIR / "erdos_problems.csv"
    problems = {}
    if csv_path.exists():
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                problems[row['number']] = {
                    'status_url': row.get('status', ''),
                    'problem_url': row.get('problem_url', f"https://www.erdosproblems.com/{row['number']}")
                }
    return problems


def load_mo_problems_list():
    """Load the MathOverflow problems list CSV."""
    csv_path = LISTS_DIR / "mo_problems.csv"
    problems = {}
    if csv_path.exists():
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                qid = row['question_id']
                problems[qid] = {
                    'title': row.get('title', '').replace('&#39;', "'"),
                    'score': int(row.get('score', 0)),
                    'tags': row.get('tags', '').split(';'),
                    'creation_date': row.get('creation_date', ''),
                    'link': row.get('link', f"https://mathoverflow.net/questions/{qid}")
                }
    return problems


def replace_tex_command(text, command, count, replacement):
    """Replace a known TeX command without truncating nested or escaped braces."""
    pattern = re.compile(r'\\' + re.escape(command) + r'\b')
    parts, cursor = [], 0
    for match in pattern.finditer(text):
        if match.start() < cursor:
            continue
        end = match.end()
        arguments = []
        for _ in range(count):
            while end < len(text) and text[end].isspace():
                end += 1
            if end == len(text) or text[end] != '{':
                raise ValueError(f'Missing argument for TeX command {command}')
            start, depth = end + 1, 1
            end += 1
            while end < len(text) and depth:
                if text[end] == '\\':
                    end += 2
                    continue
                if text[end] == '{':
                    depth += 1
                elif text[end] == '}':
                    depth -= 1
                end += 1
            if depth:
                raise ValueError(f'Unclosed argument for TeX command {command}')
            arguments.append(text[start:end - 1])
        parts.extend((text[cursor:match.start()], replacement(*arguments)))
        cursor = end
    return ''.join(parts) + text[cursor:]


def tex_notation_macros(preamble, defaults):
    """Read document-local, argument-free notation without executing TeX.

    Parameterized commands and layout helpers stay with their existing display
    handlers. This is deliberately not an interpreter for packages or TeX code.
    """
    # Escaped percent signs survive; actual comments cannot declare a macro.
    preamble = re.sub(r'\\.|%[^\n]*',
                      lambda match: match[0] if match[0].startswith('\\') else '',
                      preamble)
    declarations = re.compile(
        r'\\(newcommand|renewcommand|providecommand|DeclareMathOperator)(\*)?\s*'
        r'(?:\{\s*\\([A-Za-z]+)\s*\}|\\([A-Za-z]+))\s*'
        r'(?:\[(\d+)\]\s*)?')
    aliases = dict(defaults)
    declared = set()
    cursor = 0
    for match in declarations.finditer(preamble):
        if match.start() < cursor:
            continue
        start = match.end()
        if start >= len(preamble) or preamble[start] != '{':
            continue
        end, depth = start + 1, 1
        while end < len(preamble) and depth:
            if preamble[end] == '\\':
                end += 2
                continue
            if preamble[end] == '{':
                depth += 1
            elif preamble[end] == '}':
                depth -= 1
            end += 1
        cursor = end
        if depth or int(match[5] or 0):
            continue
        name = match[3] or match[4]
        body = preamble[start + 1:end - 1].strip()
        if name in {'arraystretch', 'tightlist'}:
            continue
        if match[1] == 'providecommand' and name in declared:
            continue
        declared.add(name)
        if match[1] == 'DeclareMathOperator':
            body = r'\operatorname' + (match[2] or '') + '{' + body + '}'
        # Keep the existing normalized spelling for standard number sets.
        body = re.sub(r'\\mathbb\s+([A-Za-z])', r'\\mathbb{\1}', body)
        aliases[name] = body if defaults.get(name) == body else '{' + body + '}'

    command = re.compile(r'\\([A-Za-z]+|[^A-Za-z])')
    resolved = {}

    def resolve(name, trail=()):
        if name in resolved:
            return resolved[name]
        if name in trail or len(trail) >= 32:
            raise ValueError(f'Recursive or excessively nested TeX notation macro: {name}')
        value = command.sub(lambda m: resolve(m[1], (*trail, name))
                            if m[1] in aliases else m[0], aliases[name])
        if len(value) > 65536:
            raise ValueError(f'TeX notation macro expansion too large: {name}')
        resolved[name] = value
        return value

    return {name: resolve(name) for name in aliases}


def expand_tex_notation(text, macros):
    """Expand notation while retaining literal code/verbatim examples."""
    tokens = re.compile(
        r'\\begin\{(verbatim\*?|Verbatim|Code|lstlisting|minted)\}'
        r'[\s\S]*?\\end\{\1\}'
        r'|\\verb\*?([^\w\s])[^\n]*?\2'
        r'|\\([A-Za-z]+|[^A-Za-z])')
    return tokens.sub(lambda m: macros.get(m[3], m[0]) if m[3] else m[0], text)


def normalize_article_notation(content):
    """Expand declared notation in ordinary articles, preserving the source wrapper."""
    document = re.search(r'^[ \t]*\\begin\{document\}[ \t]*\r?$', content, re.MULTILINE)
    if not document:
        return content
    macros = tex_notation_macros(content[:document.start()], {})
    return content[:document.end()] + expand_tex_notation(content[document.end():], macros)


def parse_numbered_problem_tex(content, *, require_source_urls=True):
    """Extract display content while leaving the downloadable source untouched."""
    # Standalone submissions can retain archival comments after the document.
    content = re.sub(r'^[ \t]*%[^\n]*(?:\n|$)', '', content, flags=re.MULTILINE)
    document = re.search(r'\\begin\{document\}(.*?)\\end\{document\}\s*$',
                         content, re.DOTALL)
    if not document:
        raise ValueError('Expected one complete TeX document')
    body = re.sub(r'^[ \t]*%[^\n]*(?:\n|$)', '', document[1], flags=re.MULTILINE)
    headings = list(re.finditer(r'^[ \t]*\\subsection\{([^}\n]+)\}', body, re.MULTILINE))
    sections = {}
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
        if heading[1] in sections:
            raise ValueError(f'Duplicate TeX subsection: {heading[1]}')
        sections[heading[1]] = body[heading.end():end].strip()
    required = ['Definitions and mathematical statement', 'Short English statement', 'Sources']
    if any(not sections.get(name) for name in required):
        raise ValueError('Missing definition, summary, or sources')

    # Both the original standalone files and verbatim notebook sections use
    # local S/E source labels; the latter wrap them in textnormal/hypertarget.
    sources_tex = re.sub(r'\\item\[\\textnormal\{\[([A-Z]\d+)\]\}\]',
                         r'\\item[\1]', sections['Sources'])
    sources_tex = replace_tex_command(sources_tex, 'hypertarget', 2, lambda key, text: text)
    sources, urls = [], {}
    for item in re.finditer(r'\\item\[([A-Z]\d+)\]\s*(.*?)(?=\\item\[|\\end\{itemize\}|\Z)',
                            sources_tex, re.DOTALL):
        url = re.search(r'\\url\{([^}]+)\}', item[2])
        if not url and require_source_urls:
            raise ValueError(f'Missing URL for source {item[1]}')
        urls[item[1]] = url[1] if url else None
        sources.append({'citation': item[2][:url.start()].strip() if url else item[2].strip(),
                        'url': url[1] if url else None})

    macros = {'N': r'{\mathbb{N}}', 'Z': r'{\mathbb{Z}}', 'Q': r'{\mathbb{Q}}',
              'R': r'{\mathbb{R}}', 'C': r'{\mathbb{C}}', 'F': r'{\mathbb{F}}',
              'A': r'{\mathbb{A}}', 'PP': r'{\mathbb{P}}', 'E': r'{\mathbb{E}}',
              'eps': r'\varepsilon', 'dd': r'\,\mathrm d'}
    macros = tex_notation_macros(content[:document.start()], macros)

    def display(text):
        # The website uses the mathematical exposition, not the repeated
        # catalogue quotation. Keep that quotation in the original .tex file.
        text = replace_tex_command(text, 'cataloguescope', 1, lambda quote: '')
        def source_link(label):
            if label not in urls:
                raise ValueError(f'Missing local source {label}')
            if urls[label] is None:
                return '[' + label + ']'
            return r'\href{' + urls[label] + '}{[' + label + ']}'

        for command, prefix in [('sref', 'S'), ('eref', 'E')]:
            text = replace_tex_command(text, command, 2,
                                       lambda scope, number, prefix=prefix: source_link(prefix + number))
        for command in ('src', 'srcref'):
            text = replace_tex_command(text, command, 1, source_link)
        text = replace_tex_command(text, 'needspace', 1, lambda space: '')
        text = re.sub(r'\\raggedright\b', '', text)
        return expand_tex_notation(text, macros).strip()

    sections['Sources'] = sources_tex
    definition = '\n\n'.join(r'\subsection{' + name + '}\n' + display(sections[name])
                             for name in required)
    research = '\n\n'.join(r'\subsection{' + name + '}\n' + display(text)
                           for name, text in sections.items()
                           if re.fullmatch(r'Research attempt(?:: .+)?', name) and text)
    research = (research + '\n\n' + r'\subsection{Sources}' + '\n' + display(sources_tex)
                if research else None)
    title = re.search(r'^[ \t]*\\section\*?\{[^\n]+', body, re.MULTILINE)
    document = ((title[0].strip() + '\n\n') if title else '') + '\n\n'.join(
        r'\subsection{' + name + '}\n' + display(text) for name, text in sections.items())
    return {'definitionTeX': definition, 'exactTarget': display(sections['Short English statement']),
            'sources': sources, 'researchTeX': research, 'documentTeX': document}


def load_open_problems_catalog():
    """Join the portable UnsolvedMath registry to our independently authored TeX.

    The registry supplies identity, title and category. Only display_order.json
    supplies ordering; neither filenames nor permanent IDs imply a rank.
    """
    registry = json.loads(UNSOLVEDMATH_PATH.read_text(encoding='utf-8'))
    order = json.loads(DISPLAY_ORDER_PATH.read_text(encoding='utf-8'))
    if not isinstance(registry, list):
        raise ValueError('UnsolvedMath registry requires a records array')
    records = []
    for canonical in registry:
        if not isinstance(canonical, dict) or type(canonical.get('id')) is not int or canonical['id'] < 1:
            raise ValueError('Malformed canonical UnsolvedMath ID')
        path = OPEN_PROBLEMS_PATH / 'definitions' / f"{canonical['id']}.tex"
        if not path.is_file():
            raise ValueError(f'Missing definition for UnsolvedMath {canonical["id"]}: {path}')
        content = path.read_text(encoding='utf-8')
        header = re.search(r'^% TOP_PROBLEM: (.+)$', content, re.MULTILINE)
        if not header:
            raise ValueError(f'Missing TOP_PROBLEM metadata: {path}')
        metadata = json.loads(header[1])
        if type(metadata.get('id')) is not int or metadata['id'] != canonical['id']:
            raise ValueError(f'Definition filename must match its canonical ID: {path}')
        record = dict(canonical)
        for key in ('statusStatement', 'statusQualification', 'statusReviewedAt'):
            if key in metadata:
                record[key] = metadata[key]
        try:
            record.update(parse_numbered_problem_tex(content, require_source_urls=False))
        except ValueError as error:
            raise ValueError(f'{path}: {error}') from error
        record['definitionFile'] = f'attacks/open_problems/top_problems/definitions/{path.name}'
        records.append(record)
    expected = {f'{record["id"]}.tex' for record in records}
    extra = {path.name for path in (OPEN_PROBLEMS_PATH / 'definitions').glob('*.tex')} - expected
    if extra:
        raise ValueError(f'Definitions missing from the UnsolvedMath registry: {sorted(extra)}')
    snapshot = {'records': records, 'recordCount': len(records), 'displayOrder': order}
    validate_open_problems_catalog(snapshot)
    return snapshot


def validate_open_problems_catalog(snapshot):
    """Reject invalid or colliding identities and dangling display-order entries."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('records'), list):
        raise ValueError('Open problems catalog requires a records array')
    records = snapshot['records']
    count = snapshot.get('recordCount')
    if type(count) is not int or count != len(records) or count < 1:
        raise ValueError('Open problems catalog recordCount does not match its records')
    ids = set()
    legacy_ids = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError('Malformed open problems catalog record')
        problem_id = record.get('id')
        if type(problem_id) is not int or not 1 <= problem_id <= 2**53 - 1:
            raise ValueError(f'Malformed open problem ID: {problem_id!r}')
        if problem_id in ids:
            raise ValueError(f'Duplicate open problem ID: {problem_id}')
        ids.add(problem_id)
        for key in ('title', 'exactTarget', 'status'):
            if not isinstance(record.get(key), str) or not record[key].strip():
                raise ValueError(f'Open problem {problem_id} requires {key}')
        category = record.get('category')
        if not isinstance(category, dict) or any(
            not isinstance(category.get(key), str) or not category[key].strip()
            for key in ('name', 'display_name')
        ):
            raise ValueError(f'Open problem {problem_id} requires a canonical category')
        external_url = record.get('external_url')
        problem_number = record.get('problem_number')
        if not isinstance(problem_number, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', problem_number):
            raise ValueError(f'Invalid UnsolvedMath problem number for {problem_id}')
        if external_url is not None and external_url not in {
            f'https://www.unsolvedmath.com/problems/{problem_number}',
            f'https://www.unsolvedmath.com/problems/{problem_id}',
        }:
            raise ValueError(f'Invalid UnsolvedMath external URL for {problem_id}')
        aliases = record.get('legacy_ids', [])
        if not isinstance(aliases, list):
            raise ValueError(f'Invalid legacy IDs for {problem_id}')
        for alias in aliases:
            if not isinstance(alias, str) or not re.fullmatch(r'problem\.[a-z0-9][a-z0-9._-]*', alias):
                raise ValueError(f'Invalid legacy ID for {problem_id}: {alias!r}')
            if alias in legacy_ids:
                raise ValueError(f'Duplicate legacy ID: {alias}')
            legacy_ids.add(alias)
        sources = record.get('sources')
        if not isinstance(sources, list) or not sources or not all(
            isinstance(source, dict)
            and (source.get('url') is None or isinstance(source['url'], str)
                 and source['url'].startswith(('https://', 'http://')))
            and isinstance(source.get('citation'), str) and source['citation'].strip()
            for source in sources
        ) or not any(source.get('url') for source in sources):
            raise ValueError(f'Open problem {problem_id} requires attributed sources')
    order = snapshot.get('displayOrder')
    if not isinstance(order, list) or any(type(value) is not int for value in order):
        raise ValueError('Display order requires an array of canonical integer IDs')
    if len(set(order)) != len(order):
        raise ValueError('Duplicate open problem ID in display order')
    if set(order) != ids:
        raise ValueError('Display order must contain every catalogue ID exactly once')


def load_review(problem_type, problem_id):
    """Load review metadata for a problem, if present."""
    review_path = REVIEWS_DIR / problem_type / f"{problem_id}.json"
    if not review_path.exists():
        return None
    try:
        with open(review_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"Warning: Could not load review for {problem_type} {problem_id}: {e}")
        return None


def build_erdos_data():
    """Build data for Erdos problems.

    Problem statements are NOT included - users are directed to
    erdosproblems.com for the actual problem content.
    """
    attacks_dir = ATTACKS_DIR / "open_problems" / "erdos"
    problems_list = load_erdos_problems_list()
    status_snapshot = load_erdos_status()
    for problem_num in status_snapshot['problems']:
        problems_list.setdefault(problem_num, {})

    problems = {}

    # Include the full upstream catalogue, retaining any CSV-specific links.
    for problem_num, list_info in problems_list.items():
        problems[problem_num] = {
            'number': problem_num,
            'problem_url': list_info.get('problem_url', f"https://www.erdosproblems.com/{problem_num}"),
            'database_url': list_info.get('status_url', 'https://teorth.github.io/erdosproblems/'),
            'attacks': []
        }

    # Load attacks
    if attacks_dir.exists():
        for model_dir in attacks_dir.iterdir():
            if model_dir.is_dir() and not model_dir.name.startswith('.'):
                model_name = model_dir.name.replace('_', ' ')
                for tex_file in sorted(model_dir.glob("*.tex")):
                    filename = tex_file.stem
                    match = re.match(r'^(?P<id>\d+)(?:_v(?P<ver>\d+))?$', filename)
                    if not match:
                        continue
                    problem_num = match.group('id')
                    version = int(match.group('ver') or 1)
                    content = read_tex_file(tex_file)
                    date_posted = get_file_date(tex_file)
                    parsed = parse_attack(content, model_name, date_posted)
                    parsed['file_path'] = tex_file.relative_to(BASE_DIR).as_posix()
                    parsed['version'] = version

                    if problem_num in problems:
                        problems[problem_num]['attacks'].append(parsed)
                    else:
                        # Problem not in CSV list but has attack - still add it
                        problems[problem_num] = {
                            'number': problem_num,
                            'problem_url': f"https://www.erdosproblems.com/{problem_num}",
                            'database_url': 'https://teorth.github.io/erdosproblems/',
                            'attacks': [parsed]
                        }

    # Attach review metadata, if any
    for problem_num, problem_data in problems.items():
        review = load_review('erdos', problem_num)
        if review:
            problem_data['review'] = review

    # Sort attacks so versioned files appear after base attempts
    for problem_data in problems.values():
        problem_data['attacks'].sort(
            key=lambda attack: (
                attack.get('model', ''),
                attack.get('version', 1),
                attack.get('file_path', '')
            )
        )

    # Aggregate completion across all attacks for each problem
    for problem_num, problem_data in problems.items():
        completions = [
            attack.get('completion')
            for attack in problem_data.get('attacks', [])
            if isinstance(attack.get('completion'), (int, float))
        ]
        if completions:
            problem_data['completion'] = max(completions)

    # Aggregate status across all attacks for each problem
    problems = aggregate_problem_status(problems)

    return apply_erdos_status(problems, status_snapshot)


def build_mo_data():
    """Build data for MathOverflow problems.

    Problem statements are NOT included - users are directed to
    MathOverflow for the actual problem content.
    """
    attacks_dir = ATTACKS_DIR / "open_problems" / "mo"
    problems_list = load_mo_problems_list()

    problems = {}

    # Load from CSV list (link to external sources only)
    for qid, info in problems_list.items():
        problems[qid] = {
            'id': qid,
            'title': info['title'],
            'score': info['score'],
            'tags': info['tags'],
            'creation_date': info['creation_date'],
            'link': info['link'],
            'attacks': []
        }

    # Load attacks
    if attacks_dir.exists():
        for model_dir in attacks_dir.iterdir():
            if model_dir.is_dir() and not model_dir.name.startswith('.'):
                model_name = model_dir.name.replace('_', ' ')
                for tex_file in sorted(model_dir.glob("*.tex")):
                    # Extract question ID from filename
                    filename = tex_file.stem
                    qid_match = re.match(r'^(\d+)', filename)
                    if qid_match:
                        qid = qid_match.group(1)
                        version_match = re.search(r'_v(\d+)', filename)
                        version = int(version_match.group(1)) if version_match else 1
                        content = read_tex_file(tex_file)
                        date_posted = get_file_date(tex_file)
                        parsed = parse_attack(content, model_name, date_posted)
                        parsed['file_path'] = tex_file.relative_to(BASE_DIR).as_posix()
                        parsed['version'] = version

                        # Check for "solved" in filename without overriding unresolved content.
                        if '--solved--' in filename.lower() and parsed.get('status') != 'unresolved':
                            parsed['status'] = 'solved'

                        if qid in problems:
                            problems[qid]['attacks'].append(parsed)

    # Attach review metadata, if any
    for qid, problem_data in problems.items():
        review = load_review('open_problems/mo', qid) or load_review('mo', qid)
        if review:
            problem_data['review'] = review

    # Sort attacks so versioned files appear after base attempts
    for problem_data in problems.values():
        problem_data['attacks'].sort(
            key=lambda attack: (
                attack.get('model', ''),
                attack.get('version', 1),
                attack.get('file_path', '')
            )
        )

    # Aggregate completion across all attacks for each problem
    for qid, problem_data in problems.items():
        completions = [
            attack.get('completion')
            for attack in problem_data.get('attacks', [])
            if isinstance(attack.get('completion'), (int, float))
        ]
        if completions:
            problem_data['completion'] = max(completions)

    # Aggregate status across all attacks for each problem
    problems = aggregate_problem_status(problems)

    return problems


def summarize_open_problem_attempts(problem):
    """Show scoped OpenAI claims while retaining the original catalogue status."""
    problem['attacks'].sort(key=lambda attack: (
        attack.get('model', ''), attack.get('version', 1), attack.get('file_path', '')
    ))
    attempts = [a for a in problem['attacks']
                if a.get('entry_kind') not in {'statement_only', 'human_contribution'}
                and a.get('openai', {}).get('resolution') != 'withdrawn']
    openai_claims = [a for a in attempts if a.get('entry_kind') == 'external_claim'
                    and a.get('claimant') == 'OpenAI']
    solved_openai = any(a['openai']['match'] in {'full', 'stronger'}
                        and a.get('status') == 'solved' for a in openai_claims)
    partial_openai = any(a['openai']['match'] == 'partial' for a in openai_claims)
    if openai_claims:
        problem['tags'] = list(dict.fromkeys([*problem.get('tags', []), 'openai']))
        problem['openai_claim'] = 'solved' if solved_openai else 'partial' if partial_openai else 'related'
        problem.setdefault('source_status', problem['status'])
        # Partial results describe progress in the claim, while the complete
        # problem retains its source-catalogue status.
        if solved_openai:
            problem['status'] = 'solved'
            problem['status_source'] = 'openai_claim'
        else:
            problem['status'] = problem['source_status']
            problem['status_source'] = 'source_catalogue'
    problem['llm_status'] = (
        'none' if not attempts else
        'unresolved' if any(a.get('status') == 'unresolved' for a in attempts) else 'solved'
    )
    problem['llm_status_source'] = 'attempts'
    completions = [a['completion'] for a in attempts
                   if type(a.get('completion')) in (int, float)]
    if completions:
        problem['completion'] = max(completions)
        problem['completion_source'] = 'llm'
    if solved_openai:
        problem['llm_status'] = 'solved'
        problem['llm_status_source'] = 'openai_claim'
        problem['completion'] = 100
        problem['completion_source'] = 'openai_claim'
    elif openai_claims:
        problem['llm_status'] = 'partial' if partial_openai else 'related'
        problem['llm_status_source'] = 'openai_claim'


def build_open_problems_data(mo_problems=None, snapshot=None):
    """Join canonical definitions and attempts, then the historical MO subset."""
    if snapshot is None:
        snapshot = load_open_problems_catalog()
    if mo_problems is None:
        mo_problems = build_mo_data()
    problems = {}
    validate_open_problems_catalog(snapshot)
    records_by_id = {record['id']: record for record in snapshot['records']}
    for rank, canonical_id in enumerate(snapshot['displayOrder'], 1):
        record = records_by_id[canonical_id]
        problem_id = str(canonical_id)
        problems[problem_id] = {
            'id': canonical_id,
            'problem_number': record['problem_number'],
            'legacy_ids': record.get('legacy_ids', []),
            'title': record['title'],
            'collection': 'ranked',
            'rank': rank,
            'domain': record['category']['name'],
            'domain_label': record['category']['display_name'],
            'exact_target': record['exactTarget'],
            'definition_tex': record.get('definitionTeX'),
            'definition_file': record.get('definitionFile'),
            'link': record.get('external_url'),
            'external_url': record.get('external_url'),
            'sources': record['sources'],
            'status': record['status'],
            'status_statement': record.get('statusStatement'),
            'status_qualification': record.get('statusQualification'),
            'status_reviewed_at': record.get('statusReviewedAt') or None,
            'attacks': [],
        }
        if record.get('researchTeX'):
            notebook = parse_attack(record['researchTeX'], 'Research notebook')
            # Notebook reductions and exploratory work are not declarations
            # that the original open problem has been solved.
            notebook['status'] = 'unresolved'
            notebook['file_path'] = record['definitionFile']
            notebook['version'] = 1
            problems[problem_id]['attacks'].append(notebook)

    attacks_dir = ATTACKS_DIR / 'open_problems'
    openai_manifest = None
    if attacks_dir.exists():
        model_dirs = []
        for model_dir in sorted(attacks_dir.iterdir()):
            if not model_dir.is_dir() or model_dir.name.startswith('.') or model_dir.name in {'mo', 'erdos', 'top_problems'}:
                continue
            model_dirs.append((model_dir, False))
        numbered_dir = attacks_dir / 'top_problems'
        if numbered_dir.exists():
            model_dirs.extend((directory, True) for directory in sorted(numbered_dir.iterdir())
                              if directory.is_dir() and directory.name != 'definitions'
                              and not directory.name.startswith('.'))
        for model_dir, numbered in model_dirs:
            for tex_file in sorted(model_dir.glob('*.tex')):
                pattern = r'(?P<id>[1-9]\d*)'
                match = re.fullmatch(pattern + r'(?:_v(?P<ver>[1-9]\d*))?', tex_file.stem)
                problem_id = match.group('id') if match else None
                if problem_id not in problems:
                    raise ValueError(
                        f'Unknown ranked open problem attempt: {tex_file}. '
                        'Use a canonical UnsolvedMath ID in top_problems/<model>/<id>.tex.'
                    )
                content = read_tex_file(tex_file)
                has_openai_header = re.search(r'^[ \t]*%[ \t]*OPENAI_CLAIM:', content,
                                               re.MULTILINE) is not None
                if model_dir.name == 'openai' or has_openai_header:
                    if not numbered or model_dir.name != 'openai' or not has_openai_header:
                        raise ValueError(f'OpenAI records require top_problems/openai and OPENAI_CLAIM: {tex_file}')
                    if openai_manifest is None:
                        openai_manifest = load_openai_manifest()
                header = re.search(r'^% TOP_PROBLEM: (.+)$', content, re.MULTILINE)
                if header:
                    metadata = json.loads(header[1])
                    if type(metadata.get('id')) is not int or str(metadata['id']) != problem_id:
                        raise ValueError(f'Attempt filename must match its canonical ID: {tex_file}')
                    if has_openai_header:
                        definition_path = numbered_dir / 'definitions' / f'{problem_id}.tex'
                        if not definition_path.is_file():
                            raise ValueError(f'Missing definition for OpenAI record: {tex_file}')
                        definition_header = re.match(r'% TOP_PROBLEM: ([^\r\n]+)',
                                                     read_tex_file(definition_path))
                        if not definition_header or metadata != json.loads(definition_header[1]):
                            raise ValueError(f'OpenAI TOP_PROBLEM must match its definition metadata: {tex_file}')
                raw = content
                if numbered and r'\subsection{Definitions and mathematical statement}' in content:
                    raw = parse_numbered_problem_tex(content, require_source_urls=False)['documentTeX']
                elif numbered and not has_openai_header:
                    raw = normalize_article_notation(content)
                posted_marker = re.search(r'^% FIRST_POSTED: (.+)$', content, re.MULTILINE)
                if posted_marker:
                    posted_date = posted_marker[1].strip()
                    if posted_date == 'null':
                        posted_date = None
                    else:
                        datetime.strptime(posted_date, '%Y-%m-%d')
                else:
                    posted_date = get_file_date(tex_file)
                parsed = parse_attack(raw, model_dir.name.replace('_', ' '), posted_date,
                                      metadata_content=content, openai_manifest=openai_manifest)
                # Numbered documents lose comments during display conversion;
                # read their declaration from the original source as well.
                declared_status = declared_attempt_status(content)
                if declared_status:
                    parsed['status'] = declared_status
                if re.search(r'^% ENTRY_KIND: statement_only\s*$', content, re.MULTILINE):
                    parsed['entry_kind'] = 'statement_only'
                    parsed['status'] = 'unresolved'
                    parsed.pop('completion', None)
                if re.search(r'^% ENTRY_KIND: human_contribution\s*$', content, re.MULTILINE):
                    parsed['entry_kind'] = 'human_contribution'
                parsed['file_path'] = tex_file.relative_to(BASE_DIR).as_posix()
                parsed['version'] = int(match.group('ver') or 1)
                problems[problem_id]['attacks'].append(parsed)

    for problem_id, problem in problems.items():
        review = load_review('open_problems', problem_id)
        if review:
            problem['review'] = review
        summarize_open_problem_attempts(problem)

    for qid, original in sorted(mo_problems.items(), key=lambda item: int(item[0])):
        problem = {
            **original,
            'id': f'mo:{qid}',
            'title': html.unescape(original['title']),
            'mo_id': qid,
            'collection': 'mo',
            'rank': None,
            'domain': 'mathoverflow',
            'domain_label': 'MathOverflow',
            'exact_target': None,
            'sources': [{'citation': html.unescape(original['title']), 'url': original['link']}],
            'status': 'unreviewed',
            'status_qualification': 'Legacy MathOverflow collection; current mathematical status has not been reviewed against the ranked catalog.',
            'status_reviewed_at': None,
        }
        # Recompute from actual attempts; a statement-only MO record must not
        # inherit the old empty-aggregate "solved" state or estimate.
        problem.pop('completion', None)
        summarize_open_problem_attempts(problem)
        problems[problem['id']] = problem
    return problems


def aggregate_problem_status(problems):
    """Aggregate status for each problem based on all its attacks.
    
    Rule: If at least one attack has status 'unresolved' (case-insensitive),
    then the problem status is 'unresolved'. Otherwise, it's 'solved'.
    """
    for problem_id, problem_data in problems.items():
        attacks = [
            attack for attack in problem_data.get('attacks', [])
            if attack.get('entry_kind') != 'statement_only'
        ]
        
        # Check if any attack is unresolved
        has_unresolved = any(
            attack.get('status', '').lower() == 'unresolved' 
            for attack in attacks
        )
        
        if has_unresolved:
            problem_data['status'] = 'unresolved'
        else:
            problem_data['status'] = 'solved'
    
    return problems


def generate_js_data(erdos_problems, mo_problems, open_problems=None, open_catalog=None, *, contributions=()):
    """Generate JavaScript data files for the frontend."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if open_catalog is None:
        open_catalog = load_open_problems_catalog()
    if open_problems is None:
        open_problems = build_open_problems_data(mo_problems, open_catalog)

    attach_we_solve_links(erdos_problems, 'erdos', BASE_DIR)
    attach_we_solve_links(mo_problems, 'mo', BASE_DIR)
    attach_we_solve_links(open_problems, 'open_problems', BASE_DIR)
    attach_updates(erdos_problems, open_problems, contributions)

    write_catalogue_data(DATA_DIR / 'erdos_catalogue.js', erdos_problems, 'var erdosProblems')
    write_catalogue_data(DATA_DIR / 'open_problems_catalogue.js', open_problems, 'var openProblems',
                         'window.OPEN_PROBLEMS_DATA = openProblems;')

    # Generate erdos_data.js
    with open(DATA_DIR / "erdos_data.js", 'w', encoding='utf-8') as f:
        # Sort by problem number
        sorted_problems = dict(sorted(erdos_problems.items(), key=lambda x: int(x[0]) if x[0].isdigit() else float('inf')))
        f.write(f"var erdosProblems = {json.dumps(sorted_problems, indent=2)};\n")
        source = {key: value for key, value in load_erdos_status().items() if key != 'problems'}
        f.write(f"var erdosStatusSync = {json.dumps(source, indent=2)};\n")

    # Generate mo_data.js
    with open(DATA_DIR / "mo_data.js", 'w', encoding='utf-8') as f:
        # Sort by question ID
        sorted_problems = dict(sorted(mo_problems.items(), key=lambda x: int(x[0]) if x[0].isdigit() else float('inf')))
        f.write(f"var moProblems = {json.dumps(sorted_problems, indent=2)};\n")

    with open(DATA_DIR / 'open_problems_data.js', 'w', encoding='utf-8') as f:
        f.write(f'var openProblems = {json.dumps(open_problems, indent=2)};\n')
        f.write('window.OPEN_PROBLEMS_DATA = openProblems;\n')
        catalog_info = {
            'registry_path': 'lists/unsolvedmath/problems.json',
            'display_order_path': 'lists/unsolvedmath/display_order.json',
            'source_path': 'attacks/open_problems/top_problems/definitions',
        }
        f.write(f'var openProblemsCatalog = {json.dumps(catalog_info, indent=2)};\n')
        f.write('window.OPEN_PROBLEMS_CATALOG = openProblemsCatalog;\n')

    # Detail pages load a small current record independently of cached index
    # data. Both formats are generated from the same TeX source in this build.
    detail_dir = DATA_DIR / 'top_problems'
    detail_dir.mkdir(exist_ok=True)
    expected_details = {f"{p['id']}.json" for p in open_problems.values() if p.get('collection') == 'ranked'}
    for stale in detail_dir.glob('*.json'):
        if stale.name not in expected_details:
            stale.unlink()
    for problem in open_problems.values():
        if problem.get('collection') == 'ranked':
            (detail_dir / f"{problem['id']}.json").write_text(
                json.dumps(problem, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    # Changing the generated content changes the URL, so a new page cannot
    # accidentally pair with a pre-TeX copy of the index in the browser cache.
    assets = ['data/open_problems_data.js', 'data/erdos_data.js', 'data/mo_data.js',
              'app.js', 'data/economics_data.js',
              'economics.js', 'economics-detail.js', 'economics.css', 'styles.css',
              'data/erdos_catalogue.js', 'data/open_problems_catalogue.js', 'data/economics_catalogue.js']
    versions = {asset: hashlib.sha256((DATA_DIR.parent / asset).read_bytes()).hexdigest()[:16]
                for asset in assets if (DATA_DIR.parent / asset).exists()}
    for page in DATA_DIR.parent.glob('*.html'):
        original = page.read_text(encoding='utf-8')
        versioned = original
        for asset, version in versions.items():
            versioned = re.sub(r'(?<==")' + re.escape(asset) + r'(?:\?v=[a-zA-Z0-9_-]+)?(?=")',
                               f'{asset}?v={version}', versioned)
        if versioned != original:
            page.write_text(versioned, encoding='utf-8')

    # Generate summary statistics
    stats = {
        'erdos': {
            'total_problems': len(erdos_problems),
            'with_attacks': sum(
                1 for p in erdos_problems.values()
                if any(a.get('entry_kind') != 'statement_only' for a in p.get('attacks', []))
            ),
            'solved_problems': sum(1 for p in erdos_problems.values() if p['is_solved']),
            'database_solved': sum(1 for p in erdos_problems.values() if p.get('source_is_solved', p['is_solved'])),
            'models': sorted(set(
                a['model']
                for p in erdos_problems.values()
                for a in p.get('attacks', [])
                if a.get('model') != 'Unspecified'
            ))
        },
        'mo': {
            'total_problems': len(mo_problems),
            'with_attacks': sum(
                1 for p in mo_problems.values()
                if any(a.get('entry_kind') != 'statement_only' for a in p.get('attacks', []))
            ),
            'models': sorted(set(
                a['model']
                for p in mo_problems.values()
                for a in p.get('attacks', [])
                if a.get('entry_kind') != 'statement_only'
            ))
        },
        'open_problems': {
            'total_problems': len(open_problems),
            'ranked_total': sum(p['collection'] == 'ranked' for p in open_problems.values()),
            'mo_total': sum(p['collection'] == 'mo' for p in open_problems.values()),
            'with_attacks': sum(
                1 for p in open_problems.values()
                if any(a.get('entry_kind') not in {'statement_only', 'human_contribution'} for a in p.get('attacks', []))
            ),
            'ranked_with_attacks': sum(
                1 for p in open_problems.values() if p['collection'] == 'ranked'
                and any(a.get('entry_kind') not in {'statement_only', 'human_contribution'} for a in p.get('attacks', []))
            ),
            'models': sorted(set(
                a['model'] for p in open_problems.values() for a in p.get('attacks', [])
                if a.get('model') != 'Unspecified' and a.get('entry_kind') not in {'statement_only', 'human_contribution'}
            )),
        }
    }

    with open(DATA_DIR / "stats.js", 'w', encoding='utf-8') as f:
        f.write(f"var siteStats = {json.dumps(stats, indent=2)};\n")

    print(f"Generated data files in {DATA_DIR}")
    print(f"  Erdos problems: {stats['erdos']['total_problems']} ({stats['erdos']['with_attacks']} with attacks)")
    print(f"  MO problems: {stats['mo']['total_problems']} ({stats['mo']['with_attacks']} with attacks)")
    print(f"  Open problems: {stats['open_problems']['total_problems']} ({stats['open_problems']['ranked_total']} ranked, {stats['open_problems']['with_attacks']} with attacks)")


def main():
    print("Building Erdosproblems-llm-hunter site data...")

    erdos_problems = build_erdos_data()
    mo_problems = build_mo_data()
    open_catalog = load_open_problems_catalog()
    open_problems = build_open_problems_data(mo_problems, open_catalog)

    economics = generate_economics_data()
    economics_attempts = sum(len(problem['attacks']) for problem in economics.values())
    print(f"  Economics problems: {len(economics)}, research attempts: {economics_attempts}")
    generate_js_data(erdos_problems, mo_problems, open_problems, open_catalog,
                     contributions=load_updates(LISTS_DIR / 'proof_updates.json'))

    print("Build complete!")


if __name__ == "__main__":
    main()
