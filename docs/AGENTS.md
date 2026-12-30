# Documentation rules
Repository rules apply. This directory is the Zensical source (`zensical.toml`), published by `docs-build.yml`.
- User pages are listed in `nav` in `zensical.toml`. `development/`, `api/`, `spec/` and every
  `AGENTS.md` are excluded from the handbook through `exclude_docs`; a new page outside those
  needs a nav entry, otherwise `tools/pipeline-docs.py output` fails.
- Describe what the implementation does, in English. Compare a claim with the code, `pyproject.toml`
  and the Dockerfile before changing it; do not document planned behavior as present.
- Use synthetic hostnames, addresses and accounts. No real recipients, secrets or tokens.
- Keep one fact in one place and link to it; the API reference is `/openapi.json`, not a copy here.
- Check with `zensical build -f zensical.toml --strict --clean` (needs the `docs` extra, see
  `docs/development/setup.md`); links and anchors must resolve.
