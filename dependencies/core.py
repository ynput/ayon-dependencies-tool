import os
import re
import tempfile
import copy
import itertools
import platform
import hashlib
import zipfile
import json
import subprocess
import collections
import shutil
import time

from typing import Union, Any, Optional
from packaging import version
from packaging.requirements import Requirement, InvalidRequirement
from dataclasses import dataclass

import tomlkit as toml
from .version_utils import (
    parse_constraint,
    EmptyConstraint,
    VersionConstraint,
    VersionRangeConstraint,
    Link,
    is_url,
    ParsedUrl,
)

import ayon_api
from ayon_api import create_dependency_package_basename

if platform.system().lower() == "linux":
    import distro
else:
    distro = None

from .utils import (
    run_subprocess,
    ZipFileLongPaths,
    get_venv_site_packages,
    PACKAGE_ROOT,
    VenvInfo,
    get_venv_executable,
    get_venv_python_version,
)
from .custom_solver import solve_dependencies

ConstraintClasses = (
    EmptyConstraint,
    VersionConstraint,
    VersionRangeConstraint,
)
ConstraintClassesHint = Union[
    EmptyConstraint,
    VersionConstraint,
    VersionRangeConstraint
]

PLATFORM_NAME = platform.system().lower()
# Supported CPU architectures of dependency packages and installers
KNOWN_ARCHS = ("x86_64", "arm64")


def normalize_arch(arch: Optional[str]) -> Optional[str]:
    """Normalize CPU architecture name.

    Values that are not recognized are only lowercased, they are not valid
        values for server.

    Args:
        arch (Optional[str]): Architecture name e.g. from
            'platform.machine()'.

    Returns:
        Optional[str]: Normalized architecture name 'x86_64' or 'arm64'.

    """
    if not arch:
        return None
    arch = arch.lower()
    if arch in ("x86_64", "amd64", "x64"):
        return "x86_64"
    if arch in ("arm64", "aarch64") or arch.startswith("armv8"):
        return "arm64"
    return arch


def sanitize_distro(distro_name: Optional[str]) -> Optional[str]:
    """Sanitize linux distribution name to match server requirements.

    Value is lowercased and all characters except 'a-z0-9' are removed.

    Args:
        distro_name (Optional[str]): Distribution name e.g. 'rocky9'.

    Returns:
        Optional[str]: Sanitized distribution name or None if empty.

    """
    if not distro_name:
        return None
    return re.sub(r"[^a-z0-9]", "", distro_name.lower()) or None


def get_platform_tag(
    platform_name: str,
    distro_name: Optional[str] = None,
    arch: Optional[str] = None,
) -> str:
    """Platform tag '{platform}[-{distro}][-{arch}]'.

    Distro is used only for linux.

    Examples:
        'windows-x86_64', 'darwin-arm64', 'linux-rocky9-x86_64', 'linux'

    Returns:
        str: Platform tag.

    """
    parts = [platform_name]
    if distro_name and platform_name == "linux":
        parts.append(distro_name)
    if arch:
        parts.append(arch)
    return "-".join(parts)


def get_platform_tag_fallbacks(
    platform_name: str,
    distro_name: Optional[str] = None,
    arch: Optional[str] = None,
) -> list[str]:
    """Platform tags acceptable for the identity, most specific first.

    There is no fallback to a different distro or a different arch.

    Returns:
        list[str]: Platform tags e.g. for 'linux', 'rocky9', 'x86_64':
            ['linux-rocky9-x86_64', 'linux-rocky9', 'linux-x86_64', 'linux']

    """
    if platform_name != "linux":
        distro_name = None
    output = []
    for item in (
        (distro_name, arch),
        (distro_name, None),
        (None, arch),
        (None, None),
    ):
        tag = get_platform_tag(platform_name, *item)
        if tag not in output:
            output.append(tag)
    return output


def _get_current_distro() -> Optional[str]:
    if PLATFORM_NAME != "linux":
        return None
    return sanitize_distro(f"{distro.id()}{distro.major_version()}")


# Identity of this machine
DISTRO = _get_current_distro()
ARCH = normalize_arch(platform.machine())
PLATFORM_TAG = get_platform_tag(PLATFORM_NAME, DISTRO, ARCH)


def validate_platform_identity() -> None:
    """Validate that distro and arch of this machine are usable.

    Raises:
        RuntimeError: When architecture is not supported or linux
            distribution could not be detected.

    """
    if ARCH not in KNOWN_ARCHS:
        raise RuntimeError(
            f"Unsupported CPU architecture '{platform.machine()}'."
            f" Supported are: {', '.join(KNOWN_ARCHS)}."
        )

    if PLATFORM_NAME != "linux":
        return

    if not DISTRO:
        raise RuntimeError("Failed to detect linux distribution.")

    if DISTRO in KNOWN_ARCHS:
        raise RuntimeError(f"Invalid linux distribution name '{DISTRO}'.")


def get_item_platform_tag(item: dict[str, Any]) -> str:
    """Platform tag of installer or dependency package from server.

    Older servers do not provide 'platformTag', 'distroShort' or 'arch'.
        Servers 1.15.10+ store 'distroShort' but may not know 'arch',
        item without arch is generic for all architectures.

    Args:
        item (dict[str, Any]): Installer or dependency package data.

    Returns:
        str: Platform tag.

    """
    platform_tag = item.get("platformTag")
    if platform_tag:
        return platform_tag
    return get_platform_tag(
        item["platform"],
        sanitize_distro(item.get("distroShort")),
        item.get("arch"),
    )


@dataclass
class Bundle:
    name: str
    addons: dict[str, str]
    dependency_packages: dict[str, str]
    installer_version: Union[str, None]


def get_bundles(con: ayon_api.ServerAPI) -> dict[str, Bundle]:
    """Provides dictionary with available bundles

    Returns:
        (dict) of (Bundle) {"BUNDLE_NAME": Bundle}
    """
    bundles_by_name = {}
    for bundle_dict in con.get_bundles()["bundles"]:
        try:
            bundle = Bundle(
                name=bundle_dict["name"],
                installer_version=bundle_dict["installerVersion"],
                addons=bundle_dict["addons"],
                dependency_packages=bundle_dict["dependencyPackages"],
            )
        except KeyError:
            print(f"Wrong bundle definition for {bundle_dict['name']}")
            continue
        bundles_by_name[bundle.name] = bundle
    return bundles_by_name


def get_all_addon_tomls(con: ayon_api.ServerAPI) -> dict[str, dict[str, Any]]:
    """Provides list of dict containing addon tomls.

    Returns:
        dict[str, dict[str, Any]]: All addon toml files.
    """

    tomls = {}
    response = con.get_addons_info(details=True)
    for addon_dict in response["addons"]:
        addon_name = addon_dict["name"]
        addon_versions = addon_dict["versions"]

        for version_name, addon_version_dict in addon_versions.items():
            client_pyproject = addon_version_dict.get("clientPyproject")
            if not client_pyproject:
                continue
            full_name = f"{addon_name}_{version_name}"
            tomls[full_name] = client_pyproject

    return tomls


def get_bundle_addons_tomls(
    con: ayon_api.ServerAPI, bundle: Bundle
) -> dict[str, dict[str, Any]]:
    """Query addons for `bundle` to get their python dependencies.

    Returns:
        dict[str, dict[str, Any]]: {'core_1.0.0': {...toml content...}}
    """

    bundle_addons = {
        f"{key}_{value}": (key, value)
        for key, value in bundle.addons.items()
        if value is not None
    }
    print("Getting dependencies for addons:")
    for name, version in sorted(bundle_addons.values()):
        print(f"  - {name} {version}")
    addon_tomls = get_all_addon_tomls(con)

    output = {}
    for addon_full_name, toml in addon_tomls.items():
        name_version = bundle_addons.get(addon_full_name)
        if name_version is None:
            continue
        name, version = name_version
        # Store addon name and version to the toml data (for debug prints)
        toml["addon_name"] = name
        toml["addon_version"] = version
        output[addon_full_name] = toml
    return output


def find_installer_by_name(
    con: ayon_api.ServerAPI,
    bundle_name: str,
    installer_name: str,
) -> dict[str, Any]:
    """Find installer for bundle that is usable on this machine.

    Installer must match platform. Distro and arch of installer must match
        this machine or not be set (generic installer). The most specific
        installer is used.

    Args:
        con (ayon_api.ServerAPI): Connection to server.
        bundle_name (str): Bundle name.
        installer_name (str): Installer version.

    Returns:
        dict[str, Any]: Installer data.

    Raises:
        ValueError: When there is not any matching installer.

    """
    installers_by_tag = {}
    for installer in con.get_installers()["installers"]:
        if (
            installer["platform"] == PLATFORM_NAME
            and installer["version"] == installer_name
        ):
            installers_by_tag[get_item_platform_tag(installer)] = installer

    tag_fallbacks = get_platform_tag_fallbacks(PLATFORM_NAME, DISTRO, ARCH)
    for platform_tag in tag_fallbacks:
        installer = installers_by_tag.get(platform_tag)
        if installer is not None:
            return installer

    if not installers_by_tag:
        raise ValueError(
            f"{bundle_name} must have installer present."
            f" Installer '{installer_name}' for platform"
            f" '{PLATFORM_NAME}' was not found."
        )
    raise ValueError(
        f"{bundle_name} must have installer present. Installer"
        f" '{installer_name}' is not available for '{PLATFORM_TAG}'"
        f" (accepted: {', '.join(tag_fallbacks)};"
        f" available: {', '.join(sorted(installers_by_tag))})."
    )


def get_installer_toml(installer: dict[str, Any]) -> dict[str, Any]:
    """Returns dict with format matching of .toml file for `installer_name`.

    Queries info from server for `bundle_name` and its `installer_name`,
    transforms its list of python dependencies into dictionary matching format
    of `.toml`

    Example output:
        {"tool": {"poetry": {"dependencies": {"somepymodule": "1.0.0"...}}}}

    Args:
        installer (dict[str, Any])

    Returns:
        dict[str, Any]: Installer toml content.
    """

    python_modules = copy.deepcopy(installer["pythonModules"])
    python_modules.update(installer["runtimePythonModules"])
    python_modules["python"] = installer["pythonVersion"]
    return {
        "tool": {
            "poetry": {
                # Create copy to avoid modifying original data
                "dependencies": python_modules,

                # These data have no effect, but are required by poetry
                "name": "AYONDepPackage",
                "version": "1.0.0",
                "description": "Dependency package for AYON",
                "authors": ["Ynput s.r.o. <info@openpype.io>"],
                "license": "MIT License",
            }
        },
        "ayon": {
            "runtimeDependencies": {}
        }
    }


def is_valid_toml(toml: dict[str, Any]) -> bool:
    """Validates that 'toml' contains all required fields.

    Args:
        toml (dict[str, Any])

    Returns:
        True if all required keys present

    Raises:
        KeyError
    """

    required_fields = ["tool.poetry"]
    for field in required_fields:
        fields = field.split(".")
        value = toml
        while fields:
            key = fields.pop(0)
            value = value.get(key)

            if not value:
                raise KeyError(f"Toml content must contain {field}")

    return True


def _merge_dependency(
    main_dep_info,
    dep_info,
    dependency,
    addon_name
):
    if main_dep_info is None:
        return _filter_platform_dep(dep_info)

    if isinstance(main_dep_info, dict):
        if PLATFORM_NAME in main_dep_info:
            main_dep_info = main_dep_info[PLATFORM_NAME]

    resolved_vers = _get_correct_version(main_dep_info, dep_info)
    if not isinstance(resolved_vers, ConstraintClasses):
        raise ValueError(
            "RuntimeDependency must be defined as version.")

    dep_info_c = parse_constraint(dep_info)
    if (
        resolved_vers.is_empty()
        or not dep_info_c.allows_all(resolved_vers)
    ):
        raise ValueError(
            f"Cannot result {dependency} with"
            f" {dep_info} for {addon_name}"
        )
    return str(dep_info_c.intersect(resolved_vers))


def _convert_pep440_specifier(specifier: str) -> str:
    """Convert PEP 440 specifier to format understood by 'parse_constraint'.

    Compatible release '~=1.4.2' is converted to '>=1.4.2,<1.5' and
        arbitrary equality '===1.0' to '==1.0'.

    Args:
        specifier (str): Single PEP 440 specifier e.g. '>=1.0'.

    Returns:
        str: Converted specifier.

    """
    if specifier.startswith("==="):
        return specifier[1:]

    if not specifier.startswith("~="):
        return specifier

    release = version.parse(specifier[2:]).release
    upper = list(release[:-1])
    upper[-1] += 1
    upper_s = ".".join(str(part) for part in upper)
    return f">={specifier[2:]},<{upper_s}"


def _pep508_to_poetry_dependencies(
    requirements: list[str],
    marker_env: Optional[dict[str, str]] = None,
) -> dict[str, Union[str, dict[str, Any]]]:
    """Convert PEP 508 requirements to poetry dependencies format.

    Example:
        >>> _pep508_to_poetry_dependencies([
        ...     "requests>=2.0,<3",
        ...     "pywin32==306; sys_platform == 'win32'",
        ...     "mylib @ git+https://github.com/org/mylib.git@v1.0",
        ... ])
        {
            "requests": "<3,>=2.0",
            "pywin32": {"version": "==306", "markers": "sys_platform == 'win32'"},
            "mylib": {"git": "https://github.com/org/mylib.git", "rev": "v1.0"},
        }

    Args:
        requirements (list[str]): PEP 508 requirements.
        marker_env (Optional[dict[str, str]]): Evaluate markers with this
            environment (on top of the current environment) and skip
            requirements that do not match, instead of keeping the markers.

    Returns:
        dict[str, Union[str, dict[str, Any]]]: Dependencies in the same
            format as 'tool.poetry.dependencies'.

    """
    output = {}
    for requirement in requirements:
        try:
            req = Requirement(requirement)
        except InvalidRequirement as exc:
            raise ValueError(
                f"Invalid requirement '{requirement}'"
            ) from exc

        if req.marker and marker_env is not None:
            if not req.marker.evaluate(marker_env):
                continue
            req.marker = None

        if req.url:
            link = Link(req.url)
            if link.scheme.startswith("git+"):
                url = ParsedUrl.parse(link.url)
                dep_info = {"git": url.url}
                if url.rev:
                    dep_info["rev"] = url.rev
            else:
                dep_info = {"url": req.url}
        else:
            dep_info = ",".join(
                _convert_pep440_specifier(str(spec))
                for spec in req.specifier
            ) or "*"

        if req.extras or req.marker:
            if isinstance(dep_info, str):
                dep_info = {"version": dep_info}
            if req.extras:
                dep_info["extras"] = sorted(req.extras)
            if req.marker:
                dep_info["markers"] = str(req.marker)

        output[req.name] = dep_info
    return output


def get_toml_dependencies(
    toml_data: dict[str, Any]
) -> dict[str, Union[str, dict[str, Any]]]:
    """Get dependencies defined in pyproject.toml content.

    Dependencies are taken from 'project.dependencies' (PEP 621), if not
        available then from 'tool.poetry.dependencies'.

    Args:
        toml_data (dict[str, Any]): Content of pyproject.toml.

    Returns:
        dict[str, Union[str, dict[str, Any]]]: Dependencies in format of
            'tool.poetry.dependencies'.

    """
    project_dependencies = toml_data.get("project", {}).get("dependencies")
    if project_dependencies:
        return _pep508_to_poetry_dependencies(project_dependencies)

    return (
        toml_data
        .get("tool", {})
        .get("poetry", {})
        .get("dependencies")
    ) or {}


def get_toml_runtime_dependencies(
    toml_data: dict[str, Any],
    python_version: Optional[str] = None,
) -> dict[str, Any]:
    """Get runtime dependencies defined in pyproject.toml content.

    'ayon.runtimeDependencies' can be a table of dependencies (with
        optional platform sub-tables), or a list of PEP 508 requirements.
        Markers of PEP 508 requirements are evaluated for the current
        platform and 'python_version'.

    Args:
        toml_data (dict[str, Any]): Content of pyproject.toml.
        python_version (Optional[str]): Python version of dependency
            package used to evaluate markers e.g. '3.11.9'.

    Returns:
        dict[str, Any]: Runtime dependencies in table format.

    """
    runtime_deps = toml_data.get("ayon", {}).get("runtimeDependencies")
    if not runtime_deps:
        return {}

    if not isinstance(runtime_deps, list):
        return runtime_deps

    marker_env = {}
    try:
        python_v = version.Version(str(python_version))
    except version.InvalidVersion:
        python_v = None

    if python_v is not None:
        marker_env["python_version"] = f"{python_v.major}.{python_v.minor}"
        marker_env["python_full_version"] = str(python_v)
    return _pep508_to_poetry_dependencies(runtime_deps, marker_env)


def merge_tomls_dependencies(
    main_toml: dict[str, dict[str, Any]],
    addon_toml: dict[str, dict[str, Any]],
    addon_name: str,
) -> dict[str, dict[str, Any]]:
    """Add dependencies from 'addon_toml' to 'main_toml'.

    Looks for mininimal compatible version from both tomls.

    Handles sections of 'addon_toml':
        - ["project"]["dependencies"] or ["tool"]["poetry"]["dependencies"]

    Returns:
        (dict): updated 'main_toml' with additional/updated dependencies

    Raises:
        ValueError if any tuple of main and addon dependency cannot be resolved
    """

    main_dependencies = (
        main_toml["tool"]["poetry"].setdefault("dependencies", {})
    )
    addon_dependencies = get_toml_dependencies(addon_toml)

    for dependency, dep_version in addon_dependencies.items():
        main_version = main_dependencies.get(dependency)
        resolved_vers = _get_correct_version(main_version, dep_version)
        if not main_version:
            main_version = "N/A"

        if (
            isinstance(resolved_vers, ConstraintClasses)
            and resolved_vers.is_empty()
        ):
            raise ValueError(
                f"Version {dep_version} cannot be resolved against"
                f" {main_version} for {dependency} in {addon_name}"
            )

        main_dependencies[dependency] = resolved_vers

    return main_toml


def _fill_platform_runtime(deps: dict[str, Any]) -> None:
    """Parse runtime dependencies by platform.

    For example if an addon defines '[ayon.runtimeDependencies.windows]'
        section in pyproject.toml it should install the dependencies only for
        windows dependency packages.
        
    Pops out all platform dependencies 'windows', 'linux' and 'darwin' and
        use the current platform values to update 'deps' itself.

    Args:
        deps (dict[str, Any]): Dependency packages information. Mutable, can
            be modified during function call.

    """
    if not isinstance(deps, dict):
        return
    _windows_runtime = deps.pop("windows", {})
    _linux_runtime = deps.pop("linux", {})
    _darwin_runtime = deps.pop("darwin", {})
    current_runtime = {}
    if PLATFORM_NAME == "windows":
        current_runtime = _windows_runtime
    elif PLATFORM_NAME == "darwin":
        current_runtime = _darwin_runtime
    elif PLATFORM_NAME == "linux":
        current_runtime = _linux_runtime
    deps.update(current_runtime)


def _filter_platform_dep(dep_info: Any) -> Any:
    """Filter dependency.

    Args:
        dep_info (Any): Dependency info.

    Returns:
        Any: Filtered dependency. None if was filtered out.

    """
    # Keep as is if is not 'dict'
    if not isinstance(dep_info, dict):
        return dep_info

    # Look for platform value in the info
    platform_value = dep_info.get("platform")
    if platform_value:
        platform_value = platform_value.lower()
        if platform_value != PLATFORM_NAME:
            if PLATFORM_NAME != "windows":
                return None
            # Windows might use 'win32' value instead for platform
            if platform_value != "win32":
                return None

    return dep_info


def merge_tomls_runtime(
    main_toml: dict[str, dict[str, Any]],
    addon_toml: dict[str, dict[str, Any]],
    addon_name: str,
) -> dict[str, dict[str, Any]]:
    """Add dependencies from 'addon_toml' to 'main_toml'.

    Looks for mininimal compatible version from both tomls.

    Handles sections of 'addon_toml':
        - ["ayon"]["runtimeDependencies"]

    Returns:
        (dict): updated 'main_toml' with additional/updated dependencies

    Raises:
        ValueError: If any tuple of main and addon dependency
            cannot be resolved.
    """

    main_dependencies = (
        main_toml["tool"]["poetry"].setdefault("dependencies", {})
    )
    # handle runtime dependencies
    addon_poetry = get_toml_runtime_dependencies(
        addon_toml, main_dependencies.get("python")
    )
    if not addon_poetry:
        return main_toml

    _fill_platform_runtime(addon_poetry)
    main_runtime = main_toml["ayon"]["runtimeDependencies"]
    _fill_platform_runtime(main_runtime)

    for dependency, dep_info in addon_poetry.items():
        dep_info = _filter_platform_dep(dep_info)
        if dep_info is None:
            continue

        if isinstance(dep_info, dict) and "version" in dep_info:
            dep_info = dep_info["version"]

        # WARNING This is not safe. It can effectively pop out already added
        #   dependency and there is no way to figure it out.
        if dependency in main_dependencies:
            main_dependencies[dependency] = _merge_dependency(
                main_dependencies[dependency],
                dep_info,
                dependency,
                addon_name
            )
            continue

        main_runtime[dependency] = _merge_dependency(
            main_runtime.get(dependency),
            dep_info,
            dependency,
            addon_name
        )

    return main_toml


def _get_correct_version(
    main_version: Union[str, dict[str, Any], ConstraintClassesHint],
    dep_version: Union[str, dict[str, Any]]
) -> Union[ConstraintClassesHint, dict[str, Any]]:
    """Return resolved version from two version (constraint).

    Warning:
        This function does not resolve if there are 2 sources of same
            module without version specification but with different source.
            e.g. git, url or path.
        In case this case happens first available source is used.

    Args:
        main_version (Union[str, dict, ConstraintClassesHint]): Version
            or constraint ("3.6.1", "^3.7")
        dep_version (Union[str, dict]): New dependency that should be merged.

    Returns:
        Union[ConstraintClassesHint, dict]: Constraint or dict.
    """

    # TODO find out how poetry handles multile dependencies defined with
    #   different constraints

    if main_version and isinstance(main_version, dict):
        return main_version

    if not main_version:
        if isinstance(dep_version, str):
            dep_version = parse_constraint(dep_version)
        return dep_version

    if isinstance(main_version, str):
        main_version = parse_constraint(main_version)

    if not dep_version:
        return main_version

    if isinstance(dep_version, str):
        dep_version = parse_constraint(dep_version)

    if hasattr(dep_version, "intersect"):
        return dep_version.intersect(main_version)
    return main_version


def _is_url_constraint(version: Any) -> bool:
    version = str(version)
    return "http" in version or "git" in version


def _version_parse(version_value):
    """Handles different formats of versions

    Parses:
        "^2.0.0"
        { version = "301", markers = "sys_platform == 'win32'" }
    """

    if isinstance(version_value, dict):
        return version_value.get("version")
    return version.parse(version_value)


def get_full_toml(installer_toml_data, addon_tomls):
    """Loops through list of local addon folder paths to create full .toml

    Full toml is used to calculate set of python dependencies for all enabled
    addons.

    Args:
        installer_toml_data (dict[str, Any]): Content of pyproject.toml from
            ayon-launcher installer.
        addon_tomls (dict[str, Any]): Content of addon pyproject.toml

    Returns:
        (dict) updated base .toml
    """

    # Fix git sources of installer dependencies
    toml_data = copy.deepcopy(installer_toml_data)
    main_dependencies = toml_data["tool"]["poetry"]["dependencies"]
    modified_dependencies = {}
    for key, value in main_dependencies.items():
        if not isinstance(value, str):
            continue

        if not is_url(value) and not value.startswith("git+http"):
            continue

        new_value = None
        link = Link(value)
        # TODO handler other version-less contraints
        if link.scheme.startswith("git+"):
            url = ParsedUrl.parse(link.url)
            new_value = {"git": url.url}
            if url.rev:
                new_value["rev"] = url.rev

        elif link.scheme == "git":
            new_value = {
                "git": link.url_without_fragment
            }

        modified_dependencies[key] = new_value
    main_dependencies.update(modified_dependencies)
    for addon_name, addon_toml_data in tuple(addon_tomls.items()):
        if isinstance(addon_toml_data, str):
            addon_tomls[addon_name] = toml.loads(addon_toml_data)

    # Merge addon dependencies
    for addon_name, addon_toml_data in addon_tomls.items():
        print(f"Merging in {addon_name} dependencies")
        
        toml_data = merge_tomls_dependencies(
            toml_data, addon_toml_data, addon_name
        )

    for addon_name, addon_toml_data in addon_tomls.items():
        print(f"Merging in {addon_name} runtime dependencies")

        toml_data = merge_tomls_runtime(
            toml_data, addon_toml_data, addon_name
        )

    # Convert all 'ConstraintClassesHint' to 'str'
    main_dependencies = toml_data["tool"]["poetry"]["dependencies"]
    modified_dependencies = {}
    for key, value in main_dependencies.items():
        if not isinstance(value, (str, dict)):
            modified_dependencies[key] = str(value)
    main_dependencies.update(modified_dependencies)

    print("Collected dependencies:")
    for key, value in sorted(main_dependencies.items()):
        print(f"  - {key} ({value})")

    return toml_data


def _find_uv() -> str:
    """Locate the uv executable."""
    uv = shutil.which("uv")
    if uv:
        return uv
    for candidate in [
        os.path.expanduser("~/.local/bin/uv"),
        os.path.expanduser("~/.cargo/bin/uv"),
        "/usr/local/bin/uv",
    ]:
        if os.path.isfile(candidate):
            return candidate
    raise RuntimeError(
        "uv executable not found. "
        "Install uv: https://docs.astral.sh/uv/getting-started/installation/"
    )


def prepare_new_venv(
    output_root: str, python_version: str
) -> VenvInfo:
    """Create a new virtual environment using uv.

    Args:
        output_root (str): Path where venv should be created.
        python_version (str): Python version to use.

    Returns:
        VenvInfo: Information about the created venv.

    Raises:
        RuntimeError: If venv creation fails.
    """
    print(f"Preparing new venv in {output_root}")

    uv_bin = _find_uv()

    venv_path = os.path.join(output_root, ".venv")

    return_code = run_subprocess(
        [uv_bin, "python", "install", python_version],
        cwd=output_root,
    )
    if return_code != 0:
        raise RuntimeError(
            f"Failed to install python {python_version}"
        )

    return_code = run_subprocess(
        [uv_bin, "python", "pin", python_version],
        cwd=output_root,
    )
    if return_code != 0:
        raise RuntimeError(
            f"Failed to pin python {python_version}"
        )

    return_code = run_subprocess(
        [
            uv_bin, "venv", venv_path, "--python", python_version
        ],
        cwd=output_root,
    )
    if return_code != 0:
        raise RuntimeError(
            f"Failed to create virtual environment at {venv_path}"
        )

    executable_path = get_venv_executable(venv_path)
    venv_version = get_venv_python_version(executable_path)
    if venv_version != python_version:
        raise RuntimeError(
            f"Creted venv with wrong python version: {venv_version}"
            f" expected: {python_version}"
        )


    return VenvInfo(
        output_root,
        venv_path,
        python_version,
        executable_path,
    )


def install_dependencies(
    full_toml_data: dict[str, Any],
    installer: dict[str, Any],
    venv_info: VenvInfo,
):
    """Install dependencies into the venv using uv.

    Args:
        full_toml_data: Combined TOML data with all merged dependencies.
        installer: Installer dict from AYON server.
        venv_info: Venv metadata returned by prepare_new_venv.

    Returns:
        tuple: (runtime_site_packages path, installed_installer_runtime_deps set)
    """
    uv_bin = _find_uv()

    _convert_url_constraints(full_toml_data)

    installer_runtime_dependencies = copy.deepcopy(
        installer["runtimePythonModules"]
    )
    runtime_dependencies = copy.deepcopy(
        full_toml_data["ayon"]["runtimeDependencies"]
    )
    # Remove installer dependencies to find out if there are any other
    #   dependencies
    for dep in installer_runtime_dependencies:
        runtime_dependencies.pop(dep, None)

    print("Runtime dependencies to install:")
    for package in sorted(runtime_dependencies):
        print(f"  - {package}")

    # Store installer runtime dependencies only if are installed
    installed_installer_runtime_deps = set()
    toml_dependencies = full_toml_data["tool"]["poetry"]["dependencies"]
    if runtime_dependencies:
        for package_name, package_version in (
            installer_runtime_dependencies.items()
        ):
            installed_installer_runtime_deps.add(package_name)
            toml_dependencies[package_name] = package_version

    # Build requirements list from the merged toml data
    requirements_lines = []
    for name, value in toml_dependencies.items():
        if name.lower() == "python":
            continue
        req = _dep_value_to_requirement(name, value)
        if req:
            requirements_lines.append(req)

    requirements_path = os.path.join(venv_info.root, "requirements_main.txt")
    with open(requirements_path, "w") as stream:
        stream.write("\n".join(requirements_lines) + "\n")

    return_code = run_subprocess(
        [
            uv_bin, "pip", "install",
            "-r", requirements_path,
        ],
        venv_info=venv_info,
    )
    if return_code != 0:
        raise RuntimeError(f"Preparation of {venv_info.venv_path} failed!")

    runtime_root = os.path.join(venv_info.root, "runtime")
    os.makedirs(runtime_root, exist_ok=True)
    _install_runtime_dependencies(
        runtime_dependencies,
        runtime_root,
        uv_bin,
        venv_info,
    )
    if PLATFORM_NAME == "windows":
        runtime_site_packages = os.path.join(
            runtime_root, "Lib", "site-packages"
        )
    else:
        lib_dir = os.path.join(runtime_root, "lib")
        # linux and macos create python{x}.{y} subfolder (should create
        #   only one)
        runtime_site_packages = os.path.join(
            lib_dir, f"python{venv_info.python_version[:3]}", "site-packages"
        )
        # Fill correct path only if exists
        if os.path.exists(lib_dir):
            python_subdirs = list(os.listdir(lib_dir))
            if python_subdirs:
                python_subdir = python_subdirs[0]
                runtime_site_packages = os.path.join(
                    lib_dir, python_subdir, "site-packages"
                )

    return runtime_site_packages, installed_installer_runtime_deps


def _dep_value_to_requirement(name: str, value) -> Optional[str]:
    """Convert a Poetry-style dep entry to a PEP 508 requirement string."""
    from .custom_solver import _dep_to_requirement
    return _dep_to_requirement(name, value)


def _install_runtime_dependencies(
    runtime_dependencies: dict[str, str],
    runtime_root: str,
    uv_bin: str,
    venv_info: VenvInfo,
):
    """Install runtime dependencies to a custom prefix directory.

    Args:
        runtime_dependencies (dict[str, str]): Runtime dependencies with
            resolved exact versions.
        runtime_root (str): Path where runtime dependencies should be installed.
        uv_bin (str): Path to the uv executable.
        venv_info: Venv metadata returned by prepare_new_venv.

    """
    requirements_lines = []
    for package_name, package_version in runtime_dependencies.items():
        if not package_version:
            requirements_lines.append(package_name)
            continue
        parsed_version: VersionConstraint = parse_constraint(package_version)
        if parsed_version.is_any():
            package_version = ""
        elif parsed_version.is_simple():
            package_version = f"=={parsed_version.min}"
        else:
            parts = []
            if parsed_version.min is not None:
                op = ">=" if parsed_version.include_min else ">"
                parts.append(f"{op}{parsed_version.min}")
            if parsed_version.max is not None:
                op = "<=" if parsed_version.include_max else "<"
                parts.append(f"{op}{parsed_version.max}")
            package_version = ",".join(parts)

        requirements_lines.append(f"{package_name}{package_version}")

    requirements_path = os.path.join(runtime_root, "requirements.txt")
    with open(requirements_path, "w") as stream:
        stream.write("\n".join(requirements_lines) + "\n")

    run_subprocess(
        [
            uv_bin, "pip", "install",
            "-r", requirements_path,
            "--no-deps",
            "--prefix", str(runtime_root),
        ],
        venv_info=venv_info,
    )


def _convert_url_constraints(full_toml_data):
    """Converts string occurences of "git+https" to dict required by Poetry"""
    dependency_keys = ["dependencies"]
    for key in dependency_keys:
        dependencies = full_toml_data["tool"]["poetry"].get(key)
        if not dependencies:
            continue
        for dependency, dep_version in dependencies.items():
            if isinstance(dep_version, dict):
                dependencies[dependency] = dep_version
                continue

            # TODO this is maybe not needed anymore
            #   Only source of git+https should be from installer which was
            #   created using pip freeze.
            if not _is_url_constraint(dep_version):
                continue

            revision = None
            if "@" in dep_version:
                parts = dep_version.split("@")
                dep_version = parts.pop(0)
                revision = "@".join(parts)

            if dep_version.startswith("http"):
                dependencies[dependency] = {"url": dep_version}
                continue

            if "git+" in dep_version:
                dep_version = dep_version.replace("git+", "")
                dependencies[dependency] = {"git": dep_version}
                continue

            if revision:
                dependencies[dependency]["rev"] = revision


def lock_to_toml_data(lock_path):
    """Create toml file with explicit version from lock file.

    Should be used to compare addon venv with client venv and purge existing
    libraries.

    Args:
        lock_path (str): path to base lock file (from build)
    Returns:
        (dict): dictionary representation of toml data with explicit library
            versions
    Raises:
        (FileNotFound)
    """

    if not os.path.exists(lock_path):
        raise ValueError(
            f"{lock_path} doesn't exist. Provide path to real toml."
        )

    with open(lock_path) as fp:
        parsed = toml.load(fp)

    dependencies = {
        package_info["name"]: package_info["version"]
        for package_info in parsed["package"]
    }

    return {"tool": {"poetry": {"dependencies": dependencies}}}


def remove_existing_from_venv(
    venv_info,
    installer,
    installed_installer_runtime_deps
):
    """Loop through calculated addon venv and remove already installed libs.

    Args:
        venv_info: Venv metadata returned by prepare_new_venv.
        installer (dict[str, Any]): installer data from server.
        installed_installer_runtime_deps (set[str]): Installed runtime
            dependencies.

    Returns:
        (set) of folder/file paths that were removed from addon venv, used only
            for testing
    """

    uv_bin = _find_uv()

    packages = sorted(
        # Fix 'Babel' -> 'babel'  # TODO fix in ayon-launcher
        "babel" if p == "Babel" else p
        for p in set(installer["pythonModules"])
        | set(installed_installer_runtime_deps)
    )

    if not packages:
        return

    print("Removing packages from venv")
    for package_name in packages:
        print(f"- {package_name}")

    run_subprocess(
        [uv_bin, "pip", "uninstall"] + packages,
        venv_info=venv_info,
    )


def zip_venv(venv_folder, runtime_site_packages, zip_filepath):
    """Zips newly created venv to single .zip file."""

    site_packages_roots = get_venv_site_packages(venv_folder)
    with ZipFileLongPaths(zip_filepath, "w", zipfile.ZIP_DEFLATED) as zipf:
        for site_packages_root in site_packages_roots:
            sp_root_len_start = len(site_packages_root) + 1
            for root, _, filenames in os.walk(site_packages_root):
                # Care only about files
                if not filenames:
                    continue

                # Skip __pycache__ folders
                if "__pycache__" in root:
                    continue

                dst_root = "dependencies"
                if len(root) > sp_root_len_start:
                    dst_root = os.path.join(dst_root, root[sp_root_len_start:])

                for filename in filenames:
                    src_path = os.path.join(root, filename)
                    dst_path = os.path.join(dst_root, filename)
                    zipf.write(src_path, dst_path)

        zip_runtime_root = "runtime"
        for root, _, filenames in os.walk(runtime_site_packages):
            # Care only about files
            if not filenames:
                continue

            dst_root = zip_runtime_root
            if root != runtime_site_packages:
                dst_root = os.path.join(
                    dst_root, root[len(runtime_site_packages) + 1:]
                )

            for filename in filenames:
                src_path = os.path.join(root, filename)
                dst_path = os.path.join(dst_root, filename)
                zipf.write(src_path, dst_path)


def prepare_zip_venv(venv_path, runtime_site_packages, output_root):
    """Handles creation of zipped venv.

    Args:
        venv_path (str): Path to created venv.
        runtime_site_packages (str): Path to runtime dependencies.
        output_root (str): Temp folder path.

    Returns:
        (str) path to zipped venv
    """
    start = time.time()
    basename = create_dependency_package_basename()
    if DISTRO:
        basename += f"-{DISTRO}"
    basename += f"-{ARCH}"
    zip_file_name = f"{basename}.zip"
    venv_zip_path = os.path.join(output_root, zip_file_name)
    print(f"Zipping new package to {venv_zip_path}...")
    zip_venv(venv_path, runtime_site_packages, venv_zip_path)
    print(f"Zip created! ({time.time() - start:.2f}s)")

    return venv_zip_path


def get_applicable_package(
    con: ayon_api.ServerAPI, new_toml: dict[str, Any]
) -> Union[dict[str, Any], None]:
    """Compares existing dependency packages to find matching.

    One dep package could contain same versions of python dependencies for
    different versions of addons (eg. no change in dependency, but change in
    functionality)

    Only packages with the same platform tag as this machine are used
        (same platform, distribution and arch). Packages without
        distribution or arch (older servers) are not reused because it is
        not known on which variant they were created.

    Args:
        con (ayon_api.ServerApi): Connection to AYON server.
        new_toml (dict[str, Any]): Data of regular pyproject.toml file.

    Returns:
        Union[dict[str, Any], None]: Data of matching package.
    """

    toml_python_packages = dict(
        sorted(new_toml["tool"]["poetry"]["dependencies"].items())
    )
    for package in con.get_dependency_packages()["packages"]:
        if get_item_platform_tag(package) != PLATFORM_TAG:
            continue
        package_python_packages = dict(sorted(
            package["pythonModules"].items())
        )
        if toml_python_packages == package_python_packages:
            return package


def get_python_modules(venv_path: str) -> dict[str, str]:
    """Uses pip freeze to get installed libraries from `venv_path`.

    Args:
        venv_path (str): absolute path to created dependency package already
            with removed libraries from installer package

    Returns:
        dict[str, str] {'acre': '1.0.0',...}
    """

    uv_bin = _find_uv()

    process: subprocess.Popen = subprocess.Popen(
        [uv_bin, "pip", "freeze", "--no-color"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.path.dirname(venv_path),
    )
    _stdout, _stderr = process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"Failed to freeze pip packages.")

    packages = {}
    for line in _stdout.decode("utf-8").split("\n"):
        line = line.strip()
        if not line:
            continue

        match = re.match(r"^(.+?)(?:==|>=|<=|~=|!=|@)(.+)$", line)
        if match:
            package_name, package_version = match.groups()
            packages[package_name.rstrip()] = package_version.lstrip()
        else:
            packages[line] = None

    print("Installed python modules:")
    for package in sorted(packages):
        print(f"  - {package}")

    return packages


def calculate_hash(filepath):
    """Calculate sha256 hash of file.

    Args:
        filepath (str): Path to a file.

    Returns:
        str: File sha256 hashs.
    """

    checksum = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def prepare_package_data(
    venv_zip_path: str,
    python_version: str,
    addons: dict[str, str],
    installer_version: str,
    runtime_dependencies: dict[str, str],
) -> dict[str, Any]:
    """Creates package data for server.

    All data in output are used to call 'create_dependency_package'.

    Args:
        venv_zip_path (str): Local path to zipped venv.
        bundle (Bundle): Bundle object with all data.
        runtime_dependencies (dict[str, str]): Runtime dependencies with
            requested versions.

    Returns:
        dict[str, Any]: Dependency package information.
    """

    venv_path = os.path.join(os.path.dirname(venv_zip_path), ".venv")
    python_modules = get_python_modules(venv_path)
    # Runtime dependencies do not have special key
    python_modules.update(runtime_dependencies)

    package_name = os.path.basename(venv_zip_path)
    checksum = calculate_hash(venv_zip_path)

    return {
        "filename": package_name,
        "distro_short": DISTRO,
        "arch": ARCH,
        "python_version": python_version,
        "python_modules": python_modules,
        "source_addons": copy.deepcopy(addons),
        "installer_version": installer_version,
        "checksum": checksum,
        "checksum_algorithm": "sha256",
        "file_size": os.stat(venv_zip_path).st_size,
        "platform_name": PLATFORM_NAME,
    }


def stored_package_to_dir(
    output_dir: str,
    venv_zip_path: str,
    package_data: dict[str, Any],
    bundle_name: Optional[str] = None,
):
    """Store dependency package to output directory.

    A json file with dependency package information is created and stored
    next to the dependency package file (replaced extension with .json).

    Bundle name is added to dependency package before saving.

    Args:
        output_dir (str): Path where dependency package will be stored.
        venv_zip_path (str): Local path to zipped venv.
        package_data (dict[str, Any]): Dependency package information.
        bundle_name (Optional[str]): Bundle name.
    """

    if not os.path.exists(output_dir):
        os.makedirs(output_dir)

    new_package_data = copy.deepcopy(package_data)
    # Change data to match server requirements
    new_package_data["platform"] = new_package_data.pop("platform_name")
    new_package_data["size"] = new_package_data.pop("file_size")
    # Add bundle name as information
    if bundle_name:
        new_package_data["bundle_name"] = bundle_name

    filename = new_package_data["filename"]
    output_path = os.path.join(output_dir, filename)
    shutil.copy(venv_zip_path, output_path)
    metadata_path = output_path + ".json"
    with open(metadata_path, "w") as stream:
        json.dump(new_package_data, stream, indent=4)


def upload_to_server(con, venv_zip_path, package_data):
    """Creates and uploads package on the server

    Args:
        con (ayon_api.ServerAPI): Connection to server.
        venv_zip_path (str): Local path to zipped venv.
        package_data (dict[str, Any]): Package information.

    Returns:
        str: Package name.
    """
    start = time.time()
    print("Uploading package to server...")
    # Create the body directly because 'create_dependency_package'
    #   of older ayon-python-api does not support 'distroShort' and 'arch'.
    # Servers that do not support the fields ignore them.
    post_body = {
        "filename": package_data["filename"],
        "pythonModules": package_data["python_modules"],
        "sourceAddons": package_data["source_addons"],
        "installerVersion": package_data["installer_version"],
        "checksum": package_data["checksum"],
        "checksumAlgorithm": package_data["checksum_algorithm"],
        "size": package_data["file_size"],
        "platform": package_data["platform_name"],
        "arch": package_data["arch"],
    }
    if package_data["python_version"]:
        post_body["pythonVersion"] = package_data["python_version"]
    if package_data["distro_short"]:
        post_body["distroShort"] = package_data["distro_short"]

    response = con.post("desktop/dependencyPackages", **post_body)
    response.raise_for_status()
    con.upload_dependency_package(
        venv_zip_path,
        package_data["filename"]
    )
    print(f"Upload finished! ({time.time() - start:.2f}s)")


def update_bundle_with_package(con, bundle, package_data):
    """Assign `package_name` to `bundle`

    Package is assigned to platform tag key of the package
        (e.g. 'linux-rocky9-x86_64'). Plain platform key (e.g. 'linux'),
        used by older AYON launchers, is set only if it is empty or if it
        points to a package with the same platform tag.

    Servers without support of platform variants get only plain platform
        key.

    Args:
        con (ayon_api.ServerAPI)
        bundle (Bundle)
        package_data (dict[str, Any]): Created package data or package
            data from server.
    """

    package_name = package_data["filename"]
    print(
        f"Updating bundle '{bundle.name}' with"
        f" new package '{package_name}'..."
    )
    packages_by_filename = {
        package["filename"]: package
        for package in con.get_dependency_packages()["packages"]
    }
    package = packages_by_filename.get(package_name)
    if package is None:
        raise ValueError(
            f"Dependency package '{package_name}' was not found on server."
        )

    # Use current state of bundle, other workers might have changed
    #   dependency packages of other platform variants meanwhile
    current_bundle = get_bundles(con).get(bundle.name, bundle)
    dependency_packages = copy.deepcopy(current_bundle.dependency_packages)
    platform_name = package["platform"]
    if "platformTag" not in package:
        print(
            "Server does not support platform variants,"
            f" setting package only to '{platform_name}'."
        )
        dependency_packages[platform_name] = package_name
        con.update_bundle(bundle.name, dependency_packages=dependency_packages)
        return

    platform_tag = get_item_platform_tag(package)
    dependency_packages[platform_tag] = package_name

    # Backwards compatibility for launchers that use only plain platform key
    current_package = None
    current_filename = dependency_packages.get(platform_name)
    if current_filename:
        current_package = packages_by_filename.get(current_filename)

    if (
        current_package is None
        or get_item_platform_tag(current_package) == platform_tag
    ):
        dependency_packages[platform_name] = package_name
    else:
        print(
            f"Keeping '{current_filename}' for '{platform_name}',"
            " it was created for different platform variant."
        )
    con.update_bundle(bundle.name, dependency_packages=dependency_packages)


def is_file_deletable(filepath):
    """Can be file deleted.

    Args:
        filepath (str): Path to a file.

    Returns:
        bool: File can be removed.
    """

    file_dirname = os.path.dirname(filepath)
    if os.access(file_dirname, os.W_OK | os.X_OK):
        try:
            with open(filepath, "w"):
                pass
            return True
        except OSError:
            pass

    return False


def get_runtime_dependencies(
    runtime_site_packages: str, venv_info: VenvInfo
) -> dict[str, str]:
    script_path = os.path.join(PACKAGE_ROOT, "_runtime_deps.py")

    with tempfile.NamedTemporaryFile(
        prefix="ayon_dep_runtime", suffix=".json", delete=False
    ) as tmp:
        output_path = tmp.name

    with open(output_path, "w") as stream:
        json.dump(
            {"runtime_site_packages": runtime_site_packages},
            stream
        )

    try:
        subprocess.run(
            [venv_info.executable_path, script_path, output_path],
            cwd=venv_info.root,
            check=True,
        )
        with open(output_path) as stream:
            data = json.load(stream)
        return data["runtime_dependencies"]

    finally:
        os.remove(output_path)


def _remove_tmpdir(tmpdir):
    """Safer removement of temp directory.

    Notes:
        @iLLiCiTiT Function was created because I've hit issues with
            'shutil.rmtree' on tmpdir -> lead to many un-cleared temp dirs.

    Args:
        tmpdir (str): Path to temp directory.
    """

    failed = []
    if not os.path.exists(tmpdir):
        return failed

    filepaths = set()
    for root, dirnames, filenames in os.walk(tmpdir):
        for filename in filenames:
            filepaths.add(os.path.join(root, filename))

    remove_queue = collections.deque()
    for filepath in filepaths:
        remove_queue.append((filepath, 0))

    while remove_queue:
        (filepath, attempt) = remove_queue.popleft()
        try:
            os.remove(filepath)
        except OSError:
            if attempt > 3:
                failed.append(filepath)
            else:
                remove_queue.append((filepath, attempt + 1))

    if not failed:
        shutil.rmtree(tmpdir)
    return failed


def _calculate_max_line(
    deps: dict[str, Any], runtime_deps: dict[str, Any]
) -> int:
    max_line = 0
    for key, value in itertools.chain(
        deps.items(), runtime_deps.items()
    ):
        base = f"- {key}"
        if not isinstance(value, dict):
            line = f"{base}  {value}"
            max_line = max(len(line), max_line)
            continue

        value_j = json.dumps(value, indent=2)
        j_lines = value_j.splitlines()
        base_l = len(base)
        first_line = j_lines.pop(0)
        _last_line = j_lines.pop(-1)
        max_line = max(base_l + 2 + len(first_line), max_line)

        for line in j_lines:
            length = 2 + len(line)
            if length > 77:
                return 77
            max_line = max(length, max_line)
    return max_line


def _print_dep_line(
    key: str, value: str | dict[str, Any], max_line: int
) -> None:
    base = f"- {key}"
    dif = max_line - len(base)
    if not isinstance(value, dict):
        value = str(value)
        print(f"│{base}{str(value).rjust(dif)}│")
        return

    value_j = json.dumps(value, indent=2)
    j_lines = value_j.splitlines()
    first_line = j_lines.pop(0)
    last_line = j_lines.pop(-1)
    j_dif = max_line - 2
    print(f"│{base} {first_line.ljust(dif - 1)}│")
    for line in j_lines:
        if len(line) < 77:
            print(f"│  {line.ljust(j_dif)}│")
        else:
            print(f"│  {line}")
    print(f"│  {last_line.ljust(j_dif)}│")


def _print_installer_data(installer: dict[str, Any]) -> None:
    if not installer:
        print("!!! No installer data found !!!")
        return

    deps = installer["pythonModules"]
    runtime_deps = installer["runtimePythonModules"]

    version = installer["version"]
    label = f"AYON launcher {version}"
    dep_label = "Dependencies:"
    runtime_dep_label = "Runtime Dependencies:"
    max_line = max(len(runtime_dep_label), len(label))

    max_line = max(_calculate_max_line(deps, runtime_deps), max_line)

    sep_mid = max_line * "─"
    print(f"┌{sep_mid}┐")
    print(f"│{label.ljust(max_line)}│")
    sep = f"│{sep_mid}│"
    print(sep)
    _print_dep_line("Python", installer["pythonVersion"], max_line)

    if deps:
        print(sep)
        print(f"│{dep_label.ljust(max_line)}│")
        for key, value in deps.items():
            _print_dep_line(key, value, max_line)

    if runtime_deps:
        print(sep)
        print(f"│{runtime_dep_label.ljust(max_line)}│")
        for key, value in runtime_deps.items():
            _print_dep_line(key, value, max_line)

    print(f"└{sep_mid}┘")


def _print_addons_data(
    addons: dict[str, dict[str, Any]],
    python_version: Optional[str] = None,
) -> None:
    dep_label = "Dependencies:"
    runtime_dep_label = "Runtime Dependencies:"

    for toml_data in addons.values():
        addon_name = toml_data["addon_name"]
        addon_version = toml_data["addon_version"]

        addon_title = f"{addon_name} {addon_version}"
        runtime_deps = get_toml_runtime_dependencies(
            toml_data, python_version
        )
        deps = get_toml_dependencies(toml_data)
        if not runtime_deps and not deps:
            continue
        if not runtime_deps:
            runtime_deps = {}

        if not deps:
            deps = {}

        max_line = max(len(runtime_dep_label), len(addon_title))
        max_line = max(_calculate_max_line(deps, runtime_deps), max_line)

        sep_mid = max_line * "─"
        print(f"┌{sep_mid}┐")
        print(f"│{addon_title.ljust(max_line)}│")
        sep = f"│{sep_mid}│"
        if deps:
            print(sep)
            print(f"│{dep_label.ljust(max_line)}│")
            for key, value in deps.items():
                _print_dep_line(key, value, max_line)

        if runtime_deps:
            print(sep)
            print(f"│{runtime_dep_label.ljust(max_line)}│")
            for key, value in runtime_deps.items():
                _print_dep_line(key, value, max_line)

        print(f"└{sep_mid}┘")


def _create_bundle_package(
    bundle_name: str,
    con: ayon_api.ServerAPI,
    skip_upload: bool,
    output_root: str,
    destination_root: Optional[str] = None,
) -> Optional[str]:
    validate_platform_identity()
    print(f"Creating dependency package for '{PLATFORM_TAG}'.")

    bundles_by_name = get_bundles(con)

    bundle = bundles_by_name.get(bundle_name)
    if not bundle:
        raise ValueError(f"{bundle_name} not present on the server.")

    bundle_addons_toml = get_bundle_addons_tomls(con, bundle)

    # Installer is not set, dependency package cannot be created
    if bundle.installer_version is None:
        print(f"Bundle '{bundle.name}' does not have set installer.")
        return None

    installer = find_installer_by_name(
        con, bundle_name, bundle.installer_version
    )

    installer_toml_data = get_installer_toml(installer)

    _print_installer_data(installer)
    _print_addons_data(bundle_addons_toml, installer["pythonVersion"])

    full_toml_data = get_full_toml(
        installer_toml_data,
        bundle_addons_toml,
    )
    venv_info: VenvInfo = prepare_new_venv(
        output_root, installer["pythonVersion"]
    )

    solve_dependencies(full_toml_data, venv_info)

    applicable_package = get_applicable_package(con, full_toml_data)
    if applicable_package:
        update_bundle_with_package(con, bundle, applicable_package)
        return applicable_package["filename"]

    package_data, venv_zip_path = _create_package(
        installer,
        bundle.addons,
        bundle_addons_toml,
        output_root,
        venv_info=venv_info,
        full_toml_data=full_toml_data,
    )

    if destination_root:
        stored_package_to_dir(
            destination_root,
            venv_zip_path,
            package_data,
            bundle_name=bundle.name,
        )

    if not skip_upload:
        upload_to_server(con, venv_zip_path, package_data)
        update_bundle_with_package(con, bundle, package_data)

    return package_data["filename"]


def _create_package(
    installer: dict[str, Any],
    addons: dict[str, str],
    bundle_addons_toml: dict[str, Any],
    output_root: str,
    *,
    venv_info: VenvInfo | None = None,
    full_toml_data: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    validate_platform_identity()
    if venv_info is None:
        venv_info = prepare_new_venv(
            output_root,
            installer["pythonVersion"],
        )

    if full_toml_data is None:
        installer_toml_data = get_installer_toml(installer)
        full_toml_data = get_full_toml(
            installer_toml_data,
            bundle_addons_toml,
        )
        solve_dependencies(full_toml_data, venv_info)

    (
        runtime_site_packages,
        installed_installer_runtime_deps
    ) = install_dependencies(
        full_toml_data,
        installer,
        venv_info,
    )

    # remove already distributed libraries from addons specific venv
    remove_existing_from_venv(
        venv_info,
        installer,
        installed_installer_runtime_deps
    )
    runtime_dependencies = get_runtime_dependencies(
        runtime_site_packages, venv_info
    )

    venv_zip_path = prepare_zip_venv(
        venv_info.venv_path,
        runtime_site_packages,
        output_root,
    )

    package_data = prepare_package_data(
        venv_zip_path,
        venv_info.python_version,
        addons,
        installer["version"],
        runtime_dependencies,
    )

    return package_data, venv_zip_path


def create_bundle_package(
    bundle_name: str,
    con: Optional[ayon_api.ServerAPI] = None,
    output_dir: Optional[str] = None,
    skip_upload: bool = False,
) -> Optional[str]:
    """Pulls all active addons info from server and create dependency package.

    1. Takes base (installer) pyproject.toml, and adds tomls from addons
        pyproject.toml (if available).
    2. Builds new venv with dependencies only for addons (dependencies already
        present in build are filtered out).
    3. Uploads zipped venv to server and set it to bundle.

    Args:
        bundle_name (str): Name of bundle for which is package created.
        con (Optional[ayon_api.ServerAPI]): Prepared server API object.
        output_dir (Optional[str]): Path to directory where package will be
            created.
        skip_upload (bool): Skip upload to server. Default: False.
    
    Returns:
        Optional[str]: Package path.

    """
    # create resolved venv based on distributed venv with Desktop + activated
    # addons
    tmpdir = os.path.realpath(tempfile.mkdtemp(prefix="ayon_dep-package"))
    print(
        f">>> Creating processing directory {tmpdir} for {bundle_name}"
    )

    try:
        if con is None:
            con = ayon_api.get_server_api_connection()
        return _create_bundle_package(
            bundle_name, con, skip_upload, tmpdir, output_dir
        )

    finally:
        print(f">>> Cleaning up processing directory {tmpdir}")
        failed_paths = _remove_tmpdir(tmpdir)
        if failed_paths:
            print(f"Failed to cleanup tempdir: {tmpdir}")
            print("\n".join(sorted(failed_paths)))


def create_package(
    installer: dict[str, Any],
    addons: dict[str, str],
    bundle_addons_toml: dict[str, Any],
    output_dir: str,
) -> None:
    """Create dependency package using only data.
    
    Args:
        installer (dict[str, Any]): Installer data.
        addons (dict[str, str]): Addons data.
        bundle_addons_toml (dict[str, Any]): Bundle addons toml data.
        output_dir (str): Path where zip with a metadata file will be stored.

    """
    tmpdir = os.path.realpath(tempfile.mkdtemp(prefix="ayon_dep-package"))
    try:
        package_data, venv_zip_path = _create_package(
            installer, addons, bundle_addons_toml, tmpdir
        )
        stored_package_to_dir(
            output_dir,
            venv_zip_path,
            package_data,
        )

    finally:
        print(f">>> Cleaning up processing directory {tmpdir}")
        failed_paths = _remove_tmpdir(tmpdir)
        if failed_paths:
            print(f"Failed to cleanup tempdir: {tmpdir}")
            print("\n".join(sorted(failed_paths)))
