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

"""Shared SQL comment, string-literal, dollar-quote, and statement scanners."""

import re

_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_Q_QUOTE_CLOSE = {"[": "]", "(": ")", "{": "}", "<": ">"}
_PLSQL_START_RE = re.compile(
    r"(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?"
    r"(?:FUNCTION|PROCEDURE|PACKAGE|TRIGGER|LIBRARY"
    r"|TYPE(?!\s+(?:[^\s;(]+\s+)?(?:AS|IS)\s+(?:TABLE\s+OF|VARRAY|VARYING\s+ARRAY)\b))\b"
    r"|DECLARE\b|BEGIN\b)",
    re.IGNORECASE,
)
_COLLECTION_TYPE_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?TYPE\b",
    re.IGNORECASE,
)
_SLASH_LINE_RE = re.compile(r"^[ \t]*/[ \t]*\r?$", re.MULTILINE)
_CREATE_LINE_RE = re.compile(r"^[ \t]*CREATE\b", re.IGNORECASE | re.MULTILINE)
_LEADING_SPACE_RE = re.compile(r"\s*")
_PG_BODY_START_RE = re.compile(
    r"\b(?:AS|IS|DO)\s*(\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$)", re.IGNORECASE
)


def _scan_sql(
    sql: str,
    *,
    blank_comments: bool = True,
    blank_strings: bool = False,
    blank_dollar_quotes: bool = False,
    blank_identifiers: bool = False,
    oracle_q_quotes: bool = True,
    dollar_quotes: bool = True,
    keep_dollar_delimiters: bool = False,
) -> str:
  r"""Single-pass SQL scanner replacing selected spans with spaces (keeping \n).

  T-SQL bracketed identifiers (`[name]`) are not recognised: a quote or a
  comment marker inside one is read as such.

  Args:
    sql: Input SQL text.
    blank_comments: Whether to blank out line and block comments.
    blank_strings: Whether to blank out single-quoted string literals.
    blank_dollar_quotes: Whether to blank out dollar-quoted literals.
    blank_identifiers: Whether to blank out double-quoted identifiers.
    oracle_q_quotes: Whether to recognize Oracle `q'...'` quote literals.
    dollar_quotes: Whether to recognize PostgreSQL `$$...$$` dollar quotes.
    keep_dollar_delimiters: Whether to keep the outer `$tag$` delimiters when
      blanking dollar-quoted bodies.

  Returns:
    The SQL string with selected spans replaced by spaces.
  """
  out = list(sql)
  i, n = 0, len(sql)

  def blank(start: int, end: int) -> None:
    for k in range(start, min(end, n)):
      if out[k] != "\n":
        out[k] = " "

  def starts_q_quote(k: int) -> bool:
    prev = sql[k - 1] if k else ""
    if prev and prev in "nN":
      prev = sql[k - 2] if k > 1 else ""
    return not (prev and (prev.isalnum() or prev in "_$#"))

  while i < n:
    c = sql[i]
    nxt = sql[i + 1 : i + 2]

    if c == "-" and nxt == "-":
      end = sql.find("\n", i)
      end = n if end < 0 else end
      if blank_comments:
        blank(i, end)
      i = end
      continue

    if c == "/" and nxt == "*":
      end = sql.find("*/", i + 2)
      end = n if end < 0 else end + 2
      if blank_comments:
        blank(i, end)
      i = end
      continue

    if (
        oracle_q_quotes
        and c in "qQ"
        and nxt == "'"
        and i + 2 < n
        and starts_q_quote(i)
    ):
      close = _Q_QUOTE_CLOSE.get(sql[i + 2], sql[i + 2]) + "'"
      end = sql.find(close, i + 3)
      end = n if end < 0 else end + 2
      if blank_strings:
        prefix = 1 if i > 0 and sql[i - 1] in "nN" else 0
        blank(i - prefix, end)
      i = end
      continue

    if c == "'":
      is_e_string = (
          i > 0
          and sql[i - 1] in "eE"
          and (i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$#"))
      )
      end = i + 1
      while end < n:
        ch = sql[end]
        if is_e_string and ch == "\\":
          end += 2
          continue
        if ch == "'":
          if sql[end + 1 : end + 2] == "'":
            end += 2
            continue
          end += 1
          break
        end += 1
      else:
        end = n
      if blank_strings:
        blank(i - (1 if is_e_string else 0), end)
      i = end
      continue

    if (
        dollar_quotes
        and c == "$"
        and not (i and (sql[i - 1].isalnum() or sql[i - 1] in "_$#"))
    ):
      m = _DOLLAR_TAG_RE.match(sql, i)
      if m:
        tag = m.group(0)
        close_idx = sql.find(tag, m.end())
        inner_end = n if close_idx < 0 else close_idx
        end = n if close_idx < 0 else close_idx + len(tag)
        if not blank_dollar_quotes:
          # Usually a routine body: scan it as code, but never past its
          # closing tag (a comment marker or an odd quote inside the span
          # must not swallow what follows it).
          out[m.end() : inner_end] = _scan_sql(
              sql[m.end() : inner_end],
              blank_comments=blank_comments,
              blank_strings=blank_strings,
              blank_identifiers=blank_identifiers,
              oracle_q_quotes=oracle_q_quotes,
          )
        elif keep_dollar_delimiters:
          blank(m.end(), inner_end)
        else:
          blank(i, end)
        i = end
        continue

    if c == '"':
      end = i + 1
      while end < n:
        if sql[end] == '"':
          if sql[end + 1 : end + 2] == '"':
            end += 2
            continue
          end += 1
          break
        end += 1
      else:
        end = n
      if blank_identifiers:
        blank(i, end)
      i = end
      continue

    i += 1

  return "".join(out)


def strip_sql_comments(sql: str | None) -> str:
  r"""Replaces SQL comments with spaces, preserving newlines (\n)."""
  if not sql:
    return ""
  return _scan_sql(sql, blank_comments=True, blank_strings=False)


def mask_sql(
    sql: str | None,
    *,
    mask_dollar_quotes: bool = False,
    mask_identifiers: bool = False,
    dollar_quotes: bool = True,
) -> str:
  """Replaces comments and string literals (and optional spans) with spaces.

  Pass `dollar_quotes=False` for source-engine SQL, where `$$` is not a quote
  (e.g. Oracle `$$PLSQL_UNIT`).

  Args:
    sql: Input SQL text, or None.
    mask_dollar_quotes: Whether to mask dollar-quoted string bodies.
    mask_identifiers: Whether to mask double-quoted identifiers.
    dollar_quotes: Whether to recognize PostgreSQL dollar-quoted strings.

  Returns:
    The masked SQL string, or empty string if `sql` is None or empty.
  """
  if not sql:
    return ""
  return _scan_sql(
      sql,
      blank_comments=True,
      blank_strings=True,
      blank_dollar_quotes=mask_dollar_quotes,
      blank_identifiers=mask_identifiers,
      dollar_quotes=dollar_quotes,
  )


# DMS conversion-error placeholders emitted outside SQL comments:
# `ERROR_TYPE(`, `ERROR_UNSUPPORTED(`, and `ERROR_UNIMPLEMENTED(` (also
# matching bare `ERROR_UNIMPLEMENTED` for backward compatibility).
# String literals are intentionally NOT masked because DMS emits PL/pgSQL
# stubs such as `RAISE EXCEPTION 'ERROR_UNIMPLEMENTED: ...';`.
_CONVERSION_ERROR_MARKER_RE = re.compile(
    r"\b(ERROR_UNIMPLEMENTED\b|ERROR_UNSUPPORTED\s*\(|ERROR_TYPE\s*\()"
)


def find_conversion_error_lines(ddl: str | None) -> list[tuple[int, str]]:
  """Returns `(1-based line_no, marker_name)` pairs found outside comments."""
  if not ddl:
    return []
  code = strip_sql_comments(ddl)
  hits: list[tuple[int, str]] = []
  seen: set[tuple[int, str]] = set()
  for m in _CONVERSION_ERROR_MARKER_RE.finditer(code):
    line_no = code.count("\n", 0, m.start()) + 1
    name = m.group(1).rstrip("( \t\r\n")
    key = (line_no, name)
    if key not in seen:
      seen.add(key)
      hits.append(key)
  return hits


def find_conversion_error_markers(ddl: str | None) -> list[str]:
  """Returns deduplicated DMS error marker names found outside SQL comments."""
  seen: list[str] = []
  for _, name in find_conversion_error_lines(ddl):
    if name not in seen:
      seen.append(name)
  return seen


def has_conversion_error_marker(ddl: str | None) -> bool:
  """True if `ddl` contains any DMS conversion error marker outside comments."""
  return bool(ddl) and bool(
      _CONVERSION_ERROR_MARKER_RE.search(strip_sql_comments(ddl))
  )


def first_conversion_error_line(ddl: str | None) -> int | None:
  """Returns the 1-based line number of the first error marker outside comments."""
  hits = find_conversion_error_lines(ddl)
  return hits[0][0] if hits else None


def mask_oracle(sql: str) -> str:
  """Masks Oracle comments, string/q-quote literals, and quoted identifiers."""
  return _scan_sql(
      sql,
      blank_comments=True,
      blank_strings=True,
      blank_dollar_quotes=False,
      blank_identifiers=True,
      oracle_q_quotes=True,
      dollar_quotes=False,
  )


def split_oracle(sql: str) -> list[str]:
  """Splits Oracle SQL into executable statements (preserving PL/SQL `;`)."""
  masked = mask_oracle(sql)
  statements, pos, n = [], 0, len(sql)
  while pos < n:
    begin = _LEADING_SPACE_RE.match(masked, pos).end()
    if begin >= n:
      break
    line_start = masked.rfind("\n", 0, begin) + 1
    slash = _SLASH_LINE_RE.search(masked, max(line_start, pos))
    if slash and slash.start() <= begin:
      pos = slash.end()
      continue
    if _PLSQL_START_RE.match(masked, begin):
      end, pos = (slash.start(), slash.end()) if slash else (n, n)
      create = _CREATE_LINE_RE.search(masked, begin + 1)
      if create and create.start() < end:
        end = pos = create.start()
    else:
      is_coll_type = bool(_COLLECTION_TYPE_RE.match(masked, begin))
      semi = masked.find(";", begin)
      if 0 <= semi < (slash.start() if slash else n):
        end = semi + 1 if is_coll_type else semi
        pos = semi + 1
      elif slash:
        end, pos = slash.start(), slash.end()
      else:
        end = pos = n
    text = sql[begin:end].strip()
    if text:
      statements.append(text)
  return statements


def find_plpgsql_body_line(sql: str, proname: str | None = None) -> int:
  """Finds the 1-based line of a PL/pgSQL routine's opening dollar quote."""
  if not sql:
    return 1
  # Blank comments and single-quoted strings, keeping $tag$ tokens intact so
  # `AS\n$$` across lines matches and `$$` inside comments/strings is ignored.
  cleaned = _scan_sql(
      sql,
      blank_comments=True,
      blank_strings=True,
      blank_dollar_quotes=True,
      keep_dollar_delimiters=True,
  )
  start_offset = 0
  if proname:
    quoted_name = re.escape(proname.replace('"', '""'))
    create_re = re.compile(
        r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+"
        r'(?:(?:[A-Za-z0-9_$]+|"(?:[^"]|"")+")\s*\.\s*)?'
        rf'(?:"{quoted_name}"|{re.escape(proname)}(?![A-Za-z0-9_$]))',
        re.IGNORECASE,
    )
    m_create = create_re.search(cleaned)
    if m_create:
      start_offset = m_create.start()

  for pattern in (_PG_BODY_START_RE, _DOLLAR_TAG_RE):
    m = pattern.search(cleaned, start_offset)
    if m:
      quote_offset = m.start(1) if pattern is _PG_BODY_START_RE else m.start()
      return cleaned.count("\n", 0, quote_offset) + 1
  if start_offset:
    return find_plpgsql_body_line(sql, None)
  return 1
