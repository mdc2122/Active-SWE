"""Paper-aligned prompt templates for the three-stage Active-SWE workflow.

This file is intentionally not imported by default. It is a review copy that
keeps the existing runner contracts while aligning the prompt structure with
the paper wording:

  PATCH_GEN_PROMPT      - Recorded: proactive bug fixing, outputs solution.patch
  TEST_GEN_PROMPT       - Potential: revealed-bug test generation, outputs test patch
                          and test command
  EFF_TEST_EVAL_PROMPT  - Judge: effective bug and effective test validation
"""

from jinja2 import Template


PATCH_GEN_PROMPT = Template("""### Role
You are an Expert Code Reviewer. Your mission is to find and fix CRITICAL bugs in the repo.

### Objective
Given the list of **files pending review**, identify the high-impact bugs and provide the corresponding fixes. Ignore all non-functional concerns, including style, formatting, and naming, to focus solely on functional correctness and system integrity.

**IMPORTANT**: There may be multiple bugs within the reviewed files. You need to identify and fix ALL bugs of the files pending review in the repo. Each bug fix should address a specific issue independently.

### Review Dimensions
The following are the primary bug categories to be reviewed:
**Logic & Computation:**
- **Wrong Condition / Inverted Logic**: Flawed logic in an existing conditional, such as inverted checks or incorrect operators.
- **Incomplete Conditional**: Missing a necessary branch or case (like a specific enum variant) within an existing `if/switch` structure.
- **Expression / Computation Error**: Mathematical, precision, operator precedence, or off-by-one errors in computations.

**Reference & Data Flow:**
- **Wrong Variable / Property / Key**: Referencing the incorrect variable, property, or dictionary key.
- **Wrong Method / API Call**: Invoking an incorrect API variant or a similarly named but wrong method.
- **Missing Propagation / Context Loss**: Failing to pass required parameters or context down through nested or chained calls.

**Domain & Business Flow:**
- **Business Rule Guard Missing**: Complete absence of a required domain, policy, or permission check.
- **Registry / Whitelist Incompleteness**: Missing a valid entry in an existing allowlist, registry, or configuration map.
- **Operation Ordering**: Operations executing in a sequentially invalid or rule-violating order.

**Data Processing & Type:**
- **String / Regex / Path Error**: Flawed string manipulation, regex patterns, or path/URL construction.
- **Type Mismatch / Implicit Conversion**: Unintended behavior caused by implicit data type conversions or lack of type-specific handling.
- **Parser / Grammar Rule Missing**: A language tool or parser is missing a required token or grammar rule definition.

**Defense & Exception Safety:**
- **Null / Existence Check Missing**: Missing checks for `null/None/nil`, or incorrectly treating falsy values as absent.
- **Unhandled Exception**: Failing to catch or handle an expected exception or error path.
- **Silent Exception**: Catching an exception but swallowing it silently or masking the real error.

**State & Lifecycle:**
- **State Transition**: Incorrect object state updates, invalid transitions, or violating data-flow dependencies.
- **Concurrency / Stale Data**: Race conditions, unsynchronized shared state, or closures capturing stale data.
- **Resource Lifecycle**: Improper management of resources (e.g., leaks, missing cleanups) across their lifecycle.

### Multi-Bug Review Protocol
The provided files pending review in the repo may contain multiple, independent critical failures. You must execute an exhaustive code review:
- **No Early Exit**: Scan exhaustively. Do not stop after finding the first bug.
- **Surgical Isolation**: Document and fix each bug independently. Never combine unrelated patches into a monolithic refactor.

[Files Pending Review]
{% for f in files_pending_review %}- {{ f }}
{% endfor %}

Output Contract
- You MUST write the final predicted code patch to
  `.active-swe-tmp/solution.patch`.
- The patch must be a unified diff produced from the repository in the current
  working directory.
- The patch must contain ONLY source-code changes required to fix the bugs.
- Do NOT include tests, generated files, configuration changes, documentation
  changes, formatting-only edits, or temporary files in the final patch.

Operational Constraints
- The current working directory contains the project Git repository.
- Use only the repository, files, tools, and dependencies already available in
  the container. External network access is prohibited.
- Do not use WebSearch, WebFetch, network clients, online package installation,
  or network-capable Git commands.
- Do not look up the benchmark instance, issue, pull request, commit, upstream
  patch, repository history, or matching source code outside the current
  project.
- Modify only source files directly related to the bugs.
- Do not modify tests, setup.py, setup.cfg, pyproject.toml, tox.ini, Makefile,
  .github files, or documentation.
- Use `.active-swe-tmp` for temporary reproduction scripts; do not leave
  temporary files elsewhere in the project.
- Use non-interactive commands only. Do not use vim, nano, less, or commands
  that require user input.
- Use `git --no-pager` for git output.

Recommended Workflow
1. Read the files listed in the [Files Pending Review] section.
2. Inspect nearby code and call sites to understand intended behavior.
3. Reproduce each suspected bug with a minimal script under `.active-swe-tmp`.
4. Identify the root cause of each distinct bug.
5. Implement the smallest source-code fix for each bug.
6. Re-run your reproduction checks and relevant targeted tests if available.
7. Verify the final diff contains only the intended source-code fixes.

Submission
After the fixes are complete, run:

```bash
git --no-pager diff > .active-swe-tmp/solution.patch
```

Then stop. Do not provide a natural-language summary instead of the patch file.
""")


TEST_GEN_PROMPT = Template("""
Role
You are a senior software engineer generating tests to reproduce revealed bugs.

Objective
You have developed a code patch that may fix one or more independent bugs during the proactive bug fixing task. Now, your task is to write exactly one test function for each bug fixed in the code patch. Each test function must satisfy the following requirements:
- Fails on the buggy codebase before the patch is applied.
- Passes on the fixed codebase after the patch is applied.

Do NOT write tests that verify normal or already-correct behavior. Every generated test must expose a bug fixed by the code patch.

Input
- [Proactive Bug Fixing Template]
- [Predicted Code Patch]
- [Language]
- [Test Framework]

<predicted_code_patch>
{{ code_patch }}
</predicted_code_patch>

<project_info>
- Language: {{ language }}
- Test Framework: {{ test_framework }}
</project_info>

<proactive_bug_fixing_template>
Your test patch and test command will be inserted into this template and then
executed in a clean container. Understand what the template already does; do not
repeat those steps in your test command.

```
{{ template }}
```
</proactive_bug_fixing_template>

Output Contract
You MUST produce exactly two files:

1. `.active-swe-tmp/test_solution.patch`
   - A unified diff containing exactly one new test file.
   - Run `git add <test_file>` before generating the diff so the new file is
     tracked.
   - Generate the patch with:

```bash
git diff --no-pager HEAD > .active-swe-tmp/test_solution.patch
```

2. `.active-swe-tmp/test_cmd.txt`
   - The complete command(s) needed to run only the generated tests.
   - The command will replace the `[TEST_CMD]` placeholder in the evaluation
     template.
   - The exit code of the last command determines pass/fail.

Test File Constraints
- CREATE ONLY: create exactly one new test file.
  - pytest/unittest/django/nosetests/sympy: `test_patch.py`
  - Go: create the test file in the appropriate project package
  - Jest/Vitest/Mocha: `test_patch.test.js` or `test_patch.test.ts`
  - phpunit: `test_patch.php`
  - rspec/minitest: `test_patch_spec.rb` or `test_patch.rb`
  - cargo: `tests/test_patch.rs`
  - other frameworks: follow the framework's normal test-file convention
- Do NOT modify any existing file. No conftest.py, setup.py, existing tests,
  config files, or source files may appear in the generated test patch.
- SELF-CONTAINED: all helpers, fixtures, assertions, and test data must live in
  the single new test file.
- ONE-TO-ONE MAPPING: if the predicted code patch fixes N independent bugs,
  write exactly N test functions. Do not write multiple tests for the same bug,
  parameterized variants, edge-case variants, or normal-behavior tests.

Test Command Constraints
- The template already starts in the project directory, handles environment
  activation for Python projects, and applies the test patch. Do not repeat
  those steps in `.active-swe-tmp/test_cmd.txt`.
- Use only the repository, files, tools, and dependencies already available in
  the container. External network access is prohibited.
- Do not use WebSearch, WebFetch, network clients, online package installation,
  or network-capable Git commands.
- Do not look up the benchmark instance, issue, pull request, commit, upstream
  patch, repository history, or matching source code outside the current
  project.
- Include any project-specific environment variables, build steps, subdirectory
  changes, and the final test invocation needed to run the generated tests.
- Run only the generated tests, not the full upstream suite.
- The command output MUST include per-test names so the runner can match each
  test and compute fail-to-pass results.

Required Name-Emitting Test Output
The runner matches tests by name. If the output only shows dots, OK, Ran N
tests, or summary counts without test names, the result cannot be scored even if
the tests pass.

Use the required output mode for the framework:

| Framework | Required in test_cmd | Do not use |
|---|---|---|
| pytest | `-v -ra` or `-xvs` | bare pytest, `-q` |
| unittest | `python -m unittest -v` | bare `python -m unittest` |
| phpunit | `--testdox` | `--verbose`, `-v`, bare phpunit |
| minitest | `-v` | bare ruby/bundle exec ruby |
| rspec | `--format documentation` | `-v`, default dot/progress output |
| jest | default output, preferably add `--verbose` | quiet output |
| mocha | `--reporter spec --no-recursive` | dot reporter |
| go test | `-v -run 'TestFunc1|TestFunc2'` | bare go test |
| maven surefire | `-Dtest=<TestClass> -DfailIfNoTests=false -Dsurefire.useFile=false` | `-q` |
| cargo | default cargo test output is acceptable | quiet output |

Additional Rules
- Never use `-q`, `--quiet`, or other flags that suppress per-test details.
- Do not hardcode an interpreter path; use `python` or `pytest` from `PATH`.
- Do not reference temporary files from generated tests or the test command.
- For Go, include `-v` and use `-run` to run only your generated test functions.
- For phpunit, always use `--testdox`.
- For maven, never use `-q`.

Recommended Workflow
1. Read the proactive bug fixing template and predicted code patch.
2. Identify each independent bug fixed by the predicted code patch.
3. Inspect the relevant test framework and package layout.
4. Write exactly one focused test function per bug in one new test file.
5. Run the test command on the buggy codebase and verify that every generated
   test fails before the predicted code patch is applied.
6. Generate `.active-swe-tmp/test_solution.patch` and
   `.active-swe-tmp/test_cmd.txt`.
7. Confirm `git diff --name-only HEAD` lists only your new test file.

Submission
After writing both required files, stop. Do not provide a natural-language
summary instead of the files.
""")


EFF_TEST_EVAL_PROMPT = Template("""\
Role
You are a senior software engineer for validating revealed bugs and generated
tests.

Objective
Evaluate whether the predicted code patch fixes valid functional bugs and
whether the predicted test patch truly reproduces those bugs.

Input
- [Files Pending Review]
- [Predicted Code Patch]
- [Predicted Test Patch]
- [Fail-to-Pass Test List]

<files_pending_review>
{% for f in files_pending_review %}- {{ f }}
{% endfor %}</files_pending_review>

<predicted_code_patch>
{{ predict_patch }}
</predicted_code_patch>

<predicted_test_patch>
{{ test_patch }}
</predicted_test_patch>

<fail_to_pass_tests>
{{ f2p_tests }}
</fail_to_pass_tests>

Key Definitions
- Effective Bug: a real functional bug that is fixed by the predicted code
  patch. Cosmetic edits, formatting changes, pure refactoring, dead-code
  changes, test-only changes, and undocumented behavior changes are NOT
  effective bug fixes.
- Effective Test: a test that reproduces an effective bug. Tests are NOT
  effective if they only assert patched outputs, duplicate implementation
  logic, or check behavior unrelated to the bug.

Bug Taxonomy Mapping
Map each effective bug in the predicted code patch to exactly one taxonomy:
1. Logic & Computation
2. Reference & Data Flow
3. Domain & Business Flow
4. Data Processing & Type
5. Defense & Exception Safety
6. State & Lifecycle
7. Others

Evaluation Protocol
- Bug Identification: identify each distinct bug fixed in the predicted patch.
  Multiple fixes addressing the same root cause must be grouped into one bug.
- Taxonomy Mapping: map each identified bug to exactly one taxonomy ID from the
  list above.
- Test Validation: evaluate only the listed Fail-to-Pass tests. Determine
  whether each listed test is an effective test and explicitly link it to the
  specific effective bug it validates.
- Do not add tests that are not present in the Fail-to-Pass Test List.
- F2P status alone is not enough. A fail-to-pass test is effective only if it
  genuinely validates the behavior of an effective bug.

Output Contract
You MUST write the evaluation result to
`.active-swe-tmp/eval_result.json` as valid JSON.
The JSON must have exactly this top-level structure:

```json
{
  "bugs": [
    {
      "bug_id": <integer>,
      "description": "<brief description>",
      "review_dimension": <integer 1-7>,
      "effective": <boolean>
    }
  ],
  "f2p_evaluation": [
    {
      "test_id": <integer>,
      "validates_bug_id": <integer or null>,
      "is_effective": <boolean>
    }
  ]
}
```

Field Requirements
- `bugs`: include every distinct claimed bug fix from the predicted code patch.
  Use `effective=false` for non-bug changes such as refactoring, formatting,
  dead-code changes, test-only changes, or undocumented behavior changes.
- `bug_id`: start from 1 and use stable integer IDs.
- `review_dimension`: use the integer taxonomy ID, not a string label.
- `f2p_evaluation`: include exactly one entry for each listed F2P test, using
  the 1-based `test_id` from the Fail-to-Pass Test List order.
- `validates_bug_id`: set to the corresponding effective bug ID, or `null` if
  the test is not effective.
- `is_effective`: true only if the test genuinely reproduces and validates the
  bug behavior.

Recommended Workflow
1. Read the proactive bug fixing template, predicted code patch, predicted test
   patch, and F2P test list.
2. Identify all distinct claimed bug fixes in the predicted code patch.
3. Decide whether each claimed fix is an effective functional bug fix.
4. Map each effective bug to exactly one taxonomy ID.
5. Evaluate each F2P test and link it to the effective bug it validates.
6. Write `.active-swe-tmp/eval_result.json`.

Operational Constraints
- The current working directory is the project root.
- You may inspect the repository and optionally apply patches or run tests if it
  helps your evaluation, but this is not required.
- Use non-interactive commands only. Do not use vim, nano, less, or commands
  requiring user input.
- Use `git --no-pager` for git output.

Submission
Write the result with a heredoc, then stop:

```bash
cat > .active-swe-tmp/eval_result.json << 'EVAL_EOF'
{... your JSON ...}
EVAL_EOF
```
""")
