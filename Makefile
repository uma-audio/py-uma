PYTHON ?= python3
PROTOC ?= protoc
EVIDENCE_DIR ?= $(shell mktemp -d -t py-uma-validation.XXXXXXXX)/$@

.PHONY: validate validate-consumers validate-release validate-schemas
validate:
	$(PYTHON) -m validation.run_isolated host --evidence "$(EVIDENCE_DIR)"

validate-consumers:
	$(PYTHON) -m validation.run_isolated consumers --evidence "$(EVIDENCE_DIR)"

validate-release:
	$(PYTHON) -m validation.run_isolated release --evidence "$(EVIDENCE_DIR)"

validate-schemas:
	$(PYTHON) validation/check_python_bindings.py --protoc "$(PROTOC)" \
		--conductor "$(CONDUCTOR_SOURCE)" --firmware "$(FIRMWARE_SOURCE)"
