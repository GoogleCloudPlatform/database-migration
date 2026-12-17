#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Generates the HTML conversion report (conversion_report.html).

Usage: python3 generate_report.py <workspace_dir> <workspace_id>

The page is the Jinja2 template assets/report/conversion_report.html.j2;
labels, the complexity model, the risk constructs and the remediation recipes
are data in assets/report/catalog.yaml.
This script gathers the workspace data and renders the template:

- .cache/state_manager.json: the result of every entity;
- the entity tree: source.sql, pg.sql, context.json (DMS issues),
  dependencies.json, discovered_dependencies.json, entity_summary.md, the
  unit tests (test_plan.json, tests/case-N/*_result.json and
  target_baseline.json) and refinement.json (refinement rounds);
- .cache/base/<entity_path>/pg.sql: the originally downloaded base DDLs, to
  diff changes against the final pg.sql;
- logs/conversion_log.txt: timeline, pg_syntax_test errors, session events.
"""

import collections
import datetime
import difflib
import glob
import json
import os
import re
import sys

from cache_manager import BEST_EFFORT_KEY
from cache_manager import CacheManager
from cache_manager import ddl_fingerprint
from cache_manager import path_to_fullname
from cache_manager import REFINEMENT_FILE
from cache_manager import safe_subpath
from cache_manager import SCHEMA_CHANGES_KEY
from cache_manager import SUMMARY_FILE
from cache_manager import TYPE_TO_DIR
from dependency_discovery import load_discovered
import jinja2
from sql_lex import find_conversion_error_lines
from sql_lex import mask_sql
from sql_lex import strip_sql_comments
import yaml

ASSETS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'assets',
    'report',
)
STATUSES = ('Fully Converted', 'Action Required')
CONVERTED, ACTION = STATUSES
SIZES = ('Low', 'Medium', 'High', 'Critical')
SEVERITY_ORDER = {'high': 0, 'medium': 1, 'low': 2}
STATUS_TONE = {CONVERTED: 'ok', ACTION: 'warn'}
SEV_TONE = {'high': 'err', 'medium': 'warn', 'low': 'info'}
SIZE_TONE = {'Low': 'ok', 'Medium': 'info', 'High': 'warn', 'Critical': 'err'}
DIR_TO_TYPE = {d: t for t, d in TYPE_TO_DIR.items()}
# DMS issue attached to every Gemini-converted DDL; not a finding.
_GEMINI_CARE_NOTE = 'Use Gemini augmented code with care'


def _read(path):
  try:
    with open(path, encoding='utf-8', errors='replace') as f:
      return f.read()
  except OSError:
    return ''


def _load_json(path, default):
  try:
    with open(path, encoding='utf-8') as f:
      return json.load(f)
  except (OSError, ValueError):
    return default


def _lines(sql):
  return sql.rstrip('\n').split('\n') if sql.strip() else []


def _diff_lines(lines):
  """Unified diff lines -> [{cls, text}] for the template."""
  out = []
  for line in lines:
    line = line.rstrip('\n')
    cls = {'+': 'add', '-': 'del', '@': 'hunk'}.get(line[:1], '')
    out.append(
        {'cls': 'file' if line[:3] in ('+++', '---') else cls, 'text': line}
    )
  return out


def _line_list(lines, limit=8):
  more = f' (+{len(lines) - limit} more)' if len(lines) > limit else ''
  return ', '.join(map(str, lines[:limit])) + more


def type_label(entity_type, catalog, plural=False):
  labels = catalog['type_labels'].get(entity_type)
  if labels:
    return labels[plural]
  name = (entity_type or 'Unknown').replace('DATABASE_ENTITY_TYPE_', '')
  return name.replace('_', ' ').title()


def path_type(path):
  """DMS entity type of an entity path (dbo/Tables/T -> ..._TABLE)."""
  parts = path.split('/')
  for part in reversed(parts[:-1]):
    if part in DIR_TO_TYPE:
      return DIR_TO_TYPE[part]
  return 'DATABASE_ENTITY_TYPE_SCHEMA' if len(parts) == 1 else 'UNKNOWN'


# --------------------------------------------------------------------------
# Source analysis
# --------------------------------------------------------------------------

_DECISION_RE = re.compile(
    r'\b(?:IF|ELSIF|ELSEIF|WHILE|WHEN|CATCH|LOOP|GOTO)\b', re.IGNORECASE
)
_NON_DECISION_RE = re.compile(
    r'\bEND\s+(?:IF|LOOP|WHILE|CATCH)\b|'
    r'\b(?:DROP|CREATE)\s+\w+\s+IF\s+(?:NOT\s+)?EXISTS\b',
    re.IGNORECASE,
)


def count_loc(sql):
  """Counts non-blank, non-comment lines."""
  return sum(1 for line in strip_sql_comments(sql).splitlines() if line.strip())


def cyclomatic_complexity(sql):
  """Approximates McCabe complexity: 1 + decision points (IF, WHEN, ...)."""
  return 1 + len(_DECISION_RE.findall(_NON_DECISION_RE.sub(' ', mask_sql(sql))))


def detect_constructs(sql, constructs, entity_type):
  """Returns [{c: construct, lines: [...]}] found in the source code."""
  code = strip_sql_comments(sql)
  found = []
  for c in constructs:
    if c.get('types') and entity_type not in c['types']:
      continue
    lines = {
        code.count('\n', 0, m.start()) + 1 for m in c['regex'].finditer(code)
    }
    if lines:
      found.append({'c': c, 'lines': sorted(lines)})
  return sorted(found, key=lambda f: SEVERITY_ORDER[f['c']['severity']])


def classify_complexity(model, loc, cyclomatic, dependencies, found):
  """Returns (T-shirt size, score) by the catalog's complexity model."""
  severities = [f['c']['severity'] for f in found]
  score = (
      sum(loc > t for t in model['loc_steps'])
      + sum(cyclomatic > t for t in model['cyclomatic_steps'])
      + sum(dependencies > t for t in model['dependency_steps'])
      + min(3, 2 * severities.count('high') + severities.count('medium'))
  )
  limits = (model['low_max'], model['medium_max'], model['high_max'])
  size = next((s for s, top in zip(SIZES, limits) if score <= top), 'Critical')
  return size, score


def trigger_kind(sql):
  """Classifies a trigger as 'DML', 'DDL' or 'Instead-of'."""
  code = mask_sql(sql)
  if re.search(r'\bINSTEAD\s+OF\b', code, re.IGNORECASE):
    return 'Instead-of'
  ddl = (
      r'\bON\s+(?:DATABASE|ALL\s+SERVER|SCHEMA)\b|'
      r'\b(?:FOR|AFTER|BEFORE)\s+(?:CREATE|ALTER|DROP|DDL)_\w+'
  )
  return 'DDL' if re.search(ddl, code, re.IGNORECASE) else 'DML'


# --------------------------------------------------------------------------
# Inputs: conversion log and entity summaries
# --------------------------------------------------------------------------

_LOG_HEAD_RE = re.compile(r'^\[(\d{4}-\d\d-\d\dT[\d:]+Z)\]\s+(.*)$')
_RUN_START = 'INFO: Starting test execution with DDL type:'
_BOOTSTRAP_DONE = (
    'initialize.py with fetch - SUCCESS',
    'READY_BOOTSTRAPPED',
)
_LOOP_START = 'Loop Manager execution: action=get_next_entity'


def _log_errors(message):
  """Extracts [{sqlstate, message, file_line, snippet}] from an ERROR entry."""
  lines = message.splitlines()
  errors = []
  for i, line in enumerate(lines):
    m = re.search(r'SQLSTATE (\w{5})', line)
    if not m:
      continue
    file_line = re.search(r'File Line (\d+)', line)
    snippet = None
    for follow in lines[i + 1 : i + 3]:
      s = re.match(r'\s*LINE \d+:\s?(.*)$', follow)
      if s:
        snippet = s.group(1)
        break
    errors.append({
        'sqlstate': m.group(1),
        'message': re.split(r'\]:\s|\):\s', line)[-1].strip(),
        'file_line': int(file_line.group(1)) if file_line else None,
        'snippet': snippet,
    })
  return errors or [{
      'sqlstate': None,
      'message': lines[0].removeprefix('ERROR:').strip(),
      'file_line': None,
      'snippet': None,
  }]


def parse_log(log_path):
  """Reads the conversion log.

  Args:
    log_path: Path to `conversion_log.txt`.

  Returns:
    (timeline, runs, session): timeline durations; {entity name:
    [{ddl_type, errors}]} for each pg_syntax_test run; session events
    (evicted workers and unvalidated promotions).
  """
  entries = []  # [time, name, message]
  for raw in _read(log_path).splitlines():
    m = _LOG_HEAD_RE.match(raw)
    if m:
      name, _, msg = m.group(2).partition(': ')
      ts = datetime.datetime.strptime(m.group(1), '%Y-%m-%dT%H:%M:%SZ')
      entries.append([ts, name, msg])
    elif entries:
      entries[-1][2] += '\n' + raw
  runs = collections.defaultdict(list)
  session = {'evicted': set(), 'unvalidated_promotions': set()}
  boot_end = loop_start = None
  for ts, name, msg in entries:
    if any(k in msg for k in _BOOTSTRAP_DONE):
      boot_end = ts
    if _LOOP_START in msg and not loop_start:
      loop_start = ts
    if msg.startswith('Session: Worker ') and re.search(
        r' (lost|stalled)', msg
    ):
      session['evicted'].add(name)
    elif msg.startswith(
        'Entity Action: Promoted candidate.sql to pg.sql WITHOUT'
        ' pg_syntax_test validation'
    ):
      session['unvalidated_promotions'].add(name)
    elif msg.startswith('Entity Action: Promoted candidate.sql to pg.sql;'):
      session['unvalidated_promotions'].discard(name)
    elif msg.startswith(_RUN_START):
      runs[name].append({
          'ddl_type': (msg[len(_RUN_START) :].split() or ['?'])[0],
          'errors': [],
      })
    elif msg.startswith('ERROR:') and runs[name]:
      errors = runs[name][-1]['errors']
      seen = {(e['sqlstate'], e['message']) for e in errors}
      errors += [
          e
          for e in _log_errors(msg)
          if (e['sqlstate'], e['message']) not in seen
      ]
  timeline = {}
  if entries:
    start, end = entries[0][0], entries[-1][0]
    loop_from = loop_start or boot_end
    timeline = {
        'start_time': start,
        'end_time': end,
        'bootstrap_gross': (
            (loop_from - start).total_seconds() if loop_from else None
        ),
        'loop_gross': (
            (end - loop_start).total_seconds() if loop_start else None
        ),
    }
  session = {k: sorted(v) for k, v in session.items()}
  return timeline, runs, session


def parse_summary(text):
  """Splits an entity_summary.md into fields and section bodies.

  Parses `- **Key**: value` bullet fields and `## Section` bodies, both keyed
  in lower case.

  Args:
    text: Markdown contents of `entity_summary.md`.

  Returns:
    A `(fields, sections)` tuple of dictionaries keyed by lowercase names.
  """
  fields = {
      k.strip().lower(): re.sub(r'\s*<!--.*?-->', '', v).strip()
      for k, v in re.findall(
          r'^\s*[-*]\s*\*\*([^*]+)\*\*\s*:\s*(.*)$', text, re.M
      )
  }
  sections = {
      m.group(1).strip().lower(): m.group(2).strip()
      for m in re.finditer(
          r'^##\s+(.+?)\s*\n(.*?)(?=^##\s|\Z)', text, re.M | re.S
      )
  }
  return fields, sections


# --------------------------------------------------------------------------
# Object records
# --------------------------------------------------------------------------


# The comment the Test Converter puts on an expected value it recomputed for a
# retyped column (see references/common_invariants.md).
_SCHEMA_CHANGE_RE = re.compile(r'#\s*schema change:\s*(.+)$', re.M)


def _schema_adaptations(entity_dir):
  """['case N: <comment>']: the test values adapted to DMS type changes."""
  pattern = os.path.join(glob.escape(entity_dir), 'tests', 'case-*')
  cases = {
      int(m[1]): path
      for path in glob.glob(os.path.join(pattern, 'test_target.py'))
      if (
          m := re.match(r'case-(\d+)$', os.path.basename(os.path.dirname(path)))
      )
  }
  adaptations = []
  for n, path in sorted(cases.items()):
    found = _SCHEMA_CHANGE_RE.findall(_read(path))
    adaptations += [f'case {n}: {comment.strip()}' for comment in found]
  return adaptations


def _dependencies(entity_dir):
  static = _load_json(os.path.join(entity_dir, 'dependencies.json'), {})
  found = load_discovered(entity_dir)
  depends_on = [d for d in static.get('depends_on') or [] if '/' in d]
  depends_on += [d for d in found['depends_on'] if d not in depends_on]
  discovered = set(found['depends_on'])
  # Found only by scanning the code for calls (maybe wrong), unconfirmed.
  best_effort = set(static.get(BEST_EFFORT_KEY) or []) - discovered
  return {
      'depends_on': depends_on,
      'best_effort': best_effort,
      'dashed': discovered | best_effort,  # not in DMS metadata
      # Dependencies a DMS mapping rule renamed or retyped.
      'schema_changes': static.get(SCHEMA_CHANGES_KEY) or [],
      'used_by': (
          set(static.get('used_directly_by') or [])
          | set(found['used_directly_by'])
      ),
  }


def _tests(entity_dir):
  """Collects source and PostgreSQL unit test cases and results for an entity.

  A case's baseline is its first PostgreSQL run (target_baseline.json). Cases
  without one get an empty baseline (`has_baseline` False).

  Args:
    entity_dir: Path to the entity's directory in the cache.

  Returns:
    A dictionary of aggregated test counts and per-case records.
  """
  plan = _load_json(os.path.join(entity_dir, 'test_plan.json'), {})
  planned = plan.get('test_case_descriptions') if isinstance(plan, dict) else 0
  descs = planned if isinstance(planned, list) else []
  tests_dir = os.path.join(entity_dir, 'tests')
  on_disk = {
      int(m[1]): os.path.join(tests_dir, entry)
      for entry in (os.listdir(tests_dir) if os.path.isdir(tests_dir) else [])
      if (m := re.match(r'case-(\d+)$', entry))
  }

  def load(cdir, file_name):
    data = _load_json(os.path.join(cdir, file_name), {}) if cdir else {}
    return data if isinstance(data, dict) else {}

  cases = []
  for n in sorted(set(range(len(descs))) | set(on_disk)):
    meta = descs[n] if n < len(descs) and isinstance(descs[n], dict) else {}
    cdir = on_disk.get(n, '')
    src = load(cdir, 'source_result.json')
    tgt = load(cdir, 'target_result.json')
    base = load(cdir, 'target_baseline.json')
    dest_only = bool(meta.get('destination_only')) or (
        bool(cdir)
        and os.path.isfile(os.path.join(cdir, 'test_target.py'))
        and not os.path.isfile(os.path.join(cdir, 'test_source.py'))
        and not src.get('status')
    )
    has_baseline = bool(base.get('status'))
    cases.append({
        'n': n,
        'name': meta.get('name') or f'case-{n}',
        'description': meta.get('description') or '',
        'follow_up': bool(meta.get('follow_up')),
        'dest_only': dest_only,
        'src_status': src.get('status'),
        'src_stage': src.get('error_stage'),
        'src_error': (src.get('error_message') or '').strip(),
        'tgt_status': tgt.get('status'),
        'tgt_stage': tgt.get('error_stage'),
        'tgt_error': (tgt.get('error_message') or '').strip(),
        'has_baseline': has_baseline,
        'base_status': base.get('status'),
        'base_stage': base.get('error_stage'),
    })
  src_runs = collections.Counter(c['src_status'] for c in cases)
  tgt_runs = collections.Counter(c['tgt_status'] for c in cases)
  source_cases = [c for c in cases if not c['dest_only']]
  base_runs = collections.Counter(c['base_status'] for c in source_cases)
  # A defect caught by the tests: a source-derived case that failed at its first
  # PostgreSQL run (`base_failed` counts them). Fixed if it passes now.
  defects = [c for c in source_cases if c['base_status'] == 'FAILED']
  fixed = sum(c['tgt_status'] == 'PASSED' for c in defects)
  follow_ups = [c for c in cases if c['follow_up']]
  return {
      'planned': len(cases),
      'src_planned': len(source_cases),
      'dest_only': len(cases) - len(source_cases),
      'src_passed': src_runs['PASSED'],
      'src_failed': src_runs['FAILED'],
      'tgt_passed': tgt_runs['PASSED'],
      'tgt_failed': tgt_runs['FAILED'],
      'base_passed': base_runs['PASSED'],
      'base_failed': len(defects),
      'has_baseline': any(c['has_baseline'] for c in source_cases),
      'defects_fixed': fixed,
      'defects_open': len(defects) - fixed,
      'follow_up': len(follow_ups),
      'follow_up_defects': sum(
          c['base_status'] == 'FAILED' for c in follow_ups
      ),
      'cases': cases,
  }


def test_counts(recs):
  """Aggregates unit test and fix counts across any slice of entity records."""
  recs = list(recs)
  tests = [r['tests'] for r in recs]

  def objects(pred):
    return sum(1 for t in tests if pred(t))

  def passing(t):
    return t['tgt_passed'] > 0 and not t['tgt_failed']

  return {
      'objects': len(recs),
      'tested': objects(lambda t: t['planned']),
      'fixed': sum(r['fixed'] for r in recs),
      'fixed_verified': sum(r['fixed'] and passing(r['tests']) for r in recs),
      # Defects: cases failing at their first PostgreSQL run (base_failed).
      'defects': sum(t['base_failed'] for t in tests),
      **{
          k: sum(t[k] for t in tests)
          for k in (
              'planned src_planned dest_only src_passed src_failed tgt_passed'
              ' tgt_failed defects_fixed defects_open follow_up'
              ' follow_up_defects'
          ).split()
      },
      'obj_tgt_passed': objects(passing),
      'obj_tgt_failed': objects(lambda t: t['tgt_failed']),
      'defect_objects': objects(lambda t: t['base_failed']),
      'defect_objects_fixed': objects(
          lambda t: t['base_failed'] and not t['defects_open']
      ),
      'defect_objects_open': objects(lambda t: t['defects_open']),
  }


# --------------------------------------------------------------------------
# Refinement rounds (refinement.json)
# --------------------------------------------------------------------------


def _version_text(v):
  if v['compiles'] is not None and not v['compiles']:
    return '✗ compile', 'err'
  mark = '✓' if v['compiles'] else '?'
  if v['total']:
    tone = 'ok' if v['passed'] == v['total'] and v['compiles'] else 'warn'
    return f"{mark} {v['passed']}/{v['total']}", tone
  return mark, 'ok' if v['compiles'] else 'info'


# Why the agent converted the DDL again (see _version_reason).
REASON_LABELS = {
    'syntax': 'syntax fix',
    'test': 'failing tests',
    'follow_up': 'failing follow-up tests',
}


def _version_reason(previous, follow_ups):
  """Why a candidate version was written, judged from the version before it.

  `syntax`: the previous version did not compile (or pass plpgsql_check).
  `follow_up`: it compiled and its only failing tests were follow-up tests
  (generated from the Developer's notes). `test`: it compiled but failed
  other tests (or was reworked after a judge rejection).

  Args:
    previous: Previous version dictionary from `refinement.json`.
    follow_ups: Set of follow-up test case numbers as strings.

  Returns:
    One of `'syntax'`, `'follow_up'`, or `'test'`.
  """
  if not previous.get('compiles'):
    return 'syntax'
  failing = {
      str(n) for n, s in (previous.get('cases') or {}).items() if s != 'PASSED'
  }
  if failing and failing <= follow_ups:
    return 'follow_up'
  return 'test'


def load_refinement(entity_dir, final_hash, starting_ddl, follow_ups):
  """Summarizes the versions of an entity's PostgreSQL DDL (refinement.json).

  refinement.json has one entry per distinct DDL version (version 0 is
  normally the starting pg.sql). A version's score is (compiles, passed
  tests), compared lexicographically; it `improved` when it beats every
  earlier version. Every candidate version is an agent conversion of pg.sql;
  all of them are hill climbing except the first AI conversion of a
  DETERMINISTIC starting DDL (`starting_ddl`).

  Args:
    entity_dir: Path to the entity's directory in the cache.
    final_hash: `ddl_fingerprint` of the current `pg.sql`, or None.
    starting_ddl: Starting DDL kind (e.g. `'DETERMINISTIC'`, `'AI'`, `'NONE'`).
    follow_ups: Set of follow-up test case numbers as strings.

  Returns:
    None without versions, else the versions (one dict each, for the
    template) and the per-object totals.
  """
  data = _load_json(os.path.join(entity_dir, REFINEMENT_FILE), {})
  raw = data.get('versions') if isinstance(data, dict) else None
  raw = [v for v in raw or [] if isinstance(v, dict) and v.get('hash')]
  if not raw:
    return None
  # NONE: DMS had no draft; version 0 is the AI conversion of source.sql.
  converted = (starting_ddl or '').upper() == 'NONE'
  start_ai = converted or (starting_ddl or '').upper() in ('AI', 'USER_EDIT')
  scores = [(bool(v.get('compiles')), int(v.get('passed') or 0)) for v in raw]
  best = scores.index(max(scores))
  versions = []
  by_reason = {k: 0 for k in REASON_LABELS}
  for i, v in enumerate(raw):
    reason = _version_reason(raw[i - 1], follow_ups) if i else None
    if i:
      by_reason[reason] += 1
    item = {
        'index': i,
        'hash': v['hash'],
        'compiles': v.get('compiles'),
        'passed': scores[i][1],
        'total': int(v.get('total') or 0),
        'committed': bool(v.get('committed')),
        'final': v['hash'] == final_hash,
        'best': i == best,
        'reason_label': REASON_LABELS.get(
            reason,
            'converted from source.sql' if converted else 'starting pg.sql',
        ),
        'improved': i > 0 and scores[i] > max(scores[:i]),
        'hill_climb': i > 0 and (start_ai or i > 1),
    }
    item['text'], item['tone'] = _version_text(item)
    versions.append(item)
  candidates = len(versions) - 1
  return {
      'versions': versions,
      'candidates': candidates,
      'improvements': sum(v['improved'] for v in versions),
      'by_reason': by_reason,
      'start_ai': start_ai,
      'hill_climb': sum(v['hill_climb'] for v in versions),
      # The object had an AI-converted DDL that hill climbing could apply to.
      'had_ai_ddl': start_ai or candidates > 0,
  }


def refinement_summary(records):
  """Cross-object refinement figures (objects with a refinement.json)."""
  with_history = [r for r in records if r['refinement']]
  refined = [r for r in with_history if r['refinement']['candidates']]

  def bucket(values, labels):
    counts = collections.Counter(min(v, len(labels) - 1) for v in values)
    return [(label, counts.get(i, 0)) for i, label in enumerate(labels)]

  candidates = [r['refinement']['candidates'] for r in refined]
  ai = [r for r in with_history if r['refinement']['had_ai_ddl']]
  climbed = [r for r in ai if r['refinement']['hill_climb']]
  return {
      'conversions': sum(candidates),
      'conversions_by_reason': {
          k: sum(r['refinement']['by_reason'][k] for r in refined)
          for k in REASON_LABELS
      },
      'hill_climb': sum(r['refinement']['hill_climb'] for r in ai),
      'ai_objects': len(ai),
      'climbed_objects': len(climbed),
      'climb_rounds': bucket(
          [r['refinement']['hill_climb'] - 1 for r in climbed],
          ('1', '2', '3+'),
      ),
      'objects': len(with_history),
      'refined': refined,
      'by_candidates': bucket([c - 1 for c in candidates], ('1', '2', '3+')),
  }


def parse_judge(fields):
  """{verdict: ACCEPT|REJECT, reasons} of the `Judge Verdict` bullet or None."""
  m = re.match(
      r'^\W*(ACCEPT|REJECT)\b(.*)$', fields.get('judge verdict', ''), re.I
  )
  if not m:
    return None
  reasons = m.group(2).strip().lstrip('`*').strip().lstrip('-\u2013\u2014:')
  return {'verdict': m.group(1).upper(), 'reasons': reasons.strip()}


def _recipe(spec, catalog, why, title=None, tone='err'):
  return {
      'title': title or spec['title'],
      'tone': tone,
      'why': why,
      'steps': spec.get('steps') or [],
      'script': catalog['scripts'].get(spec.get('script')),
  }


def _recipes(rec, catalog):
  """Remediation recipes for one object, most important first."""
  recipes = []
  if rec['status'] == ACTION:
    guidance = catalog['result_guidance']
    why = guidance.get(
        rec['result'], guidance['default' if rec['finished'] else 'unfinished']
    )
    if rec['missing_objects']:
      why += f' Missing: {", ".join(rec["missing_objects"])}.'
    recipes.append(
        _recipe(
            {}, catalog, why, f'Next step for {rec["result_label"]}', 'warn'
        )
    )
  table = catalog['sqlstate_recipes']
  for err in rec['current_errors']:
    where = f' at pg.sql line {err["line"]}' if err['line'] else ''
    why = (
        f'PostgreSQL reported SQLSTATE {err["sqlstate"]}{where}:'
        f' {err["message"]}.'
    )
    key = err['sqlstate']
    if key == '42P01' and re.search(
        r'relation "(inserted|deleted)"', why, re.I
    ):
      key = '42P01_pseudo_table'
    spec = table.get(key) or table['default']
    title = f'{spec["title"]} ({err["sqlstate"]})' if err['sqlstate'] else None
    recipes.append(_recipe(spec, catalog, f'{why} {spec["why"]}', title))
  if rec['tests']['tgt_failed']:
    bad = [c for c in rec['tests']['cases'] if c['tgt_status'] == 'FAILED']
    names = ', '.join(f"case-{c['n']} ({c['name']})" for c in bad[:3])
    why = (
        f'{len(bad)} PostgreSQL unit test(s) failed ({names})'
        f"{f' (+{len(bad) - 3} more)' if len(bad) > 3 else ''}."
    )
    recipes.append(_recipe(catalog['target_test_recipe'], catalog, why))
  if rec['unimplemented']:
    markers = sorted({m for _, m, _ in rec['unimplemented']})
    ops = sorted({op for _, _, op in rec['unimplemented'] if op})
    why = (
        f'pg.sql still contains {", ".join(markers)} placeholders'
        + (f' ({", ".join(ops)})' if ops else '')
        + ' at line(s) '
        + f'{_line_list(sorted({n for n, _, _ in rec["unimplemented"]}))}.'
    )
    recipes.append(_recipe(catalog['unimplemented_recipe'], catalog, why))
  converted = rec['status'] == CONVERTED
  for f in rec['constructs']:
    c = f['c']
    if c['severity'] == 'high' or (c['severity'] == 'medium' and not converted):
      why = f'{c["note"]} Found at source line(s) {_line_list(f["lines"])}.'
      title = ('Review: ' if converted else '') + c['label']
      tone = 'info' if converted else SEV_TONE[c['severity']]
      recipes.append(_recipe(c, catalog, why, title, tone))
  return list({r['title']: r for r in reversed(recipes)}.values())[::-1]


def _code_panes(rec):
  """Line models of the source and PostgreSQL panes of the inspector."""
  src = [{'n': i, 'code': l} for i, l in enumerate(_lines(rec['source']), 1)]
  pg = [{'n': i, 'code': l} for i, l in enumerate(rec['pg_lines'], 1)]

  def mark(lines, n, tone, tip, ann=None, keep=False):
    if n and 0 < n <= len(lines) and not (keep and lines[n - 1].get('tone')):
      lines[n - 1].update(tone=tone, tip=tip)
      if ann:
        lines[n - 1]['ann'] = ann

  for f in rec['constructs']:
    if f['c']['severity'] != 'low':
      for n in f['lines']:
        mark(src, n, 'warn', f['c']['label'], keep=True)
  for issue in rec['dms_errors']:
    mark(src, issue['line'], 'err', issue['message'].splitlines()[0])
  for n in rec['changed_lines']:
    mark(pg, n, 'chg', 'Changed from downloaded base pg.sql')
  attention = '-- [RCC-MANUAL-ATTENTION] '
  for n, marker, op in rec['unimplemented']:
    note = attention + 'not converted by DMS' + (f' ({op})' if op else '')
    mark(pg, n, 'err', marker, note)
  for err in rec['current_errors']:
    note = f'{attention}SQLSTATE {err["sqlstate"]}: {err["message"]}'
    mark(pg, err['line'], 'err', err['message'], note)

  t = rec['tests']
  if t['tgt_passed'] and not t['tgt_failed']:
    checks = (
        f"passes compilation, plpgsql_check and {t['tgt_passed']}/"
        f"{t['tgt_passed']} PostgreSQL unit test(s)"
    )
  else:
    checks = 'passes compilation and plpgsql_check'
  kind = {'USER_EDIT': 'user edit', 'AI': 'AI DDL', 'NONE': 'no draft'}.get(
      rec['starting_ddl'], 'deterministic DDL'
  )
  auto = f'-- [RCC-AUTO-GENERATED] DMS {kind}'
  bypass = rec['validation_bypass']
  if bypass:
    header = (
        'warn',
        f'{attention}promoted without passing pg_syntax_test ({bypass})',
    )
  elif rec['status'] != CONVERTED:
    header = 'err', f'{attention}{rec["result"]}: fails validation'
  elif rec['outcome'] != 'refined':
    header = 'ok', f'{auto}; {checks} without changes'
  else:
    done = 'converted from the source DDL' if kind == 'no draft' else 'repaired'
    changed = '; changed lines highlighted' if rec['changed_lines'] else ''
    header = (
        'ok',
        f'{auto} {done} by AI and committed to DMS; {checks}{changed}',
    )
  return src, pg, header


def _findings(rec):
  """[{code, tone, text, note, action}]; the `action` ones (to fix) first."""
  todo = []
  if rec['validation_bypass']:
    text = (
        f"Promoted without passing pg_syntax_test: {rec['validation_bypass']}"
    )
    todo.append(('UNVALIDATED', 'warn', text, 'validation bypass'))
  for name in rec['missing_objects']:
    text = f'References {name}, which no entity of the workspace creates'
    todo.append(('MISSING', 'err', text, 'missing object'))
  for c in rec['tests']['cases']:
    if c['tgt_status'] == 'FAILED':
      first = c['tgt_error'].splitlines()[0] if c['tgt_error'] else 'failed'
      text = (
          f"case-{c['n']} ({c['name']}) [{c['tgt_stage'] or 'FAILED'}]: {first}"
      )
      todo.append(('PG TEST', 'err', text, 'PostgreSQL unit test'))
  for err in rec['current_errors']:
    where = f'pg.sql line {err["line"]}: ' if err['line'] else ''
    code = err['sqlstate'] or 'ERROR'
    todo.append((code, 'err', where + err['message'], 'current DDL'))
  for n, marker, op in rec['unimplemented']:
    text = f'pg.sql line {n}: DMS placeholder {marker}'
    todo.append((
        marker.removeprefix('ERROR_'),
        'err',
        text + (f' ({op})' if op else ''),
        '',
    ))
  rest = [
      (e['sqlstate'] or 'ERROR', 'ok', e['message'], 'baseline, fixed by AI')
      for e in rec['baseline_errors']
      if rec['outcome'] == 'refined'
  ]
  for i in rec['dms_issues']:
    tone = {'ERROR': 'err', 'WARNING': 'warn'}.get(i['severity'], 'info')
    where = f'source line {i["line"]}: ' if i['line'] else ''
    text = where + i['message'].splitlines()[0]
    rest.append((f'DMS {i["severity"] or "ISSUE"}', tone, text, ''))
  if rec['status'] == ACTION and not rec['current_errors']:
    rest += [('ISSUE', 'warn', d, '') for d in rec['issue_details']]
  for f in rec['constructs']:
    sev = f['c']['severity']
    note = f'source line(s) {_line_list(f["lines"], 6)}'
    rest.append((sev.upper(), SEV_TONE[sev], f['c']['label'], note))
  return [
      dict(zip(('code', 'tone', 'text', 'note'), f), action=i < len(todo))
      for i, f in enumerate(todo + rest)
  ]


def _action(rec):
  """What still needs fixing in an object, or None when nothing does.

  An object needs fixing when it is not converted, or it is converted but
  PostgreSQL unit tests still fail or it was promoted without validation.
  `summary`: the problem (in the worker's words when it left any); `details`:
  the findings that are still open. `build_records` adds `blockers`.

  Args:
    rec: Entity record dictionary.

  Returns:
    A dictionary with `summary` and `details`, or None if no action is needed.
  """
  if rec['status'] == CONVERTED:
    problems = []
    if failed := rec['tests']['tgt_failed']:
      judge = rec['judge']
      verdict = judge and ' - '.join(
          filter(None, (judge['verdict'], judge['reasons']))
      )
      problems.append(
          f'{failed} PostgreSQL unit test(s) still fail'
          + (f' (Developer Judge: {verdict})' if verdict else '')
      )
    if rec['validation_bypass']:
      problems.append('it was promoted without passing pg_syntax_test')
    if not problems:
      return None
    summary = 'Converted, but ' + ' and '.join(problems)
  else:
    # Without a word from the worker: the guidance for the result.
    summary = next(iter(rec['issue_details']), rec['recipes'][0]['why'])
  return {
      'summary': summary,
      'details': [f for f in rec['findings'] if f['action']],
  }


def _build_record(cm, path_id, info, catalog, source_db, runs):
  """Collects what the report shows about one entity."""
  try:
    entity_dir = cm.entity_dir_path(path_id)
  except ValueError:
    return None
  ctx = _load_json(os.path.join(entity_dir, 'context.json'), {})
  source = _read(os.path.join(entity_dir, 'source.sql'))
  pg = _read(os.path.join(entity_dir, 'pg.sql'))
  pg_lines = _lines(pg)
  fields, sections = parse_summary(
      _read(os.path.join(entity_dir, SUMMARY_FILE))
  )
  name = path_to_fullname(path_id)
  etype = ctx.get('sourceEntityType') or path_type(path_id)
  result = info.get('result') or info.get('status') or 'UNKNOWN'
  if result in ('OK_BASELINE', 'SUCCESS_REFINED'):
    status = CONVERTED
    outcome = 'refined' if result == 'SUCCESS_REFINED' else 'automated'
  else:
    status, outcome = ACTION, 'manual'
  # The DDL was changed by AI and committed (also when tests still fail).
  fixed = result in ('SUCCESS_REFINED', 'IMPROVED_WITH_ISSUES')
  # Missing objects block the entity, or (IMPROVED_WITH_ISSUES) the test fix
  # that should have followed a kept compilation fix.
  missing_objects = (
      [str(o) for o in info.get('missing_objects') or [] if str(o).strip()]
      if result in ('BLOCKED_MISSING_OBJECTS', 'IMPROVED_WITH_ISSUES')
      else []
  )
  # Without the summary line, a conversion of source.sql (its applyDdlKind is
  # already AI) started from no draft.
  starting_ddl = fields.get('starting ddl', '').strip('`') or (
      'NONE' if ctx.get('convertedFromSource') else ctx.get('applyDdlKind')
  )
  tests = _tests(entity_dir)
  refinement = load_refinement(
      entity_dir,
      ddl_fingerprint(pg) if pg.strip() else None,
      starting_ddl,
      {str(c['n']) for c in tests['cases'] if c['follow_up']},
  )

  deps = _dependencies(entity_dir)
  constructs = detect_constructs(
      source, catalog['constructs'].get(source_db, []), etype
  )
  src_loc, cyclomatic = count_loc(source), cyclomatic_complexity(source)
  size, score = classify_complexity(
      catalog['model'],
      src_loc,
      cyclomatic,
      len(set(deps['depends_on']) - deps['best_effort']),
      constructs,
  )

  issues = {}
  for issue in ctx.get('issues') or []:
    msg = (issue.get('message') or '').strip()
    if msg and _GEMINI_CARE_NOTE not in msg:
      sev = (issue.get('severity') or '').replace('ISSUE_SEVERITY_', '')
      line = (issue.get('position') or {}).get('line')
      issues[(sev != 'ERROR', line or 0, msg)] = {
          'severity': sev,
          'line': line,
          'message': msg,
      }
  dms_issues = [issues[k] for k in sorted(issues)]

  pg_runs = [r for r in runs.get(name, []) if r['ddl_type'] == 'PG']
  current_errors = []
  for err in pg_runs[-1]['errors'] if status == ACTION and pg_runs else []:
    line = err['file_line'] or next(
        (
            i
            for i, l in enumerate(pg_lines, 1)
            if err['snippet'] and l.strip() == err['snippet'].strip()
        ),
        None,
    )
    current_errors.append(dict(err, line=line))

  # Placeholders outside comments (the code keeps its lines).
  unimplemented = [
      (
          line_no,
          marker,
          (
              m := re.search(
                  r'No implementation for (\w+)', pg_lines[line_no - 1]
              )
          )
          and m[1],
      )
      for line_no, marker in find_conversion_error_lines('\n'.join(pg_lines))
      if 0 < line_no <= len(pg_lines)
  ]

  diff, changed = [], set()
  try:
    base_pg = _read(cm.base_pg_path(path_id))
  except ValueError:
    base_pg = ''
  before = _lines(base_pg)
  if before and before != pg_lines:
    diff = _diff_lines(
        difflib.unified_diff(
            before,
            pg_lines,
            'base pg.sql (downloaded)',
            'pg.sql (final)',
            lineterm='',
        )
    )
    matcher = difflib.SequenceMatcher(None, before, pg_lines, autojunk=False)
    for tag, _, _, j1, j2 in matcher.get_opcodes():
      if tag in ('replace', 'insert'):
        changed.update(range(j1 + 1, j2 + 1))

  bypass = ctx.get('unvalidatedPromotion')
  validation_bypass = (
      (bypass.get('reason') if isinstance(bypass, dict) else '')
      or fields.get('validation bypass')
      or ''
  ).strip()
  details = (
      info.get('error') or info.get('message'),
      sections.get('unresolved issues'),
  )
  work_log = (
      ('Initial problem', 'initial problem'),
      ('Fix' if fixed else 'Proposed fix', 'description of fix'),
      ('Verification', 'verification'),
  )
  return {
      'name': name,
      'short': name.split('.', 1)[-1],
      'path_id': path_id,
      'schema': path_id.split('/')[0],
      'type': etype,
      'type_label': type_label(etype, catalog),
      'trigger_kind': (
          trigger_kind(source) if etype.endswith('_TRIGGER') else None
      ),
      'status': status,
      'outcome': outcome,
      'fixed': fixed,
      'result': result,
      'result_label': catalog['result_labels'].get(result, result),
      'finished': bool(info.get('result')),
      'missing_objects': missing_objects,
      # Expected test values recomputed for retyped columns (not renames).
      'schema_adaptations': _schema_adaptations(entity_dir),
      'validation_bypass': validation_bypass,
      'refinement': refinement,
      'judge': parse_judge(fields),
      'starting_ddl': starting_ddl,
      'attempts': (
          (info.get('attempts') or 0)
          + (info.get('syntax_fixing_attempts') or 0)
      ),
      'source': source,
      'pg_lines': pg_lines,
      'src_loc': src_loc,
      'pg_loc': count_loc(pg),
      'cyclomatic': cyclomatic,
      'constructs': constructs,
      'size': size,
      'score': score,
      'deps': deps,
      'tests': tests,
      # Why the tests did not run, when they did not (the summary's line).
      'test_plan': fields.get('test plan', ''),
      'dms_issues': dms_issues,
      'dms_errors': [i for i in dms_issues if i['severity'] == 'ERROR'],
      'baseline_errors': pg_runs[0]['errors'] if pg_runs else [],
      'current_errors': current_errors,
      'unimplemented': unimplemented,
      'diff': diff,
      'changed_lines': changed,
      'issue_details': [
          d
          for d in details
          if status == ACTION and d and not d.lower().startswith('none')
      ],
      'fix_log': [
          (label, fields[key])
          for label, key in work_log
          if fields.get(key) and outcome != 'automated'
      ],
  }


def _conversion_rate(rec):
  """100 for converted objects, else the share of lines with no problem."""
  if rec['status'] == CONVERTED:
    return 100
  flagged = {e['line'] for e in rec['current_errors'] if e['line']}
  flagged |= {n for n, _, _ in rec['unimplemented']}
  bad = len(flagged) + len({i['line'] for i in rec['dms_errors'] if i['line']})
  total = max(rec['pg_loc'] or rec['src_loc'], 1)
  return max(0, min(99, round(100 * (total - max(bad, 1)) / total)))


def build_records(cm, catalog, source_db, runs):
  """Builds one record per entity of the state file, sorted by name."""
  state = _load_json(cm.get_state_file_path(), {}).get('entities', {})
  records = sorted(
      (
          rec
          for p, i in state.items()
          if (rec := _build_record(cm, p, i, catalog, source_db, runs))
          is not None
      ),
      key=lambda r: (r['schema'].lower(), r['name'].lower()),
  )
  by_path = {r['path_id']: r for r in records}
  dependents = collections.defaultdict(set)
  for rec in records:
    for dep in rec['deps']['depends_on']:
      dependents[dep].add(rec['path_id'])
  for i, rec in enumerate(records):
    rec['deps']['used_by'] = sorted(
        rec['deps']['used_by'] | dependents[rec['path_id']]
    )
    rec['id'], rec['rate'] = i, _conversion_rate(rec)
    rec['operations'] = []
    rec['recipes'], rec['findings'] = _recipes(rec, catalog), _findings(rec)
    rec['action'] = _action(rec)
    rec['src_code'], rec['pg_code'], rec['pg_header'] = _code_panes(rec)
    search_terms = [
        rec[k] for k in ('name', 'type_label', 'status', 'result', 'size')
    ]
    for f in rec['findings']:
      search_terms.extend((f['code'], f['text']))
    rec['search'] = ' '.join(search_terms).lower()

  def node(path, dashed):
    r = by_path.get(path)
    return {
        'label': r['name'] if r else path_to_fullname(path),
        'title': f'{type_label(path_type(path), catalog)}: {path}',
        'tone': STATUS_TONE[r['status']] if r else 'info',
        'dashed': path in dashed,
    }

  for rec in records:
    if rec['action']:
      # The objects it depends on that need fixing too.
      rec['action']['blockers'] = [
          by_path[d]
          for d in rec['deps']['depends_on']
          if d != rec['path_id']
          and d not in rec['deps']['best_effort']
          and d in by_path
          and by_path[d]['action']
      ]
    rec['graph'] = {
        side: [node(p, rec['deps']['dashed']) for p in rec['deps'][key]]
        for side, key in (('left', 'depends_on'), ('right', 'used_by'))
    }
  return records, by_path


# --------------------------------------------------------------------------
# Cross-object views
# --------------------------------------------------------------------------


def _categories(records, catalog):
  """Groups entity records by catalog category with type breakdowns."""
  rows, placed = [], set()
  for cat in catalog['categories'] + [{'label': 'Other', 'types': None}]:
    types = cat['types'] or {r['type'] for r in records} - placed
    placed.update(types)
    recs = [r for r in records if r['type'] in types]
    if cat['types'] is None and not recs:
      continue
    kinds = collections.Counter(r['trigger_kind'] or r['type'] for r in recs)
    rows.append({
        'label': cat['label'],
        'recs': recs,
        'breakdown': ' \u00b7 '.join(
            f'{k} {n}'
            if k in ('DML', 'DDL', 'Instead-of')
            else f'{n} {type_label(k, catalog, n != 1).lower()}'
            for k, n in kinds.most_common()
        ),
    })
  return rows


def _present_types(records, catalog):
  """Entity types of the records: catalog order first, then first appearance."""
  present = {r['type'] for r in records}
  order = [*catalog['type_labels'], *(r['type'] for r in records)]
  return [t for t in dict.fromkeys(order) if t in present]


def _heatmap(records, catalog, source_db):
  """Rows: constructs found (plus absent high-impact ones); cells: objects."""
  types = _present_types(records, catalog)
  rows = []
  for c in catalog['constructs'].get(source_db, []):
    found = [r for r in records if any(f['c'] is c for f in r['constructs'])]
    if found or c['severity'] == 'high':
      rows.append({
          'c': c,
          'recs': found,
          'cells': [sum(1 for r in found if r['type'] == t) for t in types],
          'open': sum(1 for r in found if r['status'] != CONVERTED),
      })
  rows.sort(key=lambda r: (SEVERITY_ORDER[r['c']['severity']], -len(r['recs'])))
  peak = 1
  for r in rows:
    if r['cells']:
      peak = max(peak, max(r['cells']))
  return {
      'columns': [type_label(t, catalog, True) for t in types],
      'rows': rows,
      'peak': peak,
  }


def _risk(records, open_recs):
  share = 100.0 * len(open_recs) / (len(records) or 1)
  high = lambda r: any(f['c']['severity'] == 'high' for f in r['constructs'])
  critical_open = sum(1 for r in open_recs if r['size'] == 'Critical')
  high_open = sum(1 for r in open_recs if high(r))
  if share >= 25 or critical_open:
    level, tone = 'High', 'err'
  elif share >= 10 or high_open:
    level, tone = 'Moderate', 'warn'
  else:
    level, tone = 'Low', 'ok'
  return {
      'level': level,
      'tone': tone,
      'share': share,
      'high_all': sum(1 for r in records if high(r)),
      'high_open': high_open,
      'critical_open': critical_open,
  }


END_STATES = {
    'DONE': ('Done', 'ok'),
    'PARTIAL': ('Partially done', 'warn'),
    'FAILED': ('Failed', 'err'),
}


def _items(data, key, kind=object):
  """The non-empty `kind` items of the list `data[key]`."""
  return [x for x in data.get(key) or [] if x and isinstance(x, kind)]


def _safe_diff_path(diffs_dir, entity_path):
  """Returns canonical `.diff` path under `diffs_dir`, or None if unsafe."""
  try:
    return safe_subpath(diffs_dir, entity_path, suffix='.diff')
  except ValueError:
    return None


def load_operations(cm, by_path):
  """Workspace operations (operations/*/operation.json), oldest first.

  Each changed entity's record gets the operation in `operations`.

  Args:
    cm: CacheManager for the conversion workspace.
    by_path: Mapping from entity path ID to entity record dictionary.

  Returns:
    List of operation entry dictionaries ordered from oldest to newest.
  """
  root = os.path.join(cm.cache_dir, 'operations')
  names = sorted(os.listdir(root)) if os.path.isdir(root) else []

  def ts(value):
    return str(value).replace('T', ' ').rstrip('Z')

  ops = []
  for name in names:
    try:
      op_dir = safe_subpath(root, name)
    except ValueError:
      continue
    if not os.path.isdir(op_dir):
      continue
    try:
      diffs_dir = safe_subpath(op_dir, 'diffs')
    except ValueError:
      diffs_dir = None
    data = _load_json(os.path.join(op_dir, 'operation.json'), None)
    op = data if isinstance(data, dict) else {}
    state, tone = END_STATES.get(
        str(op.get('end_state')).upper(), ('Unknown', 'info')
    )
    entry = {
        'id': len(ops),
        'dir': name,
        'recorded': bool(op),
        'synopsis': (
            op.get('synopsis') or name.split('_', 2)[-1].replace('-', ' ')
        ),
        'started': ts(
            op.get('started')
            or re.sub(
                r'^(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d).*',
                r'\1-\2-\3 \4:\5:\6',
                name,
            )
        ),
        'finished': ts(op.get('finished') or ''),
        **{
            k: op.get(k) or ''
            for k in ('request', 'outcome', 'summary', 'validation')
        },
        **{k: _items(op, k, dict) for k in ('conversation', 'new_objects')},
        **{k: _items(op, k) for k in ('attention', 'dependency_changes')},
        'state': state,
        'tone': tone,
        'entities': [],
    }
    for e in _items(op, 'entities', dict):
      path = str(e.get('entity_path') or '')
      if not path:
        continue
      rec = by_path.get(path)
      diff_path = _safe_diff_path(diffs_dir, path) if diffs_dir else None
      diff = _read(diff_path) if diff_path else ''
      changed = e.get('role') == 'changed'
      entry['entities'].append(
          dict(
              e,
              rec=rec,
              name=rec['name'] if rec else path_to_fullname(path),
              changed=changed,
              diff=_diff_lines(diff.splitlines()),
          )
      )
      if rec and changed:
        rec['operations'].append(entry)
    entry['changed'] = sum(e['changed'] for e in entry['entities'])
    entry['committed'] = sum(
        bool(e['changed'] and e.get('committed')) for e in entry['entities']
    )
    entry['validated'] = len(entry['entities']) - entry['changed']
    ops.append(entry)
  return ops


def build_view(cm, workspace_id, source_db, catalog):
  """Everything the template renders."""
  timeline, runs, session = parse_log(cm.get_log_file_path())
  records, by_path = build_records(cm, catalog, source_db, runs)
  session['unvalidated_promotions'] = sorted(
      set(session.get('unvalidated_promotions') or ())
      | {r['name'] for r in records if r['validation_bypass']}
  )
  hours = catalog['model']['manual_hours']
  by_outcome = {
      k: [r for r in records if r['outcome'] == k]
      for k in ('automated', 'refined', 'manual')
  }
  open_recs = by_outcome['manual']  # status Action Required
  effort = {k: sum(hours[r['size']] for r in v) for k, v in by_outcome.items()}
  config = _load_json(
      os.path.join(cm.cache_dir, 'ConversionWorkspace.json'), {}
  )
  types = collections.Counter(r['type'] for r in records)
  return {
      'workspace_id': workspace_id,
      'project': config.get('project'),
      'location': config.get('location'),
      'source_label': catalog['source_labels'].get(source_db, source_db),
      'target_label': catalog['target_label'],
      'dialect_intro': catalog['dialect_intro'].get(source_db, ''),
      'generated': (
          datetime.datetime.now(datetime.timezone.utc).strftime(
              '%Y-%m-%d %H:%M UTC'
          )
      ),
      'timeline': timeline,
      'session': session,
      'model': catalog['model'],
      'records': records,
      'by_outcome': by_outcome,
      'type_text': ', '.join(
          f'{n} {type_label(t, catalog, n != 1).lower()}'
          for t, n in types.most_common()
      ),
      'hours': {
          'saved': effort['automated'] + effort['refined'],
          'remaining': effort['manual'],
          **effort,
      },
      'risk': _risk(records, open_recs),
      'heatmap': _heatmap(records, catalog, source_db),
      'categories': _categories(records, catalog),
      'type_groups': [
          (
              type_label(t, catalog, True),
              [r for r in records if r['type'] == t],
          )
          for t in _present_types(records, catalog)
      ],
      # Objects to fix: those not converted first, and among them those that
      # do not wait for another open object.
      'action_items': sorted(
          (r for r in records if r['action']),
          key=lambda r: (
              r['status'] == CONVERTED,
              bool(r['action']['blockers']),
          ),
      ),
      'operations': load_operations(cm, by_path),
      'refinement': refinement_summary(records),
      'missing_objects': _missing_objects(records),
      'schema_changes': _schema_changes(records),
      'schema_adapted': [r for r in records if r['schema_adaptations']],
  }


def _schema_changes(records):
  """[{change, recs}]: each renamed or retyped dependency and its users."""
  by_entity = {}
  for rec in records:
    for change in rec['deps']['schema_changes']:
      entry = by_entity.setdefault(
          change['entity'], {'change': change, 'recs': []}
      )
      entry['recs'].append(rec)
  return [by_entity[p] for p in sorted(by_entity)]


def _missing_objects(records):
  """[{name, recs}]: each missing object and the objects it blocks."""
  blocked = collections.defaultdict(list)
  labels = {}
  for rec in records:
    for name in rec['missing_objects']:
      key = name.strip().lower()
      labels.setdefault(key, name.strip())
      if rec not in blocked[key]:
        blocked[key].append(rec)
  return [
      {'name': labels[k], 'recs': recs}
      for k, recs in sorted(blocked.items(), key=lambda x: (-len(x[1]), x[0]))
  ]


def load_catalog(path=None):
  """Loads catalog.yaml and compiles the construct patterns."""
  with open(
      path or os.path.join(ASSETS_DIR, 'catalog.yaml'), encoding='utf-8'
  ) as f:
    catalog = yaml.safe_load(f)
  for constructs in catalog['constructs'].values():
    for c in constructs:
      c['regex'] = re.compile(c['pattern'], re.IGNORECASE | re.MULTILINE)
  return catalog


def render(view):
  """Renders the HTML conversion report from the prepared view context."""
  env = jinja2.Environment(
      loader=jinja2.FileSystemLoader(ASSETS_DIR),
      autoescape=True,
      trim_blocks=True,
      lstrip_blocks=True,
      undefined=jinja2.StrictUndefined,
      extensions=['jinja2.ext.do'],
  )
  env.globals.update(
      # report.css / report.js are inlined verbatim (`| safe` in the template),
      # not parsed as templates.
      asset=lambda name: _read(os.path.join(ASSETS_DIR, name)),
      status_counts=lambda recs: [
          sum(r['status'] == s for r in list(recs)) for s in STATUSES
      ],
      test_counts=test_counts,
      path_to_fullname=path_to_fullname,
      STATUSES=STATUSES,
      SIZES=SIZES,
      STATUS_TONE=STATUS_TONE,
      SEV_TONE=SEV_TONE,
      SIZE_TONE=SIZE_TONE,
  )
  return env.get_template('conversion_report.html.j2').render(**view)


def main():
  if len(sys.argv) < 3:
    print('Usage: python3 generate_report.py <workspace_dir> <workspace_id>')
    sys.exit(1)
  workspace_dir, workspace_id = sys.argv[1:3]
  config = yaml.safe_load(
      _read(os.path.join(workspace_dir, 'dms-conversion.yaml'))
  )
  source_db = ((config or {}).get('workspace') or {}).get('source_database')
  cm = CacheManager(workspace_dir, workspace_id)
  catalog = load_catalog()
  html = render(
      build_view(cm, workspace_id, (source_db or 'sqlserver').lower(), catalog)
  )
  report_path = os.path.join(cm.cache_dir, 'conversion_report.html')
  with open(report_path, 'w', encoding='utf-8') as f:
    f.write(html)
  print(f'Report generated successfully at: {report_path}')


if __name__ == '__main__':
  main()
