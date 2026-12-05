# Contributing

## How changes land

This repository is published as a clean MIT export. Pull requests are welcome as proposals and references, but changes are reviewed and landed in the maintainer's source tree before being published on the next release tag.

## Running tests locally

```bash
make check
```

To run the real headless Playwright end-to-end test against the bundled loopback demo portal:

```bash
uv run --extra playwright playwright install --with-deps chromium
uv run --extra playwright --with pytest pytest -q tests/test_demo_e2e_playwright.py
```
