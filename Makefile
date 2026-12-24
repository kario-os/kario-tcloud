# kario-tcloud's tests (README.md): stdlib, bash, openssl, curl and git; no cloud account.
PYTHON ?= python3

.PHONY: test update-projects

test:
	$(PYTHON) -m unittest discover -q -s tests -t .

# Every project's copy of this commit again (vendor.py --projects): PROJECTS="DIR ..."; what changed said per
# project, nothing committed there.
update-projects:
	@test -n "$(PROJECTS)" || { echo 'make update-projects PROJECTS="DIR ..."' >&2; exit 2; }
	$(PYTHON) vendor.py --projects $(PROJECTS)
