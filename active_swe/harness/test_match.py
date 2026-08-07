"""
Potential evaluation utility functions.

Contains only the framework parsers, test-function extraction, F2P/P2P
matching, dedup logic, and eval_script rendering.
"""
import os
import re as _re
import sys

# Make sibling packages importable when run from the scripts/ directory
_dp_parent = os.path.dirname(os.path.abspath(__file__))
if _dp_parent not in sys.path:
    sys.path.insert(0, _dp_parent)

from .eval_command_utils import (
    extract_test_functions_from_patch as _extract_test_functions_from_patch,
)

from .container import eval_with_retry_bash

from .grading import (
    parse_and_prepare, classify_all_tests, derive_f2p_p2p_from_maps,
)


def _inject_set_plusx(eval_script: str) -> str:
    """Insert 'set +x' before the test command in eval_script to suppress shell trace in test output.
    Finds the rc=$? line and inserts 'set +x' before the preceding command block."""
    lines = eval_script.split('\n')
    # Find the last rc=$? line (marks end of test command)
    rc_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        if 'rc=$?' in lines[i]:
            rc_idx = i
            break
    if rc_idx < 0:
        return eval_script
    # Find where test commands start: walk backwards from rc=$? to find the first
    # non-comment, non-blank line that isn't part of the test execution block.
    # Insert 'set +x' just before the heredoc close marker (after patch is applied).
    # Simpler: find the heredoc close marker line, insert 'set +x' after it.
    heredoc_close_idx = -1
    for i in range(rc_idx - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped in ('OMNIGRIL_HEREDOC', ) or stripped.startswith('EOF_'):
            if _re.match(r'^(OMNIGRIL_HEREDOC|EOF_\w+)\s*$', stripped):
                heredoc_close_idx = i
                break
    if heredoc_close_idx >= 0:
        lines.insert(heredoc_close_idx + 1, 'set +x')
    else:
        # Fallback: insert 2 lines before rc=$?
        # Find the start of the test command block (first non-comment after heredoc)
        lines.insert(rc_idx, 'set +x')
    # Insert 'set -x' after rc=$?
    # Re-find rc_idx since we inserted a line
    for i in range(len(lines) - 1, -1, -1):
        if 'rc=$?' in lines[i]:
            lines.insert(i + 1, 'set -x')
            break
    return '\n'.join(lines)


def _snake_to_camel(name: str) -> str:
    """Convert snake_case to CamelCase (e.g. transactions_test -> TransactionsTest)."""
    return ''.join(word.capitalize() for word in name.split('_'))


def _camel_to_sentence(name: str) -> str:
    """Convert CamelCase test name to spaced sentence for phpunit testdox matching.
    e.g. testFixWithAlphaAlgorithm -> Fix with alpha algorithm
    e.g. testCreateFromIso8601String -> Create from iso 8601 string
    """
    s = name
    if s.startswith('test') and len(s) > 4:
        s = s[4:]
    if s and s[0].isupper():
        s = s[0].lower() + s[1:]
    result = _re.sub(r'([a-z])([A-Z])', r'\1 \2', s)
    result = _re.sub(r'([a-zA-Z])(\d)', r'\1 \2', result)
    result = _re.sub(r'(\d)([a-zA-Z])', r'\1 \2', result)
    result = result.lower()
    if not result:
        return ''
    return result[0].upper() + result[1:]


def extract_test_functions_from_patch(test_patch: str, language: str = "", test_framework: str = "", test_cmd: str = "") -> list:
    """Extended version that also handles CoffeeScript-style it/test syntax,
    Go receiver methods, Ruby def without parens, PHPUnit data providers,
    and adds file stems from patched paths for functional/parametrized test matching."""
    fns = _extract_test_functions_from_patch(test_patch)
    if test_patch:
        # CoffeeScript-style it/test callbacks
        fns.extend(_re.findall(r'(?:it|test)\s+[\'"](.+?)[\'"]\s*,\s*->', test_patch))
        # Go receiver methods: func (s *XxxSuite) TestYyy( -> extract TestYyy
        fns.extend(_re.findall(r'func\s+\([^)]+\)\s+(Test\w+)\s*\(', test_patch))
        # Ruby def test_xxx without parentheses: def test_foo (no parens required)
        fns.extend(_re.findall(r'def\s+(test_\w+)', test_patch))
        # PHP test methods: function testXxx(
        fns.extend(_re.findall(r'(?:public\s+)?function\s+(test\w+)\s*\(', test_patch, _re.IGNORECASE))

        # Rust: #[test] fn xxx() — handle attributes between #[test] and fn
        if language == 'Rust' or test_framework == 'cargo':
            lines = test_patch.split('\n')
            prev_test = False
            for line in lines:
                stripped = line.lstrip('+').lstrip('-').lstrip(' ').strip()
                if stripped == '#[test]' or stripped.startswith('#[test]'):
                    prev_test = True
                    continue
                if prev_test:
                    if stripped.startswith('#['):
                        continue
                    m = _re.match(r'(?:pub\s+)?fn\s+(\w+)\s*\(', stripped)
                    if m and m.group(1) not in fns:
                        fns.append(m.group(1))
                    prev_test = False
                else:
                    prev_test = False

        # C++/googletest: TEST(suite, name), TEST_F, TEST_P
        if language == 'C++' or test_framework == 'googletest':
            for suite, name in _re.findall(r'TEST(?:_F|_P)?\s*\(\s*(\w+)\s*,\s*(\w+)\s*\)', test_patch):
                combined = f'{suite}.{name}'
                if combined not in fns:
                    fns.append(combined)
                if name not in fns:
                    fns.append(name)
                if suite not in fns:
                    fns.append(suite)

        # C/tcl: test {name} { or test "name"
        # Also handle Redis tcltest format: test "description" { ... }
        if language == 'C' or test_framework in ('ctest', 'tcltest'):
            for x in _re.findall(r'test\s+\{([^}]+)\}', test_patch):
                if x not in fns:
                    fns.append(x)
            for x in _re.findall(r'test\s+"([^"]+)"', test_patch):
                if x not in fns:
                    fns.append(x)
            # Redis tcltest: proc test_* or start_server {} { test {name} ... }
            for x in _re.findall(r'start_server\s*\{[^}]*\}\s*\{[^}]*test\s+\{([^}]+)\}', test_patch, _re.DOTALL):
                if x not in fns:
                    fns.append(x)

        # Ruby minitest-spec: test 'name' do / class XxxTest
        if language == 'Ruby' or test_framework in ('minitest', 'rspec'):
            for x in _re.findall(r"test\s+[\"'](.+?)[\"']", test_patch):
                if x not in fns:
                    fns.append(x)
            for x in _re.findall(r'class\s+(\w+)', test_patch):
                if x not in fns:
                    fns.append(x)
            for x in _re.findall(r"(?:it|specify)\s+[\"'](.+?)[\"']", test_patch):
                if x not in fns:
                    fns.append(x)

        # TypeScript mocha/jest: it('x'), test('x'), describe('x')
        # Also handle: test.only('x'), test.skip('x'), it.only('x'), it.skip('x')
        # And: test.each([...])('x', ...), it.each([...])('x', ...)
        if language == 'TypeScript' or test_framework in ('mocha', 'jest'):
            for x in _re.findall(r"(?:it|test)\s*\(\s*[\"'](.+?)[\"']", test_patch):
                if x not in fns:
                    fns.append(x)
            # test.only('x'), test.skip('x'), it.only('x'), it.skip('x')
            for x in _re.findall(r"(?:it|test)\.(?:only|skip|todo|concurrent)\s*\(\s*[\"'](.+?)[\"']", test_patch):
                if x not in fns:
                    fns.append(x)
            # test.each([...])('x', ...) and it.each([...])('x', ...)
            for x in _re.findall(r"(?:it|test)\.each\s*\([^)]*\)\s*\(\s*[\"'](.+?)[\"']", test_patch):
                if x not in fns:
                    fns.append(x)
            for x in _re.findall(r"describe\w*\s*\(\s*[\"'](.+?)[\"']", test_patch):
                if x not in fns:
                    fns.append(x)
            # Jest snapshots: exports[`name`] = ...
            for x in _re.findall(r"exports\[\x60([^\x60]+)\x60\]", test_patch):
                if x not in fns:
                    fns.append(x)

    # Extract filter signals from test_cmd
    if test_cmd:
        # Go -run (split | separated patterns, strip quotes)
        for m in _re.findall(r'''-run\s+["']?([^"'\s]+)["']?''', test_cmd):
            if '|' in m:
                for part in m.split('|'):
                    part = part.strip()
                    if part and part not in fns:
                        fns.append(part)
            elif m not in fns:
                fns.append(m)
        # ctest -R
        for m in _re.findall(r'-R\s+(\S+)', test_cmd):
            if m not in fns:
                fns.append(m)
        # Maven -Dtest=ClassA,ClassB or -Dtest=Class#method
        for m in _re.findall(r'-Dtest=([^\s]+)', test_cmd):
            # Split comma-separated class names: -Dtest=ClassA,ClassB -> ["ClassA", "ClassB"]
            for part in m.split(','):
                part = part.strip()
                if not part:
                    continue
                if part not in fns:
                    fns.append(part)
                if '#' in part:
                    cls = part.split('#')[0]
                    if cls not in fns:
                        fns.append(cls)
        # mocha --fgrep "xxx"
        for m in _re.findall(r'--fgrep\s+"([^"]+)"', test_cmd):
            if m not in fns:
                fns.append(m)
            # Strip mocha tags for matching
            m_stripped = _strip_mocha_tags(m)
            if m_stripped != m and m_stripped not in fns:
                fns.append(m_stripped)
        for m in _re.findall(r"--fgrep\s+'([^']+)'", test_cmd):
            if m not in fns:
                fns.append(m)
            m_stripped = _strip_mocha_tags(m)
            if m_stripped != m and m_stripped not in fns:
                fns.append(m_stripped)
        # jest -t "xxx" (split | separated patterns)
        for m in _re.findall(r'''-t\s+["']([^"']+)["']''', test_cmd):
            if '|' in m:
                for part in m.split('|'):
                    part = part.strip()
                    if part and part not in fns:
                        fns.append(part)
            elif m not in fns:
                fns.append(m)
        # redis --only "xxx"
        for m in _re.findall(r'--only\s+"([^"]+)"', test_cmd):
            if m not in fns:
                fns.append(m)
            # Also add without <placeholder> pattern: "LPOP/RPOP with <count>" -> "LPOP/RPOP with count"
            m_no_angle = _re.sub(r'<([^>]+)>', r'\1', m)
            if m_no_angle != m and m_no_angle not in fns:
                fns.append(m_no_angle)
        for m in _re.findall(r"--only\s+'([^']+)'", test_cmd):
            if m not in fns:
                fns.append(m)
            m_no_angle = _re.sub(r'<([^>]+)>', r'\1', m)
            if m_no_angle != m and m_no_angle not in fns:
                fns.append(m_no_angle)
        # cargo test positional filter (with correct solo-flag handling)
        cargo_m = _re.search(r'cargo\s+test\b(.*?)(?:\||$)', test_cmd)
        if cargo_m:
            args_str = cargo_m.group(1).strip()
            parts = args_str.split()
            _solo_flags = {'--lib', '--bins', '--benches', '--examples', '--doc',
                           '--verbose', '-v', '--no-fail-fast',
                           '--quiet', '-q', '--nocapture', '--no-capture'}
            _arg_flags = {'-p', '--package', '--test', '--features', '--test-threads',
                          '--color', '--config', '-j', '--jobs', '--manifest-path',
                          '--target', '--target-dir', '-F'}
            i = 0
            after_dd = False
            while i < len(parts):
                p = parts[i]
                if p == '--':
                    after_dd = True
                    i += 1
                    continue
                if after_dd:
                    if not p.startswith('-') and len(p) > 2 and p not in fns:
                        fns.append(p)
                        # For cargo module::path::fn, also add bare fn name
                        if '::' in p:
                            bare = p.rsplit('::', 1)[-1]
                            if bare not in fns:
                                fns.append(bare)
                    i += 1
                    continue
                if p in _solo_flags:
                    i += 1
                elif p in _arg_flags:
                    i += 2
                elif p.startswith('-'):
                    i += 1
                else:
                    if len(p) > 2 and p not in fns:
                        fns.append(p)
                        # For cargo module::path::fn, also add bare fn name
                        if '::' in p:
                            bare = p.rsplit('::', 1)[-1]
                            if bare not in fns:
                                fns.append(bare)
                    i += 1

    # For functional-test frameworks (e.g. pylint), the test runner uses parametrized
    # names like test_functional[globals] where "globals" is the file stem of the
    # patched functional test data file (tests/functional/g/globals.py).
    # Extract file stems from diff headers so they can match parametrize IDs.
    # Also derive CamelCase class names and Go test conventions from file stems.
    if test_patch:
        for path in _re.findall(r'diff --git a/(.+?) b/', test_patch):
            stem = path.rsplit('/', 1)[-1].rsplit('.', 1)[0]
            if stem and stem not in fns:
                fns.append(stem)
                # Derive CamelCase variant for Go/Rails class matching
                camel = _snake_to_camel(stem)
                if camel != stem and camel not in fns:
                    fns.append(camel)
                # Go test naming convention: xxx_test.go -> Test{Xxx}
                base = stem
                if base.endswith('_test'):
                    base = base[:-5]
                if base:
                    go_test_name = f'Test{_snake_to_camel(base)}'
                    if go_test_name not in fns:
                        fns.append(go_test_name)
                # Hyphen → underscore variant for ctest/googletest
                if '-' in stem:
                    normalized = stem.replace('-', '_')
                    if normalized not in fns:
                        fns.append(normalized)
            # Snapshot filenames: split on @ (ruff format@statement__import.py.snap)
            if stem and '@' in stem:
                for part in stem.split('@'):
                    clean = part.rsplit('.', 1)[0] if '.' in part else part
                    if clean and len(clean) > 2 and clean not in fns:
                        fns.append(clean)
            # Long __ separated snapshot names (ruff_linter__rules__refurb__tests__FURB177)
            if stem and '__' in stem and len(stem) > 20:
                for part in stem.split('__'):
                    if part and len(part) > 3 and part not in fns:
                        fns.append(part)
    return fns


def _strip_mocha_tags(name):
    """Remove mocha tags like @loki, @sql, @skip from test names."""
    return _re.sub(r'\s+@\w+', '', name).strip()


def _strip_redis_vars(name):
    """Normalize Redis tcltest variable patterns like $resp, $rate.
    e.g. 'LPOP/RPOP with <count> in RESP$resp' -> 'LPOP/RPOP with <count> in RESP'
    This allows matching against log output like 'RESP2' or 'RESP3'.
    """
    return _re.sub(r'\$\w+', '', name).rstrip()


def _strip_cargo_module_path(name):
    """Strip Rust cargo module path prefix, keeping only the function name.
    e.g. parser::tests::test_match -> test_match
    """
    if '::' in name:
        return name.rsplit('::', 1)[-1]
    return name


def _strip_redis_suffix(name):
    """Strip Redis tcltest ' in filepath' suffix from test names.
    e.g. 'LPOP/RPOP with <count> in tests/unit/type/list.tcl' -> 'LPOP/RPOP with <count>'
    """
    return _re.sub(r'\s+in\s+\S+\.tcl$', '', name)


def match_expected_funcs(expected_funcs, test_names, test_file=""):
    """Match expected function names (extracted from test_patch) against
    test names parsed from before/after logs. Returns the set of test names
    that match any expected function.

    Handles:
    - Exact and substring matching (bidirectional: ef in tn OR tn in ef)
    - Case-insensitive substring matching (PYI052 ↔ pyi052)
    - CamelCase to sentence conversion (phpunit testdox: testFixWithAlphaAlgorithm -> Fix with alpha algorithm)
    - CamelCase to snake_case (Rails: transactions_test -> TransactionTest)
    - Go suite matching (DecimalTest -> TestDecimalTestSuite)
    - Hyphen ↔ underscore normalization (ranges-test ↔ ranges_test)
    - Space ↔ underscore normalization (Ruby minitest: test 'name' do → test_name)
    - Suffix/prefix stripping (NestedErrorTest → NestedError, test_xxx → xxx)
    - Mocha @tag stripping (@loki, @sql etc.)
    - Cargo module path normalization (parser::tests::test_match -> test_match)
    - Minitest test_xxx -> test: xxx with spaces conversion
    - Redis tcltest suffix stripping
    - Go subtest prefix matching (TestXxx matches TestXxx/SubTest)
    """
    test_names_set = set(test_names)

    # Build normalized test_names variants for matching
    # Include: original, mocha-tag-stripped, cargo-path-stripped, redis-suffix-stripped
    normalized_tn = {}  # normalized_name -> original_name
    for tn in test_names:
        normalized_tn[tn] = tn
        stripped = _strip_mocha_tags(tn)
        if stripped != tn:
            normalized_tn[stripped] = tn
        cargo_stripped = _strip_cargo_module_path(tn)
        if cargo_stripped != tn:
            normalized_tn[cargo_stripped] = tn
        redis_stripped = _strip_redis_suffix(tn)
        if redis_stripped != tn:
            normalized_tn[redis_stripped] = tn
        # Normalize Redis $var patterns (RESP$resp -> RESP) for matching against log output (RESP2)
        redis_var_stripped = _strip_redis_vars(tn)
        if redis_var_stripped != tn:
            normalized_tn[redis_var_stripped] = tn
    normalized_tn_set = set(normalized_tn.keys())

    matched = set()

    # Build expanded set: original names + sentence conversions + normalizations
    expanded_funcs = set(expected_funcs)
    for fn in list(expected_funcs):
        sentence = _camel_to_sentence(fn)
        if sentence:
            expanded_funcs.add(sentence)
        # Hyphen ↔ underscore
        if '-' in fn:
            expanded_funcs.add(fn.replace('-', '_'))
        if '_' in fn:
            expanded_funcs.add(fn.replace('_', '-'))
        # Space ↔ underscore (Ruby minitest: test 'name with space' → test_name_with_space)
        if ' ' in fn:
            expanded_funcs.add(fn.replace(' ', '_'))
        if '_' in fn and not fn.startswith('test_'):
            expanded_funcs.add(fn.replace('_', ' '))
        # Minitest: test_xxx → test: xxx (two variants)
        # Ruby minitest-spec outputs as "test: description with spaces_and_underscores"
        # Some compound words (max_steps, retry_state) keep underscores in output
        if fn.startswith('test_') and len(fn) > 5:
            # Variant 1: all underscores → spaces (most common)
            expanded_funcs.add('test: ' + fn[5:].replace('_', ' '))
            # Variant 2: preserve underscores (for compound words like max_steps)
            expanded_funcs.add('test: ' + fn[5:])
        # Suffix stripping: NestedErrorTest → NestedError
        for suf in ('Test', '_test', '_spec', 'Spec'):
            if fn.endswith(suf) and len(fn) > len(suf) + 2:
                expanded_funcs.add(fn[:-len(suf)])
        # Prefix stripping: test_xxx → xxx, TestXxx → Xxx
        if fn.startswith('test_') and len(fn) > 6:
            expanded_funcs.add(fn[5:])
        if fn.startswith('Test') and len(fn) > 5 and fn[4:5].isupper():
            expanded_funcs.add(fn[4:])
        # Mocha tag stripping
        stripped = _strip_mocha_tags(fn)
        if stripped != fn:
            expanded_funcs.add(stripped)
        # Cargo module path stripping
        cargo_stripped = _strip_cargo_module_path(fn)
        if cargo_stripped != fn:
            expanded_funcs.add(cargo_stripped)
        # Redis tcltest suffix stripping
        redis_stripped = _strip_redis_suffix(fn)
        if redis_stripped != fn:
            expanded_funcs.add(redis_stripped)
        # Angle bracket removal: <count> → count (Redis tcltest template args)
        if '<' in fn and '>' in fn:
            no_angles = _re.sub(r'<([^>]+)>', r'\1', fn)
            if no_angles != fn and no_angles not in expanded_funcs:
                expanded_funcs.add(no_angles)
        # Redis $var normalization: RESP$resp → RESP (matches RESP2, RESP3 in log output)
        redis_var_stripped = _strip_redis_vars(fn)
        if redis_var_stripped != fn and redis_var_stripped not in expanded_funcs:
            expanded_funcs.add(redis_var_stripped)

    for ef in expanded_funcs:
        # Exact match (original test names)
        if ef in test_names_set:
            matched.add(ef)
            continue
        # Exact match (normalized test names: stripped tags, cargo paths, etc.)
        if ef in normalized_tn_set and normalized_tn[ef] != ef:
            matched.add(normalized_tn[ef])
            continue
        # Qualified name exact match: file::fn
        if test_file and f"{test_file}::{ef}" in test_names_set:
            matched.add(ef)
            continue
        # Case-insensitive exact match
        ef_lower = ef.lower()
        if len(ef_lower) < 3:
            continue
        matched_this_ef = False
        for tn in test_names:
            if tn.lower() == ef_lower:
                matched.add(tn)
                matched_this_ef = True
                break
        if matched_this_ef:
            continue
        # Substring match (bidirectional, case-insensitive): ef in tn OR tn in ef
        # One expected_func may be a substring of many test names (e.g.
        # parametrized pytest), so collect ALL matches, not just the first.
        for tn in test_names:
            if ef_lower in tn.lower() or tn.lower() in ef_lower:
                matched.add(tn)
                continue
        # Also try matching against normalized test names (stripped tags, cargo paths)
        for ntn in normalized_tn_set:
            if ntn in test_names_set:
                continue  # Already matched above
            if ef_lower in ntn.lower() or ntn.lower() in ef_lower:
                matched.add(normalized_tn[ntn])

    # Fuzzy fallback: normalize by removing all underscores, spaces, and colons
    # for minitest-style names that mix spaces and underscores inconsistently.
    # e.g. "test: exponential backoff with max_steps" ≈ "test_exponential_backoff_with_max_steps"
    if not matched:
        for ef in list(expanded_funcs):
            ef_norm = ef.lower().replace('_', '').replace(' ', '').replace(':', '')
            if len(ef_norm) < 5:
                continue
            for tn in test_names:
                tn_norm = tn.lower().replace('_', '').replace(' ', '').replace(':', '')
                if ef_norm == tn_norm:
                    matched.add(tn)

    return matched


def _dedup_status_maps(before_real, after_real):
    """Remove short-form test names when their qualified (::) form exists.

    pytest verbose output can produce both:
      - test_patch.py::TestClass::test_method  (fully qualified)
      - TestClass.test_method                  (short form from FAILURES section)
    These are the same test; keeping both inflates counts and F2P lists.
    """
    to_remove = set()
    for key in before_real:
        if '::' not in key:
            continue
        parts = key.split('::')
        if len(parts) >= 3:
            short = parts[-2] + '.' + parts[-1]
        elif len(parts) == 2:
            short = parts[-1]
        else:
            continue
        if short in before_real or short in after_real:
            to_remove.add(short)
    for key in after_real:
        if '::' not in key:
            continue
        parts = key.split('::')
        if len(parts) >= 3:
            short = parts[-2] + '.' + parts[-1]
        elif len(parts) == 2:
            short = parts[-1]
        else:
            continue
        if short in before_real or short in after_real:
            to_remove.add(short)
    if to_remove:
        before_real = {k: v for k, v in before_real.items() if k not in to_remove}
        after_real = {k: v for k, v in after_real.items() if k not in to_remove}
    return before_real, after_real


def _dedup_parametrized_tests(before_real, after_real):
    """Collapse parametrized test variants: test_foo[a] + test_foo[b] -> test_foo.

    pytest parametrize produces multiple test entries like:
      - test_foo[param1]
      - test_foo[param2]
    These are the same test function with different parameters; they should
    count as ONE test, not N.

    Merging rules (conservative for bug mining / F2P):
      before: FAILED if any variant FAILED/ERROR, else PASSED if any PASSED
      after:  PASSED only if ALL variants PASSED/XPASS, else FAILED if any FAILED/ERROR
    """
    FAIL_STATUSES = frozenset(("FAILED", "ERROR"))
    PASS_STATUSES = frozenset(("PASSED", "XPASS"))

    def _collapse_before(status_map):
        groups = {}
        for name, status in status_map.items():
            base = _re.sub(r'\[.*\]$', '', name)
            if base not in groups:
                groups[base] = []
            groups[base].append((name, status))
        result = {}
        for base, entries in groups.items():
            if len(entries) == 1:
                result[base] = entries[0][1]
                continue
            statuses = {s for _, s in entries}
            if statuses & FAIL_STATUSES:
                result[base] = "FAILED"
            elif statuses & PASS_STATUSES:
                result[base] = "PASSED"
            else:
                result[base] = entries[0][1]
        return result

    def _collapse_after(status_map):
        groups = {}
        for name, status in status_map.items():
            base = _re.sub(r'\[.*\]$', '', name)
            if base not in groups:
                groups[base] = []
            groups[base].append((name, status))
        result = {}
        for base, entries in groups.items():
            if len(entries) == 1:
                result[base] = entries[0][1]
                continue
            statuses = {s for _, s in entries}
            if statuses <= PASS_STATUSES:
                result[base] = "PASSED"
            elif statuses & FAIL_STATUSES:
                result[base] = "FAILED"
            else:
                result[base] = entries[0][1]
        return result

    before_deduped = _collapse_before(before_real)
    after_deduped = _collapse_after(after_real)

    if len(before_deduped) == len(before_real) and len(after_deduped) == len(after_real):
        return before_real, after_real

    return before_deduped, after_deduped





# =============================================================================
# PROMPT (write test_patch + test_cmd)
# =============================================================================
# Compatibility alias. The project uses the paper-aligned Potential prompt as
# the only authoritative test-generation prompt.
from .prompts_paper_aligned import TEST_GEN_PROMPT as PROMPT


# =============================================================================
# Framework detection & log_parser mapping (from rewrite_script.py)
# =============================================================================
FRAMEWORK_PARSER_MAP = {
    'pytest': {'log_parser': 'parse_log_pytest'},
    'unittest': {'log_parser': 'parse_log_django'},
    'django': {'log_parser': 'parse_log_django'},
    'go_test': {'log_parser': 'parse_log_gotest'},
    'ginkgo': {'log_parser': 'parse_log_gotest'},
    'jest': {'log_parser': 'parse_log_jest', 'log_parser_ts': 'parse_log_jest_ts'},
    'vitest': {'log_parser': 'parse_log_vitest', 'log_parser_ts': 'parse_log_vitest_ts'},
    'mocha': {'log_parser': 'parse_log_mocha_ts'},
    'phpunit': {'log_parser': 'parse_log_phpunit'},
    'cargo': {'log_parser': 'parse_log_cargo'},
    'rspec': {'log_parser': 'parse_log_rspec_transformed_json'},
    'minitest': {'log_parser': 'parse_log_minitest'},
    'ruby_unit': {'log_parser': 'parse_log_ruby_unit'},
    'maven': {'log_parser': 'parse_log_maven'},
    'ant': {'log_parser': 'parse_log_ant'},
    'gradle': {'log_parser': 'parse_log_gradle_custom'},
    'googletest': {'log_parser': 'parse_log_googletest'},
    'ctest': {'log_parser': 'parse_log_ctest'},
    'catch2': {'log_parser': 'parse_log_catch2'},
    'boost_test': {'log_parser': 'parse_log_boost_test'},
    'tap': {'log_parser': 'parse_log_tap', 'log_parser_ts': 'parse_log_tap_ts'},
    'karma': {'log_parser': 'parse_log_karma'},
    'ava': {'log_parser': 'parse_log_jest', 'log_parser_ts': 'parse_log_jest_ts'},
    'nosetests': {'log_parser': 'parse_log_django'},
    'cucumber': {'log_parser': 'parse_log_cucumber'},
    'redis': {'log_parser': 'parse_log_redis'},
    'jq_test': {'log_parser': 'parse_log_jq'},
    'doctest': {'log_parser': 'parse_log_doctest'},
    'micropython': {'log_parser': 'parse_log_micropython_test'},
    'sympy': {'log_parser': 'parse_log_sympy'},
    'check': {'log_parser': 'parse_log_check'},
    'assemblyscript': {'log_parser': 'parse_log_assemblyscript'},
    'cppinsights': {'log_parser': 'parse_log_cppinsights'},
}


def _get_log_parser(framework: str, language: str) -> str:
    info = FRAMEWORK_PARSER_MAP.get(framework, {})
    if language == 'TypeScript' and 'log_parser_ts' in info:
        return info['log_parser_ts']
    return info.get('log_parser', '')



# =============================================================================
# Phase 2: Render eval_script from template (runs on DISPATCHER, not in container)
# =============================================================================
_PYTEST_PATTERN_PY = _re.compile(r'(pytest\b|python\s+-m\s+pytest)')


def _enhance_pytest_verbose(script: str) -> str:
    """Ensure pytest commands have -v and -ra for parseable output. Skip heredoc blocks."""
    lines = script.split('\n')
    result_lines = []
    in_heredoc = False
    heredoc_delim = None
    for line in lines:
        stripped = line.strip()
        if not in_heredoc:
            hm = _re.match(r".*<<'(\w+)'", line)
            if hm:
                heredoc_delim = hm.group(1)
                in_heredoc = True
                result_lines.append(line)
                continue
        else:
            if stripped == heredoc_delim:
                in_heredoc = False
            result_lines.append(line)
            continue
        if stripped.startswith('#') or stripped.startswith('echo '):
            result_lines.append(line)
            continue
        if _re.search(r'(?:install|uninstall|download)\s+pytest', stripped):
            result_lines.append(line)
            continue
        if not _PYTEST_PATTERN_PY.search(line):
            result_lines.append(line)
            continue
        # Detect -v in both standalone (-v) and compound flags (-xvs, -vxs, etc.)
        has_v = bool(_re.search(r' -[a-zA-Z]*v[a-zA-Z]*\b', line)) or '--verbose' in line
        has_r = bool(_re.search(r' -r[a-zA-Z]', line))
        if not has_v:
            if 'pytest ' in line:
                m = _re.search(r'(pytest\s+)', line)
                if m:
                    line = line[:m.end()] + '-v ' + line[m.end():]
            elif 'python' in line and '-m pytest' in line:
                m = _re.search(r'(-m\s+pytest)(\s|$)', line)
                if m:
                    line = line[:m.end()] + ' -v' + line[m.end():]
        if not has_r:
            if 'pytest ' in line:
                m = _re.search(r'(pytest\s+)', line)
                if m:
                    line = line[:m.end()] + '-ra ' + line[m.end():]
            elif 'python' in line and '-m pytest' in line:
                m = _re.search(r'(-m\s+pytest)(\s|$)', line)
                if m:
                    line = line[:m.end()] + ' -ra' + line[m.end():]
        line = line.replace('--verbose', '-v')
        result_lines.append(line)
    return '\n'.join(result_lines)


def render_eval_script(template: str, test_patch: str, test_cmd: str) -> str:
    """Render eval_script.sh from template + test_patch + test_cmd.

    This runs on the DISPATCHER (host machine), not inside the container.
    Solves the no-Python-in-container bug: Go/Java/Rust/JS containers don't
    have Python, so the old approach of running _PHASE2_PYTHON inside the
    container failed for 22 instances.
    """
    if not template or not template.strip():
        return "echo 'No template available for this instance'"

    HEREDOC_DELIM = "OMNIGRIL_HEREDOC"
    heredoc_block = "git apply -v - <<'" + HEREDOC_DELIM + "'\n" + test_patch.rstrip('\n') + "\n" + HEREDOC_DELIM
    clean_test_cmd = _re.sub(r'\s*\|\|\s*rc=.+$', '', test_cmd)

    eval_script = template.replace("[TEST_PATCH]", heredoc_block)
    eval_script = eval_script.replace("[TEST_CMD]", clean_test_cmd)
    eval_script = _enhance_pytest_verbose(eval_script)

    _conda_robust = '\n'.join([
        'if command -v conda >&- 2>&1; then eval "$(conda shell.bash hook 2>&-)" || true; fi',
        'conda activate testbed 2>&- || true',
        'source activate testbed 2>&- || true',
    ])
    lines = eval_script.split('\n')
    new_lines = []
    conda_injected = False
    in_heredoc = False
    heredoc_delim = None
    for line in lines:
        stripped = line.strip()
        # Track heredoc blocks to avoid modifying lines inside them
        if in_heredoc:
            new_lines.append(line)
            if stripped == heredoc_delim:
                in_heredoc = False
            continue
        hm = _re.search(r"<<\s*'(\w+)'", line)
        if hm:
            heredoc_delim = hm.group(1)
            in_heredoc = True
            new_lines.append(line)
            continue
        # Make conda activation robust (tolerant + PATH fix), skip useless lines
        if _re.search(r'conda\s+activate\s+testbed', line) and '2>&-' not in line:
            if not conda_injected:
                new_lines.extend(_conda_robust.split('\n'))
                conda_injected = True
            continue
        if _re.search(r'source\s+activate\s+testbed', line) and '2>&-' not in line:
            continue
        if _re.search(r'^\s*conda\s+init\s+bash\s*$', line):
            continue
        if _re.search(r'source\s+\S*/activate\s*$', line) and '2>&-' not in line:
            new_lines.append('source activate 2>&- || true')
            continue
        new_lines.append(line)
    if not conda_injected:
        # Ensure conda env is activated even if template had no conda line
        new_lines.insert(0, '\n'.join(_conda_robust.split('\n')))
    return '\n'.join(new_lines)
