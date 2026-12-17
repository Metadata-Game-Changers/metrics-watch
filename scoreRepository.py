#!/usr/bin/env python3
"""Score DataCite repositories against the MGC use cases, automatically.

Command-line companion to Metadata Completeness
(https://metadata-game-changers.github.io/recuration-watch/completeness.html):
reads the same public FAIR_spirals.json use-case catalog, samples records from
the DataCite API with the same rules, counts each concept with the same jq
queries, and writes the same useCaseReport JSON the web tool downloads —
so reports from both are interchangeable.

Requires python3 (standard library only) and the `jq` binary on PATH
(preinstalled on GitHub Actions ubuntu runners; `brew install jq` on macOS).

Usage:
  python3 scoreRepository.py --client sjyq.oozvia
  python3 scoreRepository.py --consortium oaem --max 200
  python3 scoreRepository.py --client vjhc.dataverseno --view compare
  python3 scoreRepository.py --config config.json

Metadata view (--view, or "view" in config.json), as in the web tool:
  original  the metadata as deposited (default)
  enriched  DataCite's enriched view of the same records (enriched=true: its
            metadata enrichments — ROR ids on affiliations and funders, refined
            resource types — applied on the fly; the deposited record is unchanged)
  compare   both: the sample is scored as deposited AND in its enriched view
            (twice the API calls), so each score shows the gain enrichment brings

Output matches the MGC score-archive conventions exactly (one folder per
repository, the layout the MGC history tooling reads):
  reports/<client-id>/<stem>_useCaseReport__YYYY-MM-DDThh.json   per-run snapshot
  reports/<client-id>/<stem>_useCaseHistory.json                 all runs of the series
where <stem> is the client id plus a query-derived label when a filter is set and
the view name when it is not `original`, so filtered or enriched runs form their
own series. The history file is re-derived from the snapshots after every run —
snapshots are canonical, histories are derived.
"""

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

API_BASE = 'https://api.datacite.org'
ALL_DATACITE = 'datacite.all'   # sentinel: score across all of DataCite (no client filter)
USER_AGENT = 'metrics-watch (https://github.com/Metadata-Game-Changers; mailto:info@metadatagamechangers.com)'

# Use-case groups, mirroring completeness.html: FAIR feeds the headline total;
# Projects and SHARE are reported as their own totals.
GROUPS = {
    'FAIR':     ['FAIR_Text', 'FAIR_Identifiers', 'FAIR_Connections', 'FAIR_Contacts'],
    'Projects': ['Project_Team', 'Project_Items', 'Project_Relations'],
    'SHARE':    ['SHARE_stewardship', 'SHARE_harmonization', 'SHARE_access', 'SHARE_reuse', 'SHARE_engagement'],
}


def api_get(path_and_query, retries=3):
    """GET a DataCite API URL (path + query, already encoded) with retries."""
    url = f'{API_BASE}{path_and_query}'
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except Exception as e:
            if attempt == retries - 1:
                raise RuntimeError(f'DataCite request failed after {retries} tries: {url} ({e})')
            time.sleep(5 * (attempt + 1))


def client_qs(client_id):
    """client-id filter, or nothing for the all-of-DataCite sentinel."""
    return '' if client_id == ALL_DATACITE else f'client-id={urllib.parse.quote(client_id)}&'


def consortium_repositories(consortium_id):
    """All repository client ids under a DataCite consortium.

    Two steps: /providers?consortium-id={id} lists the consortium organizations,
    then /clients?provider-id={org} lists each organization's repositories.
    (The one-hop /clients?consortium-id filter is silently ignored by the API —
    it returns every client in DataCite — so do not use it.)"""
    def pages(path):
        page, out = 1, []
        while True:
            d = api_get(f'{path}&page%5Bsize%5D=1000&page%5Bnumber%5D={page}')
            out += [x['id'] for x in d.get('data', [])]
            if page >= d.get('meta', {}).get('totalPages', 1):
                return out
            page += 1

    orgs = pages(f'/providers?consortium-id={urllib.parse.quote(consortium_id)}')
    if not orgs:
        return []
    repos = []
    for org in orgs:
        repos += pages(f'/clients?provider-id={urllib.parse.quote(org)}')
    print(f'Consortium {consortium_id}: {len(orgs)} organizations, {len(repos)} repositories', flush=True)
    return sorted(set(repos))


def fetch_client_meta(client_id):
    if client_id == ALL_DATACITE:
        return {'name': 'All of DataCite'}
    try:
        d = api_get(f'/clients/{urllib.parse.quote(client_id)}')
        return {'name': d.get('data', {}).get('attributes', {}).get('name') or client_id}
    except Exception:
        return {'name': client_id}


def fetch_records(client_id, cap, random_sample, resource_type, query, enriched=False):
    """Sample records, mirroring completeness.html's fetchRepo: peek at the matching
    total, fall back to a deterministic fetch when everything fits within the cap,
    otherwise draw independent random pages and deduplicate by DOI. With `enriched`
    the records come back in DataCite's enriched view (enriched=true)."""
    filt = ''
    if resource_type:
        filt += f'&resource-type-id={urllib.parse.quote(resource_type)}'
    if query:
        filt += f'&query={urllib.parse.quote(query)}'
    if enriched:
        filt += '&enriched=true'   # DataCite's enriched view of each record (the deposited metadata is unchanged)
    page_size = min(1000, cap)
    records, seen = [], set()
    matching = None
    effective_random = random_sample

    peek = api_get(f'/dois?{client_qs(client_id)}page%5Bsize%5D=1&disable-facets=true{filt}')
    total = peek.get('meta', {}).get('total')
    if isinstance(total, int):
        matching = total
        if total <= cap:
            effective_random = False
        if total == 0:
            return [], 0, False

    page, requests = 1, 0
    while len(records) < cap:
        requests += 1
        base = f'/dois?{client_qs(client_id)}page%5Bsize%5D={page_size}&affiliation=true&publisher=true{filt}'
        url = (f'{base}&random=true&disable-facets=true' if effective_random
               else f'{base}&page%5Bnumber%5D={page}')
        d = api_get(url)
        batch = d.get('data', [])
        added = 0
        for rec in batch:
            if rec['id'] not in seen:
                seen.add(rec['id'])
                records.append(rec)
                added += 1
        t = d.get('meta', {}).get('total')
        if isinstance(t, int):
            matching = t
        if effective_random:
            if len(records) >= cap or (matching is not None and len(records) >= matching):
                break
            if added == 0 or requests >= 30:
                break
        else:
            total_pages = d.get('meta', {}).get('totalPages', page)
            if not batch or page >= total_pages or page >= 10:
                break
            page += 1
        print(f'    fetched {len(records)} of {min(cap, matching or cap)}…', flush=True)
    return records[:cap], matching, effective_random


# ---------- metadata view: original / enriched / compare ----------
# DataCite can apply its metadata enrichments (ROR ids on affiliations and funders, more
# specific resource types, …) to records on the fly with enriched=true; the deposited record
# is not changed, and enriched records list the applied enrichment ids under
# relationships.enrichments. https://support.datacite.org/docs/metadata-enrichments
VIEWS = ('original', 'enriched', 'compare')


def norm_view(value, where='view'):
    """'original' | 'enriched' | 'compare' (case-insensitive; empty/None = original)."""
    v = (str(value).strip().lower() if value is not None else '') or 'original'
    if v not in VIEWS:
        sys.exit(f'{where}: unknown metadata view {value!r} — use one of {", ".join(VIEWS)}')
    return v


def fetch_enriched_for_ids(ids):
    """The ENRICHED view of exactly these DOIs, as {id: record}. `ids=` rejects
    enriched=true (DataCite answers 400), but a query on the id field accepts it, so
    each batch of 100 DOIs goes as query=id:("a" OR "b" …)&enriched=true — the web
    tool's fetchEnrichedForIds. A DOI the API does not return is simply absent."""
    out = {}
    chunk_size = 100
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i + chunk_size]
        q = 'id:(' + ' OR '.join('"' + re.sub(r'([\\"])', r'\\\1', str(d)) + '"' for d in chunk) + ')'
        d = api_get(f'/dois?query={urllib.parse.quote(q)}&page%5Bsize%5D={len(chunk)}'
                    '&enriched=true&affiliation=true&publisher=true&disable-facets=true')
        for rec in d.get('data', []):
            out[rec['id']] = rec
        if len(ids) > chunk_size:
            print(f'    enriched view: {min(i + len(chunk), len(ids))} of {len(ids)}…', flush=True)
    return out


def align_enriched(records, by_id):
    """Align the enriched view to the original sample record for record, so both views
    score the same set. A DOI the enriched fetch did not return keeps its original
    record; the count of those is returned as `missing`."""
    aligned, missing = [], 0
    for r in records:
        e = by_id.get(r['id'])
        if e is None:
            missing += 1
            e = r
        aligned.append(e)
    return aligned, missing


def count_enriched(records):
    """Records for which DataCite reports at least one enrichment record."""
    n = 0
    for r in records:
        data = (((r.get('relationships') or {}).get('enrichments') or {}).get('data'))
        if isinstance(data, list) and data:
            n += 1
    return n


def canon_attrs(x):
    """Attributes with keys sorted and the API's contentUrl null-vs-[] quirk dropped."""
    if isinstance(x, list):
        return [canon_attrs(v) for v in x]
    if isinstance(x, dict):
        return {k: canon_attrs(x[k]) for k in sorted(x) if k != 'contentUrl'}
    return x


def count_changed(records, enriched):
    """An enrichment record is not always APPLIED: DataCite skips it when the depositor
    changed the targeted field after the enrichment was made (or the result would be
    invalid), yet the record still lists it under relationships.enrichments. So Compare
    also counts the records whose enriched attributes really differ from the original."""
    n = 0
    for a, b in zip(records, enriched):
        if a is not b and canon_attrs(a.get('attributes')) != canon_attrs(b.get('attributes')):
            n += 1
    return n


def count_expr(q):
    """The verbatim queries are `.data[] | select(<EXPR>) | { …projection… }`.
    For scoring we only need how many records the select admits, so drop the
    projection (everything from the first `{`) — identical to the web tool."""
    i = q.find('{')
    if i < 0:
        return q
    return re.sub(r'\|\s*$', '', q[:i]).strip()


def score(records, spirals):
    """Count every concept over the sample with jq — one combined program that
    evaluates each DISTINCT count expression once (the web tool's exact scheme),
    with a per-expression fallback if any expression fails at runtime."""
    flat = []
    for s in spirals:
        for it in s['items']:
            if it.get('jq_query'):
                flat.append({'code': s['code'], 'concept': it['concept'], 'jq': it['jq_query']})

    expr_list, expr_index, flat_expr = [], {}, []
    for it in flat:
        e = count_expr(it['jq'])
        if e not in expr_index:
            expr_index[e] = len(expr_list)
            expr_list.append(e)
        flat_expr.append(expr_index[e])

    matched = [0] * len(expr_list)
    errored = [False] * len(expr_list)
    input_str = json.dumps({'data': records})
    program = '{' + ','.join(f'"c{i}":([ {e} ]|length)' for i, e in enumerate(expr_list)) + '}'

    def run_jq(prog, inp):
        p = subprocess.run(['jq', '-c', prog], input=inp, capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else f'jq exited {p.returncode}')
        return p.stdout

    try:
        obj = json.loads(run_jq(program, input_str))
        for i in range(len(expr_list)):
            matched[i] = int(obj.get(f'c{i}', 0))
    except Exception as e:
        print(f'    combined scoring failed ({e}); falling back to per-query…', flush=True)
        for i, expr in enumerate(expr_list):
            try:
                matched[i] = int(run_jq(f'[ {expr} ] | length', input_str).strip())
            except Exception:
                errored[i] = True

    total = len(records)
    by_code = {}
    for s in spirals:
        items = []
        for it, u in zip(flat, flat_expr):
            if it['code'] != s['code']:
                continue
            comp = 0.0 if errored[u] else (matched[u] / total if total > 0 else 0.0)
            comp = min(comp, 1.0)
            items.append({'concept': it['concept'], 'matched': matched[u], 'comp': comp, 'errored': errored[u]})
        items.sort(key=lambda i: i['concept'])
        n = len(items) or 1
        by_code[s['code']] = {
            'spiral': s,
            'res': {
                'items': items,
                'average': sum(min(i['comp'], 1.0) for i in items) / n,
                'exist': sum(1 for i in items if i['comp'] > 0),
                'complete': sum(1 for i in items if i['comp'] >= 1),
                'total': total,
            },
        }
    return by_code


def weighted_total(by_code, codes):
    """Concept-count-weighted average of a set of use-case codes."""
    total_score = total_count = 0
    for code in codes:
        e = by_code.get(code)
        if not e:
            continue
        n = len(e['spiral']['items'])
        total_score += e['res']['average'] * n
        total_count += n
    return total_score / total_count if total_count else 0.0


def build_report(client_id, repo_name, by_code, spirals, records, matching, used_random, query, stamp,
                 view='original', by_code_enriched=None, enriched_count=None, changed_count=None,
                 enriched_missing=0):
    """The useCaseReport JSON — same structure the web tool downloads (its buildReport).

    view 'original': unchanged layout. 'enriched': the scores ARE the enriched view;
    repository.metadataView and enrichedRecords say so. 'compare': the scores are the
    original ones and the enriched view's ride along — fairTotalEnriched & co. in the
    repository block, an `enriched` {average, exist, complete} block per use case, and
    `enrichedCompleteness` per concept — plus changedRecords (records whose enriched
    attributes really differ) and enrichedMissing (DOIs the enriched fetch did not
    return, scored as deposited) when non-zero."""
    # floor(x·10⁴+0.5): JS Math.round semantics (half UP) — Python's round() banker's-rounds
    # halves down (0.53125 -> 0.5312 vs the web tool's 0.5313), breaking report identity
    rnd = lambda x: int(x * 10000 + 0.5) / 10000
    analyzed = len(records)
    repo_total = matching if matching is not None else analyzed
    sampling = (('random sample' if used_random else 'sequential sample')
                if repo_total > analyzed else 'all records')
    cmp = view == 'compare' and by_code_enriched is not None
    use_cases = []
    for s in spirals:
        e = by_code.get(s['code'])
        if not e:
            continue
        res = e['res']
        uc = {
            'code': s['code'],
            'title': s['title'],
            'dialect': s['dialect'],
            'description': s['description'],
            'records': res['total'],
            'average': rnd(res['average']),
            'exist': res['exist'],
            'complete': res['complete'],
            'items': [{'concept': i['concept'],
                       'completeness': None if i['errored'] else rnd(i['comp'])}
                      for i in res['items']],
        }
        # Compare: the enriched view's scores ride along per use case and per concept
        ee = by_code_enriched.get(s['code']) if cmp else None
        if ee:
            res_e = ee['res']
            e_map = {i['concept']: i for i in res_e['items']}
            uc['enriched'] = {'average': rnd(res_e['average']), 'exist': res_e['exist'],
                              'complete': res_e['complete']}
            for it in uc['items']:
                x = e_map.get(it['concept'])
                it['enrichedCompleteness'] = rnd(x['comp']) if (x and not x['errored']) else None
        use_cases.append(uc)
    repository = {
        'id': client_id,
        'name': repo_name or client_id,
        'dateTime': stamp,
        'records': analyzed,
        'totalInRepository': repo_total,
        'sampling': sampling,
    }
    if view != 'original':
        # enriched: the scores above are of DataCite's enriched view · compare: the scores
        # are original, the enriched ones sit beside them. (The web tool also writes
        # metadataView: "original"; here the default view's output stays byte-identical
        # to earlier runs, and a report without the key is an original-view report.)
        repository['metadataView'] = view
    repository.update({
        'query': query or '',
        'fairTotal': rnd(weighted_total(by_code, GROUPS['FAIR'])),
        'projectsTotal': rnd(weighted_total(by_code, GROUPS['Projects'])),
        'shareTotal': rnd(weighted_total(by_code, GROUPS['SHARE'])),
    })
    if enriched_count is not None:
        repository['enrichedRecords'] = enriched_count   # records DataCite lists enrichment records for
    if changed_count is not None:
        repository['changedRecords'] = changed_count     # Compare: records whose enriched view really differs
    if enriched_missing:
        repository['enrichedMissing'] = enriched_missing  # DOIs not returned enriched — scored as deposited
    if cmp:
        repository['fairTotalEnriched'] = rnd(weighted_total(by_code_enriched, GROUPS['FAIR']))
        repository['projectsTotalEnriched'] = rnd(weighted_total(by_code_enriched, GROUPS['Projects']))
        repository['shareTotalEnriched'] = rnd(weighted_total(by_code_enriched, GROUPS['SHARE']))
    return {'repository': repository, 'useCases': use_cases}


def safe_id(client_id):
    return ''.join(ch if (ch.isalnum() or ch in '._-') else '_' for ch in (client_id or 'repository'))


def query_label(query, max_len=80):
    """A compact, filesystem-safe label for a query, so per-run output files don't
    collide (mirrors the MGC desktop tooling). Empty string if no query."""
    if not query:
        return ''
    label = re.sub(r'_+', '_', safe_id(query)).strip('_')
    return label[:max_len].rstrip('_')


def series_label(target):
    """Filename label for a target's filters — an explicit "label" wins, else it is
    derived from the resource type and/or query — followed by the metadata view when
    it is not `original` (`enriched` / `compare`), so an enriched or compare run never
    joins the series of original-view snapshots. Distinct labels = distinct series."""
    if target.get('label'):
        label = re.sub(r'_+', '_', safe_id(target['label'])).strip('_')
    else:
        parts = []
        if target['resource_type']:
            parts.append(f"Resource-type-id_{safe_id(target['resource_type'])}")
        if target['query']:
            parts.append(query_label(target['query']))
        label = '_'.join(p for p in parts if p)
    view = target.get('view') or 'original'
    if view != 'original':
        label = f'{label}_{view}' if label else view
    return label


def build_history(dest, stem, repo_id, label, view='original'):
    """Re-derive <stem>_useCaseHistory.json from this series' snapshots — the same
    structure the MGC score archive uses (snapshots canonical, histories derived).
    The repository block names the series (queryLabel) and, when it is not the
    original one, the metadata view its snapshots score (metadataView)."""
    snap_re = re.compile(re.escape(stem) + r'_useCaseReport__(\d{4}-\d{2}-\d{2}T\d{2})\.json$')
    snaps = sorted((m.group(1), p) for p in dest.iterdir()
                   if (m := snap_re.fullmatch(p.name)))
    snapshots = []
    for stamp, path in snaps:
        rep = json.loads(path.read_text(encoding='utf-8'))
        repository = rep.get('repository')
        snapshots.append({'dateTime': (repository or {}).get('dateTime') or stamp,
                          'source': path.name,
                          'repository': repository,
                          'useCases': rep.get('useCases', [])})
    if not snapshots:
        return None
    out = {'repository': {'id': repo_id, **({'queryLabel': label} if label else {}),
                          **({'metadataView': view} if view != 'original' else {})},
           'note': 'Derived from the snapshot useCaseReport JSONs listed in each entry; '
                   'regenerated by scoreRepository.py on every run rather than edited.',
           'snapshots': snapshots}
    target = dest / f'{stem}_useCaseHistory.json'
    target.write_text(json.dumps(out, indent=1) + '\n', encoding='utf-8')
    return target


def score_one(target, spirals, out_dir, stamp):
    client_id = target['client']
    view = target.get('view') or 'original'
    tag = f"{client_id}{' · ' + target['label'] if target.get('label') else (' · query' if target['query'] else '')}"
    tag += f' · {view}' if view != 'original' else ''
    print(f'  {tag}: fetching…', flush=True)
    # Enriched: ask for the enriched view in the sample fetch itself. Compare: fetch the
    # sample as usual, then the enriched view of exactly those DOIs, so both scores sit on
    # the same records (the web tool's run()).
    records, matching, used_random = fetch_records(
        client_id, target['max'], target['random'], target['resource_type'], target['query'],
        enriched=(view == 'enriched'))
    if not records:
        print(f'  {tag}: no matching records — skipped', flush=True)
        return None
    enriched_records, enriched_count, changed_count, missing = None, None, None, 0
    if view == 'enriched':
        enriched_count = count_enriched(records)
    elif view == 'compare':
        print(f'  {tag}: fetching the enriched view of the same {len(records)} records…', flush=True)
        by_id = fetch_enriched_for_ids([r['id'] for r in records])
        enriched_records, missing = align_enriched(records, by_id)
        enriched_count = count_enriched(enriched_records)
        changed_count = count_changed(records, enriched_records)
    print(f'  {tag}: scoring {len(records)} records '
          f'({matching if matching is not None else "?"} matching)…', flush=True)
    by_code = score(records, spirals)
    by_code_enriched = None
    if enriched_records is not None:
        print(f'  {tag}: scoring the enriched view of the same {len(records)} records…', flush=True)
        by_code_enriched = score(enriched_records, spirals)
    meta = fetch_client_meta(client_id)
    report = build_report(client_id, meta['name'], by_code, spirals,
                          records, matching, used_random, target['query'], stamp,
                          view, by_code_enriched, enriched_count, changed_count, missing)
    safe = safe_id(client_id)
    label = series_label(target)
    stem = f'{safe}_{label}' if label else safe
    dest = out_dir / safe
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / f'{stem}_useCaseReport__{stamp}.json'
    path.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    build_history(dest, stem, client_id, label, view)
    rep = report['repository']
    fair = f"FAIR total {rep['fairTotal'] * 100:.0f}%"
    if view == 'compare':
        fair += f" → {rep['fairTotalEnriched'] * 100:.0f}% enriched"
    if enriched_count is not None:
        fair += f' · {enriched_count} of {len(records)} records have enrichment records'
        if changed_count is not None:
            fair += f', {changed_count} actually changed'
        if missing:
            fair += f', {missing} not returned enriched (original used)'
    print(f'  {tag}: {fair} → {path}', flush=True)
    return path


def strip_json_comments(text):
    """Allow // line comments and /* block */ comments in config.json — a character
    scan that respects strings, so a // inside a query value is never touched.
    (The files this tool WRITES stay strictly comment-free JSON.)"""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if ch == '"':
                in_str = False
            i += 1
        elif ch == '"':
            in_str = True; out.append(ch); i += 1
        elif ch == '/' and i + 1 < n and text[i + 1] == '/':
            while i < n and text[i] != '\n':
                i += 1
        elif ch == '/' and i + 1 < n and text[i + 1] == '*':
            i += 2
            while i + 1 < n and not (text[i] == '*' and text[i + 1] == '/'):
                i += 1
            i += 2
        else:
            out.append(ch); i += 1
    return ''.join(out)


def schedule_due(schedule, today=None):
    """Is a set's schedule due today? daily: every day; weekly: Mondays;
    monthly: the 1st. The workflow cron fires daily so these checks line up."""
    today = today or datetime.now()
    return {'daily': True,
            'weekly': today.weekday() == 0,
            'monthly': today.day == 1}.get(schedule, today.day == 1)


def make_target(entry, defaults):
    """One scoring target from a config entry (a bare client-id string, or an object
    overriding query / resourceType / label / max / random / view) merged over set defaults."""
    if isinstance(entry, str):
        return {**defaults, 'client': entry}
    return {'client': entry.get('client') or entry.get('id') or '',
            'max': entry.get('max', defaults['max']),
            'random': defaults['random'] if entry.get('random') is None else bool(entry['random']),
            'resource_type': entry.get('resourceType', defaults['resource_type']),
            'query': entry.get('query', defaults['query']),
            'label': entry.get('label', ''),
            'view': (norm_view(entry['view'], f"config: repository {entry.get('client') or entry.get('id') or '?'} \"view\"")
                     if entry.get('view') is not None else defaults['view'])}


def is_active(entry):
    """The "active" flag on a set or repository entry: absent means active; false,
    "false", "no", "0" or "off" (any case) park it without deleting the stanza."""
    v = entry.get('active', True)
    if isinstance(v, str):
        return v.strip().lower() not in ('false', 'no', '0', 'off')
    return bool(v)


def build_sets(args, cfg):
    """Resolve CLI + config into scoring sets: {name, schedule, targets}. A config with
    "sets" gets one per entry (each with its own schedule and defaults); a flat config
    or bare CLI flags become a single set."""
    # explicit CLI flags beat config values; otherwise config (set, then flat) wins
    cli = {'max': '--max' in sys.argv, 'random': '--sequential' in sys.argv,
           'resource_type': bool(args.resource_type), 'query': bool(args.query),
           'view': '--view' in sys.argv}

    def defaults_from(over, base):
        return {'max': base['max'] if cli['max'] else over.get('max', base['max']),
                'random': base['random'] if (cli['random'] or over.get('random') is None) else bool(over['random']),
                'resource_type': base['resource_type'] if cli['resource_type'] else over.get('resourceType', base['resource_type']),
                'query': base['query'] if cli['query'] else over.get('query', base['query']),
                'label': '',
                'view': base['view'] if (cli['view'] or over.get('view') is None)
                        else norm_view(over['view'], f"config: set {over['name']} \"view\"" if over.get('name') else 'config "view"')}

    base = {'max': args.max, 'random': args.random,
            'resource_type': args.resource_type, 'query': args.query, 'view': args.view}
    key = lambda t: (t['client'], t['resource_type'], t['query'], t['label'], t['view'])

    def targets_for(over, clients, consortium):
        d = defaults_from(over, base)
        targets = [make_target(e, d) for e in clients
                   if isinstance(e, str) or is_active(e)]
        if consortium:
            seen = {key(t) for t in targets}
            targets += [t for r in consortium_repositories(consortium)
                        if key(t := {**d, 'client': r}) not in seen]
        # a set-level "queries" list cross-multiplies with the set's repositories: every
        # target that did NOT set its own entry-level query becomes one target per query.
        # Entries are strings or {query, label}; an empty-string query keeps the plain
        # whole-repository series alongside the filtered ones.
        if over.get('queries'):
            expanded = []
            for t in targets:
                if t['query'] != d['query']:      # entry-level query override: leave as-is
                    expanded.append(t)
                    continue
                for q in over['queries']:
                    qq = q if isinstance(q, str) else (q.get('query') or '')
                    lbl = '' if isinstance(q, str) else (q.get('label') or '')
                    expanded.append({**t, 'query': qq, 'label': lbl or t['label']})
            targets = expanded
        out, seen = [], set()
        for t in targets:
            if t['client'] and key(t) not in seen:
                seen.add(key(t)); out.append(t)
        return out

    if cfg.get('sets'):
        skipped = [cs.get('name') or f'set{i + 1}' for i, cs in enumerate(cfg['sets']) if not is_active(cs)]
        if skipped:
            print(f'Inactive (skipped): {", ".join(skipped)}', flush=True)
        return [{'name': cs.get('name') or f'set{i + 1}',
                 'schedule': (cs.get('schedule') or 'monthly').lower(),
                 'targets': targets_for(cs, cs.get('repositories', []), cs.get('consortium') or '')}
                for i, cs in enumerate(cfg['sets']) if is_active(cs)]
    clients = args.client or cfg.get('repositories', [])
    consortium = args.consortium or cfg.get('consortium') or ''
    return [{'name': 'default', 'schedule': (cfg.get('schedule') or 'monthly').lower(),
             'targets': targets_for(cfg, clients, consortium)}]


def write_manifest(sets, out_dir):
    """docs/sets.json — which series belong to which set, for the suite's Set Viewer.
    History paths are repo-root-relative so the viewer can resolve them against the
    manifest's own URL. Regenerated every run from the full config (all sets, due or
    not); only series whose history file exists are listed."""
    manifest = {'generated': datetime.now().strftime('%Y-%m-%dT%H'), 'sets': []}
    for st in sets:
        series = []
        for t in st['targets']:
            safe = safe_id(t['client'])
            label = series_label(t)
            stem = f'{safe}_{label}' if label else safe
            path = out_dir / safe / f'{stem}_useCaseHistory.json'
            if path.exists():
                series.append({'client': t['client'], 'label': label,
                               **({'view': t['view']} if t['view'] != 'original' else {}),
                               'history': path.as_posix()})
        manifest['sets'].append({'name': st['name'], 'schedule': st['schedule'], 'series': series})
    Path('docs').mkdir(exist_ok=True)
    Path('docs/sets.json').write_text(json.dumps(manifest, indent=1) + '\n', encoding='utf-8')
    print(f"docs/sets.json: {len(manifest['sets'])} set{'' if len(manifest['sets']) == 1 else 's'}", flush=True)


def main():
    ap = argparse.ArgumentParser(description='Score DataCite repositories against the MGC use cases.')
    ap.add_argument('--client', action='append', default=[],
                    help='repository client id (repeatable); "datacite.all" scores across all of DataCite')
    ap.add_argument('--consortium', default='', help='DataCite consortium id — scores every member repository')
    ap.add_argument('--config', default='', help='JSON config file (see config.json); CLI flags override it')
    ap.add_argument('--max', type=int, default=100, help='records per repository (1–1000·draws, default 100)')
    ap.add_argument('--sequential', dest='random', action='store_false',
                    help='most-recent records instead of a random sample')
    ap.add_argument('--resource-type', default='', help='DataCite resource-type-id filter (e.g. dataset)')
    ap.add_argument('--query', default='', help='DataCite query filter (e.g. IOOS)')
    ap.add_argument('--view', default='original', choices=VIEWS, type=lambda v: str(v).lower(),
                    help='metadata view: original (as deposited, default), enriched (DataCite '
                         'enriched=true), or compare (both on the same records — twice the API calls)')
    ap.add_argument('--spirals', default=str(Path(__file__).with_name('FAIR_spirals.json')),
                    help='use-case catalog (default: the FAIR_spirals.json next to this script)')
    ap.add_argument('--out', default='reports', help='output directory (default reports/)')
    ap.add_argument('--due', action='store_true',
                    help='score only the sets whose schedule is due today (the scheduled '
                         'workflow passes this; without it every set runs)')
    args = ap.parse_args()

    cfg = json.loads(strip_json_comments(Path(args.config).read_text(encoding='utf-8'))) if args.config else {}
    sets = build_sets(args, cfg)
    all_sets = sets   # pre-due-filter: the manifest always reflects the whole config
    if not any(st['targets'] for st in sets):
        ap.error('nothing to score — give --client, --consortium, or a --config with repositories/sets')

    if args.due:
        skipped = [st['name'] for st in sets if not schedule_due(st['schedule'])]
        sets = [st for st in sets if schedule_due(st['schedule'])]
        if skipped:
            print(f'Not due today: {", ".join(skipped)}', flush=True)
        if not sets:
            print('Nothing due today — done.', flush=True)
            return

    if subprocess.run(['jq', '--version'], capture_output=True).returncode != 0:
        sys.exit('jq is required but not on PATH (https://jqlang.org/download/)')

    spirals = json.loads(Path(args.spirals).read_text(encoding='utf-8'))
    out_dir = Path(args.out)
    stamp = datetime.now().strftime('%Y-%m-%dT%H')   # to the hour, matches the web tool

    written, failed = 0, []
    for st in sets:
        n = len(st['targets'])
        print(f"Set {st['name']} ({st['schedule']}): {n} target{'' if n == 1 else 's'} — {stamp}", flush=True)
        for target in st['targets']:
            try:
                if score_one(target, spirals, out_dir, stamp):
                    written += 1
            except Exception as e:
                failed.append(target['client'])
                print(f"  {target['client']}: FAILED — {e}", flush=True)
    if args.config and args.out == 'reports':
        write_manifest(all_sets, out_dir)   # config-driven runs keep the Set Viewer manifest fresh
    print(f'Done — {written} report{"" if written == 1 else "s"} written'
          + (f', {len(failed)} failed: {", ".join(failed)}' if failed else ''), flush=True)
    sys.exit(1 if failed and not written else 0)


if __name__ == '__main__':
    main()
