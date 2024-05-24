#!/usr/bin/env python3
"""Validates scripts or builds addons with the Arma Reforger Workbench.

Examples:
    python tools/workbench.py validate
    python tools/workbench.py build --game-dir C:/reforger --tools-dir C:/tools
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
STEAM_DIR = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"), "Steam/steamapps/common")

PROJECT_FILE_NAMES = {"release": "addon.gproj", "dev": "dev.gproj"}
COMMON_ARGS = [
    "-enableWARP",
    "-exitAfterInit",
    "-noThrow",
    "-noSound",
    "-scriptAuthorizeAll",
    "-disableCrashReport",
    "-VMErrorMode", "fatal",
]


class WorkbenchError(Exception):
    """An error that is reported to the user without a traceback."""


class Workbench:
    def __init__(self, game_dir: Path, tools_dir: Path):
        self.exe = tools_dir.resolve() / "Workbench/ArmaReforgerWorkbenchSteamDiag.exe"
        game_addons_dir = game_dir.resolve() / "addons"

        for path in (self.exe, game_addons_dir):
            if not path.exists():
                raise WorkbenchError(f"Not found: {path} (check --game-dir and --tools-dir)")

        self.addons_dirs = f"{game_addons_dir},{REPO_DIR / 'addons'}"

    def run(self, *args: str) -> int:
        """Runs Workbench and returns its exit code."""
        command = [str(self.exe), *COMMON_ARGS, "-addonsDir", self.addons_dirs, *args]
        exit_code = subprocess.run(command).returncode
        # Windows exit codes are reported as unsigned, but Workbench uses -1
        return exit_code - 2**32 if exit_code >= 2**31 else exit_code


def read_project_property(project_file: Path, name: str) -> str:
    """Reads a quoted property, such as ID or GUID, from a project file."""
    match = re.search(rf'^\s*{name} "([^"]+)"', project_file.read_text(encoding="utf-8-sig"), re.MULTILINE)
    if not match:
        raise WorkbenchError(f"No {name} found in {project_file}")
    return match.group(1)


def find_project_files(version: str) -> list:
    """Finds the project of every addon for the given version, which is release or dev."""
    addons_dir = REPO_DIR / "addons"
    project_files = sorted(addons_dir.rglob(PROJECT_FILE_NAMES[version]))
    if not project_files:
        raise WorkbenchError(f"No {version} addons found in {addons_dir}")
    return project_files


def read_script_errors(script_log: Path) -> dict:
    """Reads the script errors from a validation log, with the platforms that each of them occurs on."""
    errors = {}
    platform = None
    for line in script_log.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.search(r"Validating script for configuration (\w+)", line)
        if match:
            platform = match.group(1)
            continue

        match = re.search(r"\(E\): (.+\(\d+\): error: .+)", line)
        if match and platform:
            platforms = errors.setdefault(match.group(1), [])
            if platform not in platforms:
                platforms.append(platform)
    return errors


def print_script_errors(script_logs: list, project_files: list):
    """Prints the script errors from validation logs, with the addons that they are in."""
    errors = {}
    for script_log in script_logs:
        errors.update(read_script_errors(script_log))
    if not errors:
        print("No script errors found in the logs, see the profile folder for details")
        return

    failed_addon_ids = set()
    other_lines = []
    for error, platforms in errors.items():
        # Paths are relative to the addon, so look for the addons that have such a file
        script_path = error[:error.index("(")]
        addon_ids = [read_project_property(path, "ID") for path in project_files if (path.parent / script_path).exists()]
        if addon_ids:
            failed_addon_ids.update(addon_ids)
            print(f"  {' or '.join(addon_ids)} [{', '.join(platforms)}]: {error}")
        else:
            other_lines.append(f"  Not in an ACE addon [{', '.join(platforms)}]: {error}")

    # An error in an addon usually causes lots of unrelated errors in the scripts of the game
    if failed_addon_ids:
        if other_lines:
            print(f"  Hid {len(other_lines)} errors outside of the ACE addons, see the profile folder for details")
        print(f"❌ Addons with script errors: {', '.join(sorted(failed_addon_ids))}")
    else:
        print("\n".join(other_lines))


def validate(workbench: Workbench, output_dir: Path) -> bool:
    """Compiles the scripts of all addons for every platform.

    The release and dev versions contain the same scripts, so they shouldn't be loaded together.
    """
    success = True
    for version in PROJECT_FILE_NAMES:
        project_files = find_project_files(version)
        addon_guids = [read_project_property(project_file, "GUID") for project_file in project_files]
        profile_dir = output_dir / "profile" / f"validate_{version}"
        old_script_logs = set(profile_dir.glob("logs/*/script.log"))

        print(f"🔍 Validating {len(addon_guids)} {version} addons")
        exit_code = workbench.run(
            "-profile", str(profile_dir),
            "-wbSilent",
            "-wbModule=ScriptEditor",
            "-addons", ",".join(addon_guids),
            "-validate",
        )
        if exit_code != 0:
            print(f"❌ Failed to validate {version} addons (exit code {exit_code})")
            print_script_errors(sorted(set(profile_dir.glob("logs/*/script.log")) - old_script_logs), project_files)
            success = False
        else:
            print(f"✅ Successfully validated {version} addons")

    return success


def build(workbench: Workbench, output_dir: Path) -> bool:
    """Packs the release and dev version of every addon found in the addons folder."""
    project_files = [path for version in PROJECT_FILE_NAMES for path in find_project_files(version)]

    # Workbench creates the folder of each pack, but not its parent
    (output_dir / "pack").mkdir(parents=True, exist_ok=True)

    failed_addon_ids = []
    for project_file in project_files:
        addon_guid = read_project_property(project_file, "GUID")
        addon_id = read_project_property(project_file, "ID")
        pack_dir = output_dir / "pack" / addon_id

        print(f"🔨 Building {addon_id}")
        exit_code = workbench.run(
            "-profile", str(output_dir / "profile" / addon_id),
            "-wbModule=ResourceManager",
            "-addons", addon_guid,
            "-packAddon",
            "-packAddonDir", str(pack_dir),
        )

        if exit_code != 0:
            print(f"❌ Failed to build {addon_id} (exit code {exit_code})")
            failed_addon_ids.append(addon_id)
        elif not pack_dir.exists():
            print(f"❌ Failed to build {addon_id} (no pack was created)")
            failed_addon_ids.append(addon_id)
        else:
            print(f"✅ Successfully built {addon_id}")

    if failed_addon_ids:
        print(f"❌ Failed to build {len(failed_addon_ids)} of {len(project_files)} addons: {', '.join(failed_addon_ids)}")
    else:
        print(f"✅ Successfully built all {len(project_files)} addons")

    return not failed_addon_ids


def parse_args() -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--game-dir", type=Path, default=STEAM_DIR / "Arma Reforger",
                        help="install folder of Arma Reforger (default: %(default)s)")
    common.add_argument("--tools-dir", type=Path, default=STEAM_DIR / "Arma Reforger Tools",
                        help="install folder of Arma Reforger Tools (default: %(default)s)")
    common.add_argument("--output-dir", type=Path, default=REPO_DIR,
                        help="folder in which pack and profile are created (default: %(default)s)")

    parser = argparse.ArgumentParser(description="Validate scripts or build addons with the Arma Reforger Workbench.")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("validate", parents=[common], help="compile the scripts of all addons for every platform")
    actions.add_parser("build", parents=[common], help="pack the release and dev version of every addon")
    return parser.parse_args()


def main() -> int:
    # Redirected output on Windows defaults to a legacy code page without emojis
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    args = parse_args()
    try:
        workbench = Workbench(args.game_dir, args.tools_dir)
        # Path.resolve() keeps missing folders relative before Python 3.10, which Workbench misinterprets
        output_dir = Path(os.path.abspath(args.output_dir))
        if args.action == "validate":
            success = validate(workbench, output_dir)
        else:
            success = build(workbench, output_dir)
    except WorkbenchError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
