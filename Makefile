PYTHON ?= python3
PROTOC ?= protoc
EVIDENCE_DIR ?= $(shell mktemp -d -t py-uma-validation.XXXXXXXX)/$@

.PHONY: validate validate-schemas
validate:
	$(PYTHON) -m validation.run_isolated --evidence "$(EVIDENCE_DIR)"

validate-schemas:
	$(PYTHON) validation/check_python_bindings.py --protoc "$(PROTOC)" \
		--conductor "$(CONDUCTOR_SOURCE)" --firmware "$(FIRMWARE_SOURCE)"
