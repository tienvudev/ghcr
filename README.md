# dotnet-node-python devcontainer image

Prebuilt devcontainer: .NET SDK 11.0.101 + Node 26.15.0 + Python 3.15.3.
Pushed to `ghcr.io/<owner>/dotnet-node-python` by `.github/workflows/publish.yml`
on every push to this branch (or manually via workflow_dispatch).

Tags: `latest`, `dotnet11.0.101-node26.15.0-py3.15.3`, `sha-<commit>`.

## Use it

```jsonc
{
  "name": "nisai_workspace",
  "image": "ghcr.io/<owner>/dotnet-node-python:dotnet11.0.101-node26.15.0-py3.15.3"
}
```

No `features` block needed — they are already baked in.

## Bumping versions

Edit `.devcontainer/devcontainer.json` and update `VERSION_TAG` in the workflow to match.
