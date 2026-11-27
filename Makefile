PYTHON ?= python3
PROTOC ?= protoc

.PHONY: validate validate-schemas
validate:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m mypy
	$(PYTHON) -m pytest

validate-schemas:
	$(PYTHON) validation/check_python_bindings.py --protoc "$(PROTOC)" \
		--conductor "$(CONDUCTOR_SOURCE)" --firmware "$(FIRMWARE_SOURCE)"
