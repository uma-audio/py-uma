PYTHON ?= python3

.PHONY: validate
validate:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m mypy
	$(PYTHON) -m pytest
