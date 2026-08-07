"""Rule-based eval script utilities for test framework detection and command validation.

Ported from rewrite_eval_script.py (LLM-dependent code removed).
This module provides:
- Framework detection from eval_script content (detect_framework) and repo config files (detect_framework_from_repo)
- Test command extraction/replacement from eval_script
- Verbose flag validation and auto-fixing (validate_rewrite)
- Framework→log_parser mapping
"""
import json
import re
from pathlib import Path
from typing import Optional, Tuple, List


# =============================================================================
# Framework → log_parser + flags + format + languages (single source of truth)
# =============================================================================

FRAMEWORK_INFO = {
    'pytest': {
        'log_parser': 'parse_log_pytest',
        'format': 'Lines starting with PASSED/FAILED/ERROR followed by test name. Add -v to pytest.',
        'flags': '-v',
        'languages': {'Python'},
    },
    'unittest': {
        'log_parser': 'parse_log_django',
        'format': 'test_name ... ok / test_name ... FAIL / test_name ... ERROR. Add -v to python -m unittest.',
        'flags': '-v',
        'languages': {'Python'},
    },
    'django': {
        'log_parser': 'parse_log_django',
        'format': 'test_name ... ok / test_name ... FAIL / test_name ... ERROR. Use manage.py test --verbosity=2 or python -m unittest -v.',
        'flags': '--verbosity=2',
        'languages': {'Python'},
    },
    'go_test': {
        'log_parser': 'parse_log_gotest',
        'format': '--- PASS: TestName (0.00s) / --- FAIL: TestName (0.00s). Add -v to go test.',
        'flags': '-v',
        'languages': {'Go'},
    },
    'ginkgo': {
        'log_parser': 'parse_log_gotest',
        'format': 'Same as go test -v. Add -v to ginkgo, or use go test -v instead.',
        'flags': '-v',
        'languages': {'Go'},
    },
    'jest': {
        'log_parser': 'parse_log_jest',
        'format': '✓ test_name (10ms) / ✕ test_name (10ms). For npm/yarn scripts: add -- --verbose. For direct jest: add --verbose.',
        'flags': '--verbose',
        'log_parser_ts': 'parse_log_jest_ts',
        'languages': {'JavaScript', 'TypeScript'},
    },
    'vitest': {
        'log_parser': 'parse_log_vitest',
        'format': '✓ test_name 10ms / × test_name 10ms / ↓ test_name [skipped]. Add --reporter=verbose.',
        'flags': '--reporter=verbose',
        'log_parser_ts': 'parse_log_vitest_ts',
        'languages': {'JavaScript', 'TypeScript'},
    },
    'mocha': {
        'log_parser': 'parse_log_mocha_ts',
        'format': '✔ test_name / ✖ test_name / 1) test_name. Add --reporter spec to mocha command.',
        'flags': '--reporter spec',
        'languages': {'JavaScript', 'TypeScript'},
    },
    'phpunit': {
        'log_parser': 'parse_log_phpunit',
        'format': 'SuiteName header then ✔/✘/↩ test_name per test. Add --testdox to phpunit.',
        'flags': '--testdox',
        'languages': {'PHP'},
    },
    'cargo': {
        'log_parser': 'parse_log_cargo',
        'format': 'test test_name ... ok / test test_name ... FAILED. Default cargo test output, no extra flags needed.',
        'flags': '',
        'languages': {'Rust'},
    },
    'rspec': {
        'log_parser': 'parse_log_rspec_transformed_json',
        'format': 'test_name - passed / test_name - failed. Use: rspec --format json --no-color ... | jq -r \'.examples[] | "\\(.full_description) - \\(.status)"\' 2>&- || cat',
        'flags': '--format json --no-color',
        'languages': {'Ruby'},
    },
    'minitest': {
        'log_parser': 'parse_log_minitest',
        'format': 'ClassName. test_method = 0.00 s = . (pass) / = F (fail) / = E (error). Use: ruby -Ilib:test test_file.rb -v | sed "s/#/. /g"',
        'flags': '-v | sed \'s/#/. /g\'',
        'languages': {'Ruby'},
    },
    'ruby_unit': {
        'log_parser': 'parse_log_ruby_unit',
        'format': 'test_name: . (pass) / test_name: E (error) / test_name: F (fail) / test_name: O (skip). Default ruby test/unit output, no extra flags needed.',
        'flags': '',
        'languages': {'Ruby'},
    },
    'maven': {
        'log_parser': 'parse_log_maven',
        'format': 'set -x shows -Dtest=ClassName, then BUILD SUCCESS/FAILURE. Run each test individually via mvn test -Dtest=ClassName. Ensure set -x is in the script.',
        'flags': 'set -x',
        'languages': {'Java'},
    },
    'ant': {
        'log_parser': 'parse_log_ant',
        'format': '[junit] [PASS] test_name / [junit] [FAIL] test_name / [junit] [ERR] test_name. Use ant with JUnit formatter. Ensure output includes [junit] prefixed lines.',
        'flags': '',
        'languages': {'Java'},
    },
    'gradle': {
        'log_parser': 'parse_log_gradle_custom',
        'format': 'TestClass > testMethod PASSED/FAILED. Add --info flag: ./gradlew test --info',
        'flags': '--info',
        'languages': {'Java'},
    },
    'googletest': {
        'log_parser': 'parse_log_googletest',
        'format': '[ RUN      ] TestSuite.TestName / [       OK ] TestSuite.TestName / [  FAILED  ] TestSuite.TestName. Default gtest output, no extra flags needed.',
        'flags': '',
        'languages': {'C', 'C++'},
    },
    'ctest': {
        'log_parser': 'parse_log_ctest',
        'format': '1/10 Test #1: name ... Passed/Failed. Add -V to ctest.',
        'flags': '-V',
        'languages': {'C', 'C++'},
    },
    'catch2': {
        'log_parser': 'parse_log_catch2',
        'format': 'PASSED: test_name / FAILED: test_name. Add -s or --reporter console to the test binary.',
        'flags': '-s',
        'languages': {'C++'},
    },
    'boost_test': {
        'log_parser': 'parse_log_boost_test',
        'format': 'test_name: passed / test_name: failed or PASSED: test_name / FAILED: test_name. Add --log_level=all to the test binary.',
        'flags': '--log_level=all',
        'languages': {'C++'},
    },
    'tap': {
        'log_parser': 'parse_log_tap',
        'format': 'ok 1 test_name / not ok 2 test_name. MUST use a TAP-producing runner (e.g. tape, or node with tap reporter). Generic npm test will NOT produce TAP output.',
        'flags': '',
        'log_parser_ts': 'parse_log_tap_ts',
        'languages': {'JavaScript', 'TypeScript'},
    },
    'karma': {
        'log_parser': 'parse_log_karma',
        'format': 'Indented suite hierarchy with ✔/✖ symbols. Output format depends on karma.conf.js reporter config — cannot be controlled via command line flags alone.',
        'flags': 'npx karma start --single-run --reporters=karma-spec-reporter 2>&- || npx karma start --single-run 2>&-',
        'languages': {'JavaScript', 'TypeScript'},
    },
    'ava': {
        'log_parser': 'parse_log_jest',
        'format': '✓ test_name / ✕ test_name. Add --verbose flag. Pipe through: sed "s/✔/✓/g; s/✖/✕/g" to convert AVA symbols to Jest-compatible.',
        'flags': '--verbose | sed \'s/✔/✓/g; s/✖/✕/g\'',
        'log_parser_ts': 'parse_log_jest_ts',
        'languages': {'JavaScript', 'TypeScript'},
    },
    'nosetests': {
        'log_parser': 'parse_log_django',
        'format': 'test_name ... ok / test_name ... FAIL / test_name ... ERROR. Add -v to nosetests.',
        'flags': '-v',
        'languages': {'Python'},
    },
    'cucumber': {
        'log_parser': 'parse_log_cucumber',
        'format': 'Scenario Name .....F (scenario name followed by dots, ending with F for fail). Use default cucumber output. Do NOT use --format progress (it hides scenario names).',
        'flags': '',
        'languages': {'Ruby'},
    },
    'redis': {
        'log_parser': 'parse_log_redis',
        'format': '[ok]: test_name (1ms) / [err]: test_name / [skip]: test_name. Default redis test output, no extra flags needed.',
        'flags': '',
        'languages': {'C'},
    },
    'jq_test': {
        'log_parser': 'parse_log_jq',
        'format': 'PASS: test_name / FAIL: test_name. Default jq test output, no extra flags needed.',
        'flags': '',
        'languages': {'C'},
    },
    'doctest': {
        'log_parser': 'parse_log_doctest',
        'format': 'XML output from doctest -s -r=xml. Add -s -r=xml flags to the test binary.',
        'flags': '-s -r=xml',
        'languages': {'C++'},
    },
    'micropython': {
        'log_parser': 'parse_log_micropython_test',
        'format': 'pass test_name / FAIL test_name / skip test_name. Default micropython test output, no extra flags needed.',
        'flags': '',
        'languages': {'C'},
    },
    'sympy': {
        'log_parser': 'parse_log_sympy',
        'format': 'test_name ok / test_name F / test_name E. Use bin/test (do NOT use pytest).',
        'flags': '',
        'languages': {'Python'},
    },
}


def get_parser_for_framework(framework: str, language: str) -> str:
    """Select the correct log_parser based on framework + language.

    For JS/TS frameworks, TypeScript gets the _ts variant when available.
    """
    info = FRAMEWORK_INFO.get(framework)
    if not info:
        return ''
    if language == 'TypeScript' and 'log_parser_ts' in info:
        return info['log_parser_ts']
    return info.get('log_parser', '')


def get_required_flags(framework: str) -> str:
    """Return the required verbose/format flag string for a framework."""
    info = FRAMEWORK_INFO.get(framework)
    return info['flags'] if info else ''


# =============================================================================
# Extract and replace test_command from eval_script
# =============================================================================

AFTER_PATTERNS = [
    r'^rc=\$\?', r'^OMNIGRIL_EXIT_CODE', r'^exit\b',
    r'^git\s+checkout', r'^git\s+reset',
]

TEST_RUNNER_KEYWORDS = [
    'pytest', 'python -m pytest', 'python -m unittest',
    'go test', 'ginkgo', 'cargo test',
    'jest', 'mocha', 'vitest', 'karma', 'ava',
    'npm test', 'yarn test', 'npm run test',
    'phpunit', 'vendor/bin/phpunit',
    'rspec', 'bundle exec rspec', 'bundle exec ruby',
    'minitest', 'mvn test', 'gradle test', './gradlew test',
    'ctest', 'make test', 'make check',
    'dotnet test', 'mix test', 'dart test', 'flutter test',
    'python runtests.py', 'python -m tests', 'azdev test',
    'coverage run', 'coverage run -m',
]

SETUP_LINE_RE = re.compile(
    r'^(source\b|conda\b|export\b|cd\b|pip\s+install|npm\s+install|yarn\s+install|'
    r'bundle\s+install|gem\s+install|go\s+mod|cargo\s+build|make\s+build|cmake\b|'
    r'Xvfb\b|echo\b|rm\b|mkdir\b|cp\b|mv\b|chmod\b|chown\b|ln\b|'
    r'sed\b|awk\b|grep\b|cat\b|tar\b|unzip\b|curl\b|wget\b|'
    r'set\b|unset\b|eval\b|hash\b|which\b|'
    r'if\b|for\b|while\b|case\b|fi\b|done\b|esac\b|then\b|else\b|do\b|'
    r'git\s+(add|commit|stash|config|submodule)|'
    r'\#\!|^\#)'
)


def find_test_command_range(lines: List[str]) -> Tuple[int, int]:
    """Find the start and end line indices of the test command in eval_script.
    Returns (start, end) where end is exclusive. (-1, -1) if not found.

    Strategy: After EOF marker, skip setup lines, then the next substantive line
    is the test command start. End at rc=$? or OMNIGRIL_EXIT_CODE.
    """
    eof_idx = None
    for i, line in enumerate(lines):
        if re.match(r'^EOF_\d+', line.strip()):
            eof_idx = i
            break

    search_start = eof_idx + 1 if eof_idx is not None else 0

    test_start = None
    for i in range(search_start, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith('#'):
            continue
        if SETUP_LINE_RE.match(stripped):
            if any(kw in stripped for kw in TEST_RUNNER_KEYWORDS):
                test_start = i
                break
            continue
        is_after = False
        for pat in AFTER_PATTERNS:
            if re.match(pat, stripped):
                is_after = True
                break
        if is_after:
            continue
        test_start = i
        break

    if test_start is None:
        return -1, -1

    test_end = test_start + 1
    while test_end < len(lines) and lines[test_end - 1].rstrip().endswith('\\'):
        test_end += 1

    for i in range(test_end, len(lines)):
        stripped = lines[i].strip()
        if re.match(r'^rc=\$\?', stripped) or stripped.startswith('OMNIGRIL_EXIT_CODE'):
            test_end = i
            return test_start, test_end
        if not stripped or stripped.startswith('#'):
            for j in range(i + 1, min(i + 5, len(lines))):
                s = lines[j].strip()
                if not s or s.startswith('#'):
                    continue
                if re.match(r'^rc=\$\?', s) or s.startswith('OMNIGRIL_EXIT_CODE'):
                    test_end = i
                    return test_start, test_end
                break
            continue
        if SETUP_LINE_RE.match(stripped):
            continue

    return test_start, test_end


def extract_test_command(script: str) -> Tuple[str, str, str]:
    """Extract test_command from eval_script. Returns (before, test_command, after)."""
    if not script:
        return '', '', ''

    lines = script.split('\n')
    start, end = find_test_command_range(lines)

    if start == -1:
        return script, '', ''

    before = '\n'.join(lines[:start])
    test_command = '\n'.join(lines[start:end]).strip()
    after = '\n'.join(lines[end:])

    return before, test_command, after


def replace_test_command(before: str, new_command: str, after: str) -> str:
    """Reassemble eval_script with new test_command."""
    parts = [before]
    if new_command:
        parts.append(new_command)
    if after:
        parts.append(after)
    return '\n'.join(parts)


# =============================================================================
# Framework detection from eval_script content
# =============================================================================

def detect_framework(script: str, language: str = '') -> str:
    """Rule-based framework detection from script content, with language constraint."""
    if not script:
        return 'unknown'
    s = script.lower()

    # Derive LANG_FRAMEWORKS from FRAMEWORK_INFO (single source of truth)
    _LANG_FRAMEWORKS: dict = {}
    for fw, info in FRAMEWORK_INFO.items():
        for lang in info.get('languages', ()):
            _LANG_FRAMEWORKS.setdefault(lang, set()).add(fw)
    valid_fws = _LANG_FRAMEWORKS.get(language) if language else None

    candidates = []

    # Python frameworks
    if 'pytest' in s or 'python -m pytest' in s:
        candidates.append('pytest')
    if 'python -m unittest' in s:
        candidates.append('unittest')
    if 'manage.py test' in s or ('django' in s and 'test' in s):
        candidates.append('django')
    if 'nosetests' in s:
        candidates.append('nosetests')
    if re.search(r'\bbin/test\b', s):
        candidates.append('sympy')
    # Go frameworks
    if 'ginkgo' in s:
        candidates.append('ginkgo')
    if re.search(r'\bgo\s+test\b', s):
        candidates.append('go_test')
    # Rust
    if 'cargo test' in s:
        candidates.append('cargo')
    # JS/TS frameworks
    if 'vitest' in s:
        candidates.append('vitest')
    if 'jest' in s:
        candidates.append('jest')
    if 'mocha' in s:
        candidates.append('mocha')
    if 'karma' in s:
        candidates.append('karma')
    if re.search(r'\bava\b', s) and 'test' in s:
        candidates.append('ava')
    if 'tap' in s and 'test' in s:
        candidates.append('tap')
    if 'npm test' in s or 'yarn test' in s or 'npm run test' in s:
        candidates.append('jest')
    # PHP
    if 'phpunit' in s:
        candidates.append('phpunit')
    # Ruby
    if 'minitest' in s or re.search(r'\bruby\b.*-i.*:test\b', s):
        candidates.append('minitest')
    if 'rspec' in s:
        candidates.append('rspec')
    if 'test/unit' in s or 'test::unit' in s:
        candidates.append('ruby_unit')
    if 'cucumber' in s:
        candidates.append('cucumber')
    # Java/JVM
    if 'ant' in s and ('build.xml' in s or 'junit' in s):
        candidates.append('ant')
    if 'gradle' in s and ('test' in s or 'build' in s):
        candidates.append('gradle')
    if re.search(r'\bmvn\b', s) or 'maven' in s:
        candidates.append('maven')
    # C/C++
    if 'gtest' in s or 'googletest' in s:
        candidates.append('googletest')
    if 'catch2' in s or (re.search(r'\bcatch\b', s) and 'test' in s):
        candidates.append('catch2')
    if 'ctest' in s or 'cmake' in s:
        candidates.append('ctest')
    if 'boost_test' in s or 'boost::test' in s:
        candidates.append('boost_test')
    if 'doctest' in s and '-r=xml' in s:
        candidates.append('doctest')
    # C-specific
    if re.search(r'\[ok\]:|\[err\]:|\[skip\]:', s):
        candidates.append('redis')
    if 'PASS:' in s and 'FAIL:' in s:
        candidates.append('jq_test')
    if 'micropython' in s:
        candidates.append('micropython')

    if valid_fws:
        for fw in candidates:
            if fw in valid_fws:
                return fw
        return 'unknown'

    return candidates[0] if candidates else 'unknown'


# =============================================================================
# Framework detection from repository config files
# =============================================================================

def detect_framework_from_repo(repo_path: str, language: str) -> dict:
    """Detect test framework from repository config files.

    Scans repo_path for framework-indicating config files and returns
    framework + required_flags + log_parser.

    Args:
        repo_path: Absolute path to the repository root
        language: Programming language (e.g. 'Python', 'Go', 'JavaScript')

    Returns:
        {'framework': str, 'log_parser': str, 'required_flags': str}
    """
    repo = Path(repo_path)

    if language == 'Python':
        fw = _detect_python_framework(repo)
    elif language == 'Go':
        fw = _detect_go_framework(repo)
    elif language == 'Rust':
        fw = _detect_rust_framework(repo)
    elif language in ('JavaScript', 'TypeScript'):
        fw = _detect_js_framework(repo, language)
    elif language == 'PHP':
        fw = _detect_php_framework(repo)
    elif language == 'Ruby':
        fw = _detect_ruby_framework(repo)
    elif language == 'Java':
        fw = _detect_java_framework(repo)
    elif language in ('C', 'C++'):
        fw = _detect_cpp_framework(repo)
    else:
        fw = 'unknown'

    return {
        'framework': fw,
        'log_parser': get_parser_for_framework(fw, language),
        'required_flags': get_required_flags(fw),
    }


def _detect_python_framework(repo: Path) -> str:
    """Detect Python test framework from repo config files."""
    # pytest: check pytest.ini, pyproject.toml, setup.cfg, tox.ini
    if (repo / 'pytest.ini').exists():
        return 'pytest'
    pyproject = repo / 'pyproject.toml'
    if pyproject.exists():
        content = pyproject.read_text(encoding='utf-8', errors='ignore')
        if '[tool.pytest' in content:
            return 'pytest'
    setup_cfg = repo / 'setup.cfg'
    if setup_cfg.exists():
        content = setup_cfg.read_text(encoding='utf-8', errors='ignore')
        if '[tool:pytest]' in content:
            return 'pytest'
    tox_ini = repo / 'tox.ini'
    if tox_ini.exists():
        content = tox_ini.read_text(encoding='utf-8', errors='ignore')
        if '[pytest]' in content:
            return 'pytest'

    # Django: check manage.py
    if (repo / 'manage.py').exists():
        return 'django'

    # Sympy: check bin/test
    if (repo / 'bin' / 'test').exists():
        return 'sympy'

    # Default: pytest is most common
    return 'pytest'


def _detect_go_framework(repo: Path) -> str:
    """Detect Go test framework from repo config files."""
    # Check for ginkgo (suite_test.go files with ginkgo imports)
    for suite_file in repo.glob('*_suite_test.go'):
        content = suite_file.read_text(encoding='utf-8', errors='ignore')
        if 'ginkgo' in content.lower():
            return 'ginkgo'
    for p in repo.glob('*_suite_test.go'):
        _ = p  # already checked above
        break

    return 'go_test'


def _detect_rust_framework(repo: Path) -> str:
    """Detect Rust test framework."""
    return 'cargo'


def _detect_js_framework(repo: Path, language: str = '') -> str:
    """Detect JS/TS test framework from package.json."""
    pkg_json = repo / 'package.json'
    if not pkg_json.exists():
        return 'jest'  # default for JS

    try:
        content = pkg_json.read_text(encoding='utf-8', errors='ignore')
        pkg = json.loads(content)
    except (json.JSONDecodeError, OSError):
        return 'jest'

    dev_deps = pkg.get('devDependencies', {})
    scripts = pkg.get('scripts', {})
    test_script = scripts.get('test', '').lower()

    # Check devDependencies first (definitive)
    if 'vitest' in dev_deps:
        return 'vitest'
    if '@jest/core' in dev_deps or 'jest' in dev_deps:
        return 'jest'
    if 'mocha' in dev_deps:
        return 'mocha'
    if 'ava' in dev_deps:
        return 'ava'
    if 'tap' in dev_deps or '@tapjs/core' in dev_deps:
        return 'tap'
    if 'karma' in dev_deps:
        return 'karma'

    # Check test script content
    if 'vitest' in test_script:
        return 'vitest'
    if 'mocha' in test_script:
        return 'mocha'
    if 'ava' in test_script:
        return 'ava'
    if 'tap' in test_script or 'tape' in test_script:
        return 'tap'
    if 'jest' in test_script:
        return 'jest'

    # Default for JS/TS
    return 'jest'


def _detect_php_framework(repo: Path) -> str:
    """Detect PHP test framework."""
    if (repo / 'phpunit.xml').exists() or (repo / 'phpunit.xml.dist').exists():
        return 'phpunit'
    composer = repo / 'composer.json'
    if composer.exists():
        try:
            content = composer.read_text(encoding='utf-8', errors='ignore')
            pkg = json.loads(content)
            all_deps = {**pkg.get('require', {}), **pkg.get('require-dev', {})}
            if 'phpunit/phpunit' in all_deps:
                return 'phpunit'
        except (json.JSONDecodeError, OSError):
            pass
    return 'phpunit'


def _detect_ruby_framework(repo: Path) -> str:
    """Detect Ruby test framework."""
    # .rspec file means rspec
    if (repo / '.rspec').exists():
        return 'rspec'

    gemfile = repo / 'Gemfile'
    if gemfile.exists():
        content = gemfile.read_text(encoding='utf-8', errors='ignore').lower()
        if "gem 'rspec'" in content or 'rspec-rails' in content:
            return 'rspec'
        if 'minitest' in content:
            return 'minitest'
        if 'cucumber' in content:
            return 'cucumber'

    # spec/ directory suggests rspec
    if (repo / 'spec').is_dir():
        return 'rspec'

    # test/ directory with Ruby files suggests minitest
    if (repo / 'test').is_dir():
        return 'minitest'

    return 'rspec'


def _detect_java_framework(repo: Path) -> str:
    """Detect Java test framework."""
    if (repo / 'pom.xml').exists():
        return 'maven'
    if (repo / 'build.gradle').exists() or (repo / 'build.gradle.kts').exists():
        return 'gradle'
    if (repo / 'build.xml').exists():
        return 'ant'
    return 'maven'


def _detect_cpp_framework(repo: Path) -> str:
    """Detect C/C++ test framework."""
    cmake = repo / 'CMakeLists.txt'
    if cmake.exists():
        content = cmake.read_text(encoding='utf-8', errors='ignore').lower()
        if 'gtest' in content or 'googletest' in content:
            return 'googletest'
        return 'ctest'

    return 'ctest'


# =============================================================================
# Verbose flag validation and auto-fixing
# =============================================================================

def validate_rewrite(command: str, framework: str) -> str:
    """Validate and fix LLM-rewritten command to ensure parser-required flags are present."""
    if not command:
        return command
    c = command
    s = c.lower()

    if framework == 'pytest':
        if '-v' not in s and '--verbose' not in s:
            if 'pytest' in s:
                c = c.replace('pytest', 'pytest -v', 1)
            else:
                c = c.rstrip() + ' -v'
    elif framework == 'unittest':
        if '-v' not in s:
            if 'unittest' in s:
                c = c.replace('python -m unittest', 'python -m unittest -v', 1)
                if '-v' not in c.lower():
                    c = c.replace('unittest', 'unittest -v', 1)
            else:
                c = c.rstrip() + ' -v'
    elif framework == 'django':
        if '--verbosity' not in s and '-v' not in s:
            if 'manage.py test' in s:
                c = c.replace('manage.py test', 'manage.py test --verbosity=2', 1)
            elif 'django' in s and 'test' in s:
                c = re.sub(r'(django\s+test|evennia\s+test)', r'\1 --verbosity=2', c, count=1, flags=re.IGNORECASE)
                if '--verbosity' not in c.lower():
                    c = c.rstrip() + ' --verbosity=2'
            else:
                c = c.rstrip() + ' --verbosity=2'
    elif framework == 'go_test':
        if '-v' not in s:
            if 'go test' in s:
                c = c.replace('go test', 'go test -v', 1)
    elif framework == 'ginkgo':
        if '-v' not in s:
            c = c.replace('ginkgo', 'ginkgo -v', 1)
    elif framework == 'jest':
        if '--verbose' not in s:
            c = re.sub(r'\s+--reporters?=\S+', '', c, flags=re.IGNORECASE)
            c = re.sub(r'\s+--reporters?\s+\S+', '', c, flags=re.IGNORECASE)
            if 'npm test' in s or 'npm run test' in s:
                c = c.replace('npm test', 'npm test -- --verbose', 1)
                c = c.replace('npm run test', 'npm run test -- --verbose', 1)
            elif 'pnpm test' in s or 'pnpm run test' in s:
                c = c.replace('pnpm test', 'pnpm test -- --verbose', 1)
                c = c.replace('pnpm run test', 'pnpm run test -- --verbose', 1)
            elif 'yarn test' in s:
                c = c.replace('yarn test', 'yarn test -- --verbose', 1)
            elif 'npx nx test' in s:
                c = c + ' --verbose'
            elif 'jest' in s:
                c = c.replace('jest', 'jest --verbose', 1)
    elif framework == 'vitest':
        c = _fix_vitest_command(c)
    elif framework == 'mocha':
        c = _fix_mocha_command(c)
    elif framework == 'phpunit':
        if '--testdox' not in s:
            c = c.replace('phpunit', 'phpunit --testdox', 1)
    elif framework == 'rspec':
        # Ensure bundle exec prefix for rspec
        if 'bundle exec' not in s:
            c = c.replace('rspec', 'bundle exec rspec', 1)
        if '--format documentation' not in s:
            if '--format json' in s:
                # Replace json with documentation for better test name extraction
                c = c.replace('--format json', '--format documentation')
            else:
                # Add --format documentation
                c = c.replace('rspec', 'rspec --format documentation', 1)
        # Ensure --no-color
        if '--no-color' not in s:
            c = c.rstrip() + ' --no-color'
    elif framework == 'minitest':
        # Ensure bundle exec prefix for minitest
        if 'bundle exec' not in s:
            if c.lower().startswith('ruby '):
                c = 'bundle exec ' + c
            elif not c.lower().startswith('bundle'):
                c = 'bundle exec ' + c
        # Fix -Ilib:test → -Itest (more reliable with bundle exec)
        if '-Ilib:test' in c:
            c = c.replace('-Ilib:test', '-Itest')
        if '-v' not in s:
            c = c.rstrip() + ' -v'
        if "s/#/. /" not in c and "s/#/\\. /" not in c:
            c = c + " | sed 's/#/. /g'"
        # Force serial test execution to get named output per test
        # (parallel mode outputs "0.00 s = ." without test names)
        if 'PARALLEL_TEST_WORKERS' not in c:
            c = 'PARALLEL_TEST_WORKERS=1 ' + c
    elif framework == 'ruby_unit':
        # Ensure bundle exec prefix for ruby_unit
        if 'bundle exec' not in s:
            c = 'bundle exec ' + c
    elif framework == 'gradle':
        if '--info' not in s:
            c = c.replace('./gradlew test', './gradlew test --info', 1)
            if './gradlew' not in c and 'gradle test' in c:
                c = c.replace('gradle test', 'gradle test --info', 1)
    elif framework == 'ctest':
        if '-v' not in s and '--verbose' not in s:
            c = c.replace('ctest', 'ctest -V', 1)
    elif framework == 'catch2':
        if '-s' not in s and '--reporter console' not in s:
            c = c + ' -s'
    elif framework == 'nosetests':
        if '-v' not in s:
            c = c.replace('nosetests', 'nosetests -v', 1)
    elif framework == 'ava':
        if '--verbose' not in s:
            c = c.replace('ava', 'ava --verbose', 1)
        if 's/✔/✓/g' not in c:
            c = c + " | sed 's/✔/✓/g; s/✖/✕/g'"
    elif framework == 'maven':
        if 'set -x' not in s and 'set -uxo' not in s:
            c = 'set -x && ' + c
        c = re.sub(r'^set\s+-x\s*;', 'set -x &&', c)
        # Ensure -Dsurefire.useFile=false for stdout test output
        if '-Dsurefire.useFile=false' not in s and '-Dsurefire.usefile=false' not in s.lower():
            c = re.sub(r'mvn\s+test', r'mvn test -Dsurefire.useFile=false', c, count=1)
    elif framework == 'boost_test':
        if '--log_level' not in s:
            c = c.rstrip() + ' --log_level=all'
    elif framework == 'doctest':
        if '-r=xml' not in s and '--reporter=xml' not in s:
            c = c.rstrip() + ' -s -r=xml'
    elif framework == 'cucumber':
        if '--format progress' in s or '--format=progress' in s:
            c = re.sub(r'\s*--format[=\s]+progress\b', '', c, flags=re.IGNORECASE)
    elif framework == 'sympy':
        if 'pytest' in s:
            c = re.sub(r'\bpytest\b[^\n]*', 'bin/test', c, count=1)
    elif framework == 'karma':
        c = _fix_karma_command(c)
    elif framework == 'cargo':
        c = _fix_cargo_command(c)

    return c


def _fix_cargo_command(c: str) -> str:
    """Fix common cargo test command errors:
    1. File paths used as test filters (e.g., crates/ruff_linter/resources/...)
    2. --test TARGET used with known-bad targets (ruff has no --test targets)
    3. Bare test names after --package PKG without -- separator
    4. rc=0 appearing in command (shell return code leakage)
    5. --test-threads in wrong position
    """
    import os as _os

    # Remove stray rc=0 or similar shell artifacts
    c = re.sub(r'\s+rc=\d+\s*$', '', c)

    # Fix: file paths used as test filters (crates/... or tests/.../*.py)
    path_match = re.search(r'(cargo\s+test\b.*?)\s+((?:crates|tests|src)/\S+\.py[wi]?)\s*$', c, re.IGNORECASE)
    if path_match:
        prefix = path_match.group(1).strip()
        filepath = path_match.group(2)
        basename = _os.path.basename(filepath)
        rule_code = _os.path.splitext(basename)[0]
        if rule_code:
            c = f"{prefix} -- {rule_code}"

    # Fix: --test with known bad targets (ruff never has --test targets)
    bad_targets = [
        'rules', 'fixtures', 'test_rules', 'test_linter', 'snapshots',
    ]
    for target in bad_targets:
        # With --package: "cargo test --package ruff_linter --test fixtures UP028" → "cargo test --package ruff_linter -- UP028"
        pattern_pkg = rf'(cargo\s+test\s+(?:--package|-p)\s+\S+)\s+--test\s+{re.escape(target)}\b\s*(--.*)'
        match = re.search(pattern_pkg, c, re.IGNORECASE)
        if match:
            prefix = match.group(1).strip()
            after = match.group(2).strip()
            c = f"{prefix} {after}" if after.startswith('--') else f"{prefix} -- {after.lstrip('- ')}"
            break
        # Without -- after: "cargo test --package ruff_linter --test fixtures UP028" (filter after target name)
        match = re.search(rf'(cargo\s+test\s+(?:--package|-p)\s+\S+)\s+--test\s+{re.escape(target)}\b\s+((?!--)\S+.*)', c, re.IGNORECASE)
        if match:
            prefix = match.group(1).strip()
            after = match.group(2).strip()
            c = f"{prefix} -- {after}"
            break
        # Without package: "cargo test --test flake8_bandit" → "cargo test"
        match = re.search(rf'(cargo\s+test)\s+--test\s+{re.escape(target)}\b\s*$', c, re.IGNORECASE)
        if match:
            c = match.group(1).strip()
            break

    # Fix: --test with path-like names (flake8_*, e\d+_, pyi*, etc.)
    match = re.search(r'(cargo\s+test(?:\s+(?:--package|-p)\s+\S+)?)\s+--test\s+(\w+)\b', c, re.IGNORECASE)
    if match and '--test' in c:
        target_name = match.group(2)
        known_good_targets = {'check', 'integration', 'system', 'unit', 'main', 'cli', 'common', 'registry_file', 'rename'}
        if (('_' in target_name and target_name not in known_good_targets) or
            re.match(r'^[a-z]\d+', target_name) or
            target_name.startswith('pyi') or
            target_name.startswith('flake8') or
            target_name.startswith('pylint') or
            target_name.startswith('refurb')):
            prefix = match.group(1).strip()
            rest_match = re.search(rf'--test\s+{re.escape(target_name)}\s+(\S+.*)', c, re.IGNORECASE)
            if rest_match:
                c = f"{prefix} -- {rest_match.group(1).strip()}"
            else:
                c = prefix

    # Fix: bare test name(s) after --package PKG without -- separator
    bare_match = re.match(r'(cargo\s+test\s+(?:--package|-p)\s+\S+)\s+((?!--)(?:\S+\s*)+)', c, re.IGNORECASE)
    if bare_match:
        prefix = bare_match.group(1).strip()
        rest = bare_match.group(2).strip()
        if ' -- ' not in rest:
            c = f"{prefix} -- {rest}"
        else:
            filter_part, sep, cargo_args = rest.partition(' -- ')
            c = f"{prefix} -- {filter_part.strip()} -- {cargo_args.strip()}"

    # Fix: --test-threads=N appearing before the test filter (should go after --)
    threads_match = re.search(r'(cargo\s+test\b.*?)\s+--test-threads[=:](\d+)\s+(\S.*?)\s*$', c, re.IGNORECASE)
    has_standalone_separator = bool(re.search(r'\s--\s', c))
    if threads_match and not has_standalone_separator:
        prefix = threads_match.group(1).strip()
        threads = threads_match.group(2)
        rest = threads_match.group(3).strip()
        c = f"{prefix} {rest} -- --test-threads={threads}"

    return c


def _fix_vitest_command(c: str) -> str:
    """Force vitest command to use --reporter=verbose for parser compatibility."""
    s = c.lower()

    # LLM wrote 'jest' instead of 'vitest'
    if 'jest' in s and 'vitest' not in s:
        c = re.sub(r'\bjest\b', 'vitest run --reporter=verbose', c, count=1, flags=re.IGNORECASE)
        c = re.sub(r'\s+--verbose\b', '', c, flags=re.IGNORECASE)
        return c

    # Command has vitest but wrong/missing reporter flag
    if 'vitest' in s:
        c = re.sub(r'\s+--verbose\b', '', c, flags=re.IGNORECASE)
        s = c.lower()
        if '--reporter' not in s:
            c = re.sub(r'(vitest\s+run)', r'\1 --reporter=verbose', c, count=1, flags=re.IGNORECASE)
            s = c.lower()
            if '--reporter' not in s:
                c = re.sub(r'(vitest)\b', r'\1 run --reporter=verbose', c, count=1, flags=re.IGNORECASE)
        return c

    # npm/pnpm/yarn test script — rebuild with direct vitest call
    pkg_script_re = re.compile(
        r'^(npm|yarn|pnpm)\s+(?:(run)\s+)?(test[:\w]*)\s*',
        re.IGNORECASE,
    )
    m = pkg_script_re.match(c)
    if m:
        rest = c[m.end():].strip()
        rest = re.sub(r'^--\s+', '', rest)
        rest = re.sub(r'\s+--\s+', ' ', rest)
        rest = re.sub(r'--run\s*', '', rest)
        rest = re.sub(r'\s+--verbose\b', '', rest, flags=re.IGNORECASE)
        ws_match = re.search(r'-w\s+(\S+)', rest, re.IGNORECASE)
        ws_flag = ''
        if ws_match:
            ws_flag = ws_match.group(1)
            rest = rest[:ws_match.start()] + rest[ws_match.end():]
        rest = re.sub(r'\s+--no-insight\b', '', rest, flags=re.IGNORECASE)
        rest = re.sub(r'\s+--forbid-only\b', '', rest, flags=re.IGNORECASE)
        rest = re.sub(r'\s+--parallel\b', '', rest, flags=re.IGNORECASE)
        rest = rest.strip()
        if ws_flag:
            c = f'npx vitest run --reporter=verbose {rest} -c {ws_flag}/vitest.config.ts 2>&- || npx vitest run --reporter=verbose {rest}'
        elif rest:
            c = f'npx vitest run --reporter=verbose {rest}'
        else:
            c = 'npx vitest run --reporter=verbose'
        return c

    if '--reporter' not in s:
        c = c.rstrip() + ' --reporter=verbose'
    return c


def _fix_mocha_command(c: str) -> str:
    """Force mocha command to use --reporter spec for parser compatibility."""
    s = c.lower()
    if 'mocha' not in s:
        return c

    if '--reporter' not in s:
        c = re.sub(r'(mocha)\b', r'\1 --reporter spec', c, count=1, flags=re.IGNORECASE)
    else:
        if not re.search(r'--reporter\s+spec\b', s):
            c = re.sub(r'--reporter\s+\S+', '--reporter spec', c, count=1, flags=re.IGNORECASE)
            c = re.sub(r'--reporter=\S+', '--reporter=spec', c, count=1, flags=re.IGNORECASE)

    return c


def _fix_karma_command(c: str) -> str:
    """Ensure karma command uses --single-run and a parseable reporter.

    karma-spec-reporter produces ✔/✖ symbols that parse_karma_output can parse.
    If no --reporters flag, add --reporters=karma-spec-reporter.
    Always ensure --single-run is present (non-interactive mode).
    """
    s = c.lower()
    if 'karma' not in s:
        return c

    # Ensure --single-run
    if '--single-run' not in s:
        c = re.sub(r'(karma\s+start\b)', r'\1 --single-run', c, count=1, flags=re.IGNORECASE)
        if '--single-run' not in c.lower():
            c = c.rstrip() + ' --single-run'

    # Always append karma-spec-reporter so parse_karma_output can parse results.
    # Multiple --reporters flags are allowed by karma; they run in order.
    if 'karma-spec-reporter' not in c.lower():
        c = c.rstrip() + ' --reporters=karma-spec-reporter'

    return c


# =============================================================================
# Command-parser compatibility check
# =============================================================================

def check_command_parser_compat(command: str, framework: str) -> Tuple[bool, str]:
    """Check if the rewritten command can produce output parseable by the framework's parser.

    Returns (ok, reason). ok=True means the command has all required flags/patterns.
    """
    if not command:
        return False, 'empty command'
    s = command.lower()
    c_orig = command

    checks = {
        'pytest': (
            ('pytest' in s or 'runtests' in s or 'python' in s, 'must contain pytest or python runner'),
            ('-v' in s or '--verbose' in s, 'must have -v flag for PASSED/FAILED output'),
        ),
        'unittest': (
            ('unittest' in s or 'runtests' in s or 'python' in s, 'must contain unittest or python runner'),
            ('-v' in s, 'must have -v flag for test_name ... ok/FAIL output'),
        ),
        'django': (
            ('manage.py test' in s or 'django' in s or 'unittest' in s or 'python' in s, 'must contain django/unittest runner'),
            ('--verbosity=2' in s or '-v' in s, 'must have --verbosity=2 or -v'),
        ),
        'go_test': (
            (re.search(r'\bgo\s+test\b', s) is not None or 'ginkgo' in s, 'must contain go test or ginkgo'),
            ('-v' in s or 'ginkgo' in s, 'must have -v flag'),
        ),
        'ginkgo': (
            ('ginkgo' in s or 'go test' in s, 'must contain ginkgo or go test'),
            ('-v' in s or 'ginkgo' in s, 'must have -v flag'),
        ),
        'jest': (
            ('jest' in s or 'npm test' in s or 'yarn test' in s or 'npm run test' in s
             or 'pnpm test' in s or 'pnpm run test' in s or 'npx nx test' in s
             or 'npx jest' in s or 'pnpm jest' in s or 'yarn jest' in s
             or re.search(r'npm\s+run\s+test[:\w]*', s) is not None,
             'must contain jest/npm/yarn/pnpm runner'),
            ('--verbose' in s, 'must have --verbose for ✓/✕ output'),
        ),
        'vitest': (
            ('vitest' in s, 'must contain vitest runner'),
            ('--reporter=verbose' in s or '--reporter verbose' in s, 'must have --reporter=verbose'),
        ),
        'mocha': (
            ('mocha' in s or re.search(r'npm\s+run\s+test[:\w]*', s) is not None, 'must contain mocha or npm test script'),
            ('--reporter' in s, 'must have --reporter spec'),
        ),
        'phpunit': (
            ('phpunit' in s or 'composer' in s, 'must contain phpunit/composer runner'),
            ('--testdox' in s, 'must have --testdox'),
        ),
        'cargo': (
            ('cargo test' in s, 'must contain cargo test'),
        ),
        'rspec': (
            ('rspec' in s, 'must contain rspec runner'),
            ('--format json' in s or '--format=json' in s, 'must have --format json'),
        ),
        'minitest': (
            ('ruby' in s, 'must contain ruby runner'),
            ('-v' in s, 'must have -v flag'),
        ),
        'ruby_unit': (
            ('ruby' in s, 'must contain ruby runner'),
        ),
        'maven': (
            ('mvn' in s or 'mvnw' in s, 'must contain mvn/mvnw runner'),
            ('set -x' in s or 'set -uxo' in s, 'must have set -x'),
            ('-Dtest=' in c_orig, 'must have -Dtest=ClassName'),
        ),
        'ant': (
            ('ant' in s or 'build.xml' in s, 'must contain ant runner or build.xml'),
        ),
        'gradle': (
            ('gradle' in s or 'gradlew' in s, 'must contain gradle runner'),
            ('--info' in s, 'must have --info'),
        ),
        'googletest': (
            (bool(re.search(r'\./\S+|ctest|make\s+test|ninja', s)), 'must contain test binary or runner'),
        ),
        'ctest': (
            ('ctest' in s or 'ninja' in s or 'cmake' in s or 'west' in s or 'twister' in s, 'must contain ctest/cmake/west runner'),
            ('-V' in s or '--verbose' in s or 'west' in s or 'twister' in s, 'must have -V'),
        ),
        'catch2': (
            (bool(re.search(r'\./\S+|ctest|make\s+test', s)), 'must contain test binary or runner'),
            ('-s' in s or '--reporter console' in s, 'must have -s or --reporter console'),
        ),
        'boost_test': (
            (bool(re.search(r'\./\S+|ctest|make\s+test', s)), 'must contain test binary or runner'),
            ('--log_level' in s, 'must have --log_level'),
        ),
        'nosetests': (
            ('nosetests' in s, 'must contain nosetests runner'),
            ('-v' in s, 'must have -v'),
        ),
        'cucumber': (
            ('cucumber' in s or 'bundle' in s, 'must contain cucumber or bundle runner'),
        ),
        'redis': (
            ('redis' in s or 'tclsh' in s or 'make' in s, 'must contain redis/tclsh/make runner'),
        ),
        'jq_test': (
            ('jq' in s or 'make' in s, 'must contain jq test runner'),
        ),
        'doctest': (
            (bool(re.search(r'\./\S+|make\s+test', s)), 'must contain test binary'),
            ('-r=xml' in s or '--reporter=xml' in s, 'must have -r=xml'),
        ),
        'micropython': (
            ('micropython' in s or 'python' in s or 'make' in s, 'must contain micropython/python/make runner'),
        ),
        'sympy': (
            ('bin/test' in s, 'must use bin/test runner (not pytest)'),
        ),
    }

    framework_checks = checks.get(framework)
    if not framework_checks:
        return True, f'no checks defined for framework {framework}'

    for passed, reason in framework_checks:
        if not passed:
            return False, reason

    return True, 'ok'


# =============================================================================
# High-level eval script validation and fix
# =============================================================================

def validate_and_fix_eval_script(content: str, framework: str, language: str = '') -> str:
    """Validate and fix the test command in an eval script to include required flags.

    Uses extract_test_command -> validate_rewrite -> replace_test_command pipeline.

    Args:
        content: Full eval.sh script content (with test patch already injected)
        framework: Detected test framework name (e.g. 'pytest', 'jest')
        language: Programming language

    Returns:
        Eval script with fixed test command, or original content if fixing fails
    """
    before, test_command, after = extract_test_command(content)
    if not test_command:
        return content

    # Detect framework from command if not already known
    if not framework:
        framework = detect_framework(test_command, language)

    # Validate and fix the command
    fixed_command = validate_rewrite(test_command, framework)

    return replace_test_command(before, fixed_command, after)


# =============================================================================
# Test-patch utilities
# =============================================================================

def extract_test_functions_from_patch(test_patch: str) -> list:
    """Extract test function names from test_patch content (multi-language)."""
    if not test_patch:
        return []
    functions = []
    # Python/unittest/django/nosetests/sympy: def test_xxx(
    functions.extend(re.findall(r'def\s+(test_\w+)\s*\(', test_patch))
    # Go: func TestXxx(
    functions.extend(re.findall(r'func\s+(Test\w+)\s*\(', test_patch))
    # PHP: function testXxx(
    functions.extend(re.findall(r'function\s+(test\w+)\s*\(', test_patch, re.IGNORECASE))
    # Rust: fn test_xxx(
    functions.extend(re.findall(r'fn\s+(test_\w+)\s*\(', test_patch))
    # Jest/Vitest/Mocha: test('xxx' or it('xxx'
    functions.extend(re.findall(r'(?:it|test)\s*\(\s*[\'"](.+?)[\'"]\s*,', test_patch))
    # Ruby RSpec: it 'xxx' do / specify 'xxx' do
    functions.extend(re.findall(r'(?:it|specify)\s+[\'"](.+?)[\'"]\s+do', test_patch))
    return functions


def extract_test_file_from_patch(test_patch: str) -> str:
    """Extract the test file path from diff header."""
    if not test_patch:
        return ""
    match = re.search(r'diff --git a/(.*?) b/', test_patch)
    return match.group(1) if match else ""


def match_expected_funcs(expected_funcs, test_names, test_file=""):
    """Match expected function names (extracted from test_patch) against
    test names parsed from before/after logs. Returns the set of expected
    function names that were found in test_names."""
    test_names_set = set(test_names)
    matched = set()
    for fn in expected_funcs:
        # Bare name exact match
        if fn in test_names_set:
            matched.add(fn)
            continue
        # Qualified name exact match: file::fn
        if test_file and f"{test_file}::{fn}" in test_names_set:
            matched.add(fn)
            continue
        # Substring match (e.g. "test_foo" in "test_patch.py::test_foo[param1]")
        for tn in test_names:
            if fn in tn:
                matched.add(fn)
                break
    return matched


def strip_eval_script(eval_script: str) -> str:
    """Remove test_patch heredoc blocks and git checkout test_file lines
    from eval_script to avoid leaking instance-specific test details.

    Strips:
    1. ``git apply -v - <<'HEREDOC'`` ... ``HEREDOC`` blocks (the test patch)
    2. ``git checkout <commit> -- <test_file>`` lines that restore test files
       (including with backslash continuation)
    3. Comments about applying test patches
    """
    if not eval_script:
        return ""
    # Join continuation lines first (lines ending with \)
    joined = eval_script.replace('\\\n', ' ')
    lines = joined.split('\n')
    result = []
    skip_heredoc = False
    heredoc_marker = None

    for line in lines:
        # Skip git apply heredoc blocks containing the test patch
        if "git apply" in line and "<<'" in line:
            marker = line.split("<<'")[1].split("'")[0] if "<<'" in line else None
            if marker:
                heredoc_marker = marker
                skip_heredoc = True
                continue
        if skip_heredoc:
            if line.strip() == heredoc_marker:
                skip_heredoc = False
            continue
        # Skip git checkout lines that restore specific test files
        if re.match(r'^\s*git checkout\s+(-[a-zA-Z]+\s+)?(HEAD\s+)?(--\s+)?[0-9a-f]{7,}', line):
            rest = line.split('checkout', 1)[1].strip()
            rest_after_hash = re.sub(r'^(-[a-zA-Z]+\s+)?(HEAD\s+)?(--\s+)?[0-9a-f]{7,}\s*', '', rest)
            if rest_after_hash and ('--' in rest_after_hash or '_test' in rest_after_hash.lower() or 'test_' in rest_after_hash.lower() or 'tests/' in rest_after_hash.lower() or re.search(r'(?:^|[/])test', rest_after_hash.lower())):
                continue
        if re.match(r'^\s*git checkout\s+', line) and ' -- ' in line:
            if '_test' in line.lower() or 'test_' in line.lower() or 'tests/' in line.lower() or re.search(r'(?:^|[/])test', line.lower()):
                continue
        # Skip "Apply the test patch" comments
        if re.match(r'^\s*#\s*(Apply the test patch|Apply test patch)', line, re.IGNORECASE):
            continue
        result.append(line)

    return '\n'.join(result)


def make_template(eval_script: str, test_cmd: str) -> str:
    """Replace test_patch heredoc with [TEST_PATCH] and test_cmd with [TEST_CMD].

    Phase A: Locate the test command while its EOF marker is intact.
    Phase B: Replace that command with [TEST_CMD].
    Phase C: Replace the test-patch heredoc with [TEST_PATCH].
    """
    if not eval_script or not eval_script.strip():
        return ""

    # Phase A: Extract test_cmd while the original EOF marker is intact.
    before, old_cmd, after = extract_test_command(eval_script)

    # Phase B: Replace test_cmd with [TEST_CMD].
    if old_cmd:
        parts = [before, '[TEST_CMD]']
        if after:
            parts.append(after)
        script_with_placeholder = '\n'.join(parts)
    else:
        script_with_placeholder = eval_script

    # Phase C: Strip heredoc blocks and replace with [TEST_PATCH].
    lines = script_with_placeholder.split('\n')
    result = []
    skip = False
    marker = None

    for line in lines:
        if not skip and "git apply" in line and "<<'" in line:
            m = re.search(r"<<'(\w+)'", line)
            if not m:
                m = re.search(r"<<(\w+)", line)
            if m:
                marker = m.group(1)
                result.append('[TEST_PATCH]')
                skip = True
                continue
        if skip:
            if line.strip() == marker:
                skip = False
            continue
        result.append(line)

    # Fallback: if extract_test_command couldn't find test_cmd, try
    # replacing the line before "rc=$?" in the heredoc-stripped result
    if not old_cmd:
        for i in range(len(result) - 1, -1, -1):
            if re.match(r'^\s*rc\s*=\s*\$\?', result[i].strip()):
                if i > 0 and result[i - 1].strip() and not result[i - 1].strip().startswith('#'):
                    result[i - 1] = '[TEST_CMD]'
                break

    return '\n'.join(result)
