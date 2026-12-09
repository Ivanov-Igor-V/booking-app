# Job Atlas: working agreements

Educational Python/Django job aggregator; the repository directory is still named
`booking-app`. Reply in Russian unless requested otherwise.

## Teaching and scope
- The user learns by implementing small tasks. For “check”, “verify”, “посмотри”,
  review saved code; do not rewrite it automatically. Explain the first concrete
  issue, its effect, and a small hint. Give full solutions when explicitly asked.
- For “next/дальше”, give one bounded exercise with inputs and expected behavior.
  Avoid large copy-paste solutions. Explain unfamiliar APIs before using them.
- Latest preference: inspect code WITHOUT running tests. Run tests only when the
  user explicitly requests a run; ordinary review/edit requests are not consent.
  State whether results are static review or actual execution.

## Efficient navigation
- Start with `git status --short` and a scoped diff/search. Read relevant functions
  and nearby tests, not the entire repository or the large `jobs/tests.py`.
- `jobs/AGENTS.md` maps application code. Read the applicable nested AGENTS.md
  before working in commands, migrations, or templates, even from the repo root.
- `config/` contains Django settings and root routes. Root `apiTEst.py`,
  `readJSON.py`, `job_filters.py`, and `test_*.py` are earlier console exercises.
- README/learning-plan progress may be stale. Verify code before claiming a stage
  is complete. Do not record changing test counts or progress in these files.
- Keep patches focused; preserve unrelated user edits. Avoid new dependencies,
  broad formatting, agents, or generated documentation for small tasks.
- Do not read large `jobs.json`, `.venv`, or database contents without task need.
  Do not modify `db.sqlite3` or make live API requests for routine verification.

## Commands (only execute when authorized)
Windows PowerShell; project Python: `.\.venv\Scripts\python.exe`.
Targeted tests: `python manage.py test jobs.tests.<ClassOrMethod> --verbosity 1`
using that executable. Tests use Django's separate test database.
Never report unexecuted tests as passing.
