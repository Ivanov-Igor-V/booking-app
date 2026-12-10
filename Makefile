PYTHON ?= $(or $(wildcard .venv/bin/python .venv/Scripts/python.exe),python3)
TEST ?= jobs

.PHONY: test setup
test:
	"$(PYTHON)" manage.py test "$(TEST)" --verbosity 1

setup:
	"$(PYTHON)" -c 'import sys; sys.exit("Django 5.2 requires Python 3.10 or newer") if sys.version_info < (3, 10) else None'
	"$(PYTHON)" -m venv .venv
	.venv/bin/python -m pip install -r requirements.txt
