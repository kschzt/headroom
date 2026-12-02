# `make` builds dist/headroom: the whole package as one executable file (a Python zipapp).
PY ?= python3

dist/headroom: $(wildcard headroom/*.py)
	rm -rf build && mkdir -p build dist
	cp -r headroom build/ && rm -rf build/headroom/__pycache__
	$(PY) -m zipapp build -p '/usr/bin/env python3' -m 'headroom.cli:main' -c -o $@
	rm -rf build
	@echo "built $@ ($$(wc -c < $@) bytes)"

test:
	$(PY) -m unittest discover -s tests -v

lint:
	$(PY) -m pyflakes headroom tests

clean:
	rm -rf build dist

.PHONY: test lint clean
