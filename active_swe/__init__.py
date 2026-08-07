"""Active-SWE proactive bug-fixing benchmark and local Docker evaluation harness.

Subpackages:
  harness              Shared evaluation engine (grading, log parsers, docker eval).
Top-level entry modules can run with ``python -m`` or their installed console
scripts:
  run_evaluation        Complete multi-model evaluation controller.
  run_recorded          Code-patch generation and recorded-bug evaluation.
  run_potential         Test-patch generation and before/after F2P validation.
  run_judge             LLM evidence judgment for potential bugs and tests.
"""

__version__ = "1.0.0"
