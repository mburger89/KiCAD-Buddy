# Releasing

Publishing runs on **Trusted Publishing (OIDC)**, so there is no PyPI API token
in this repository and nothing to rotate. PyPI is told to trust one specific
workflow in one specific repository, and GitHub proves the request came from
there.

## One-time setup

This has to be done by hand once, by whoever owns the PyPI project.

### 1. Claim the name

`kicad-agent-bridge` must be free on PyPI. Check
<https://pypi.org/project/kicad-agent-bridge/> first — if it is taken, pick
another name and change `[project].name` in `pyproject.toml` to match, along with
the two `url:` lines in `.github/workflows/publish.yml`.

### 2. Add the trusted publisher

The project does not exist on PyPI yet, so use a **pending** publisher:
<https://pypi.org/manage/account/publishing/>.

| Field | Value |
|---|---|
| PyPI Project Name | `kicad-agent-bridge` |
| Owner | your GitHub user or org |
| Repository name | this repository's name |
| Workflow name | `publish.yml` |
| Environment name | `pypi` |

Repeat at <https://test.pypi.org/manage/account/publishing/> with environment
name `testpypi` if you want rehearsals to work.

The environment name matters: the workflow declares `environment: pypi`, and PyPI
rejects the upload if it does not match.

### 3. Create the GitHub environments

**Settings → Environments** → new environment named `pypi`, and another named
`testpypi`. They can be empty. Adding a required reviewer to `pypi` is worth it —
it turns publishing into something you approve rather than something a tag does
behind your back.

## Cutting a release

1. Bump `version` in `pyproject.toml`.
2. Commit and push to `main`.
3. Tag it and create a GitHub **release** from that tag:

   ```bash
   git tag v0.2.0
   git push origin v0.2.0
   ```

   Then publish a release for `v0.2.0` in the GitHub UI.

The `publish` workflow then builds, verifies and uploads. The tag must match the
version in `pyproject.toml` — with or without a leading `v` — or the build fails
before anything is uploaded. That check exists because PyPI will not let you
replace or reuse a version once it is published.

### Rehearsing

Run the `publish` workflow manually (**Actions → publish → Run workflow**) to
upload to TestPyPI instead. It uses `skip-existing`, so re-running on an
unchanged version is harmless. Then check the result installs:

```bash
pipx install --pip-args="--extra-index-url https://pypi.org/simple" \
  --index-url https://test.pypi.org/simple/ kicad-agent-bridge
```

The extra index is needed because `mcp` and `kicad-python` live on real PyPI, not
TestPyPI.

## What is checked before an upload

- `twine check` on the built sdist and wheel — catches metadata PyPI would reject.
- Tag and `pyproject.toml` version agree (release runs only).
- The built **wheel** is installed and inspected from outside the source tree,
  asserting both action catalogues, the whole in-KiCad plugin and its icons are
  present, and that all 62 tools register.

That last one matters more than it looks: the catalogues and the plugin ship as
*package data*, so a smoke test that merely imports `kicad_bridge` would pass
with every one of those files missing. That is exactly the failure that reaches a
user as "the plugin won't install" or "no actions found".
