Addon dependencies distribution tool
------------------------------------

This tool is backend portion of Addon distribution of dependencies for [AYON launcher](https://github.com/ynput/ayon-launcher).

This collects info about all enabled addons on the [AYON server](https://github.com/ynput/ayon-docker) based on bundle name, reads their
pyproject.toml files, create one merged pyproject.toml (it tries to find common denominator for dependency version).

Addon dependencies are read from `[project] dependencies` (PEP 621), or from `[tool.poetry.dependencies]` if
`[project] dependencies` are not defined. Runtime dependencies are read from `[ayon.runtimeDependencies]`.

`[ayon.runtimeDependencies]` can be a table, with optional `windows`, `linux` and `darwin` sub-tables for platform
specific dependencies, or a list of PEP 508 requirements like `[project] dependencies`. Markers in the list are
evaluated when the dependency package is created, for the current platform and the installer python version.

```toml
[ayon]
runtimeDependencies = [
    "opentimelineio==0.17.0",
    "pywin32==306; sys_platform == 'win32'",
]
```

Then it uses Poetry to create new venv, zips it and provides this to AYON server for distribution.

It is expected to run on machine that has set reasonable development environment.

Required environment variables:
- AYON_SERVER_URL - AYON server url
- AYON_API_KEY - AYON api key for service account

For local development, use `.env` file. You can use `example_env` as base.

The tool should ideally run automatically and listen for events on the Server OR could be run manually on machine(s).

Entry point for manual triggering is `start.ps1` or `start.sh`.

Implemented commands:
- `install` - creates `./.venv` with requirements for this tool
- `create` - runs main process to create new dependency package and uploads it. Expects argument with name of Bundle (eg. `./start create -b MyBundle`). For more information `./start create --help`.
- `listen` - starts service connecting to AYON server and listening for events to trigger main process (TBD)
- `list-bundles` - lists all bundles on AYON server

Platform variants:
- Dependency package is created for the machine where the tool runs. It is identified by platform tag `{platform}[-{distro}][-{arch}]`, e.g. `windows-x86_64`, `darwin-arm64` or `linux-rocky9-x86_64`.
    - `distro` is used only on Linux, built from distribution id and major version (e.g. `rocky9`, `ubuntu22`). It is stored in `distroShort` field of packages and installers on server.
    - `arch` is normalized CPU architecture, `x86_64` or `arm64`.
- Package filename contains the distribution and arch (e.g. `ayon_2601011200_linux-rocky9-x86_64.zip`) and the package is uploaded with `distroShort` and `arch` metadata.
- The installer of the bundle is matched by platform, `distroShort` and `arch`. Installers without `distroShort` or `arch` are used as generic fallback. Installer of a different distribution or arch is never used.
- Bundle `dependencyPackages` is updated under the platform tag key. The plain platform key (`windows`, `linux`, `darwin`), which is used by older AYON launchers, is set only if it is empty or if it points to a package of the same platform tag.
- Existing package is reused only if it has the same platform, `distroShort` and `arch`. Packages without `distroShort` or `arch` (created on older servers) are not reused.
- Servers without platform variants support get only the plain platform key.

TODO:
- [ ] force to reuse python version from Installer (make `pyenv` required)
- [ ] safe runtime dependencies
    - dependencies and runtime dependencies are not validated against each other
    - e.g. SomeModule==1.0.0 can be defined in dependencies and SomeModule>=1.1.0 in runtime dependencies
- [ ] skip dependency package creation if there are not any addons with dependencies
- [ ] Provide dockerized AYON service manageable directly by [ASH (AYON service host)](https://github.com/ynput/ash)
- [X] Provide single-time docker to create dependency packages for linux distros
    - [X] be able to re-use the image for multiple runs
    - [ ] take environment variables from called script
    - [ ] limit which files are copied to docker (e.g. should not contain '.env' file)
