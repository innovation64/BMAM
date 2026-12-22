.PHONY: alpha-build alpha-up alpha-down alpha-logs alpha-smoke alpha-backup alpha-test \
        host-up host-down host-status \
        backup-now backup-status \
        audit audit-json

COMPOSE ?= docker compose -f compose.private-alpha.yml
API_URL ?= http://127.0.0.1:8100
API_KEY ?=
SCOPE ?=
PYTHON ?= .venv/bin/python

# ---- Host-process path (no docker / no systemd) ----
# Wrap scripts/bmam2/private_alpha.py for operators on a dev
# box that can't or won't run the compose stack.

host-up:
	$(PYTHON) scripts/bmam2/private_alpha.py start

host-down:
	$(PYTHON) scripts/bmam2/private_alpha.py stop

host-status:
	$(PYTHON) scripts/bmam2/private_alpha.py status \
		$(if $(API_KEY),--api-key $(API_KEY),)

alpha-build:
	$(COMPOSE) build

alpha-up:
	$(COMPOSE) up -d

alpha-down:
	$(COMPOSE) down

alpha-logs:
	$(COMPOSE) logs -f --tail=200 bmam

alpha-smoke:
	curl -fsS $(API_URL)/healthz
	test -n "$(API_KEY)"
	curl -fsS -H "X-API-Key: $(API_KEY)" $(API_URL)/v1/system/productization

alpha-backup:
	$(PYTHON) scripts/bmam2/backup_all_scopes.py --apply

# ---- Per-scope backup operator UX ----
# backup-now SCOPE=alice → one-shot backup of a single scope.
# backup-status          → cross-scope inventory (table form).

backup-now:
	@if [ -z "$(SCOPE)" ]; then \
		echo "SCOPE=<name> is required (e.g. make backup-now SCOPE=alice)"; \
		exit 2; \
	fi
	mkdir -p backups
	$(PYTHON) scripts/bmam2/scope_ops.py backup \
		--scope $(SCOPE) \
		--output backups/$(SCOPE).$$(date -u +%Y%m%d).tar.gz \
		--apply

backup-status:
	$(PYTHON) scripts/bmam2/backup_status.py

alpha-test:
	$(PYTHON) -m pytest tests/api tests/sdk tests/bmam2/test_backup_all_scopes_script.py tests/bmam2/test_scope_ops_script.py -q


# ---- Stage 4 dependency scan ----
# audit       → run pip-audit against requirements.txt; exit non-zero on
#               known CVEs. Auto-installs pip-audit into the venv if absent.
# audit-json  → same as audit but writes the report to audit-report.json
#               (CI consumption).

PIP_AUDIT := $(PYTHON) -m pip_audit

audit:
	@$(PYTHON) -c "import pip_audit" 2>/dev/null || \
		$(PYTHON) -m pip install --quiet pip-audit
	$(PIP_AUDIT) -r requirements.txt --disable-pip --strict

audit-json:
	@$(PYTHON) -c "import pip_audit" 2>/dev/null || \
		$(PYTHON) -m pip install --quiet pip-audit
	$(PIP_AUDIT) -r requirements.txt --disable-pip --strict \
		--format json --output audit-report.json
	@echo "report: audit-report.json"
