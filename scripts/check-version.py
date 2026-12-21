"""Check Orbit's product version, optionally against a release tag."""

import argparse
import json
import re
import tomllib
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require a dated changelog entry matching this tag")
    args = parser.parse_args()

    with (ROOT / "backend/pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        parser.error(f"Invalid backend product version: {version!r}")

    frontend = ROOT / "frontend"
    package = json.loads((frontend / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((frontend / "package-lock.json").read_text(encoding="utf-8"))
    for field, actual in (
        ("package.json version", package["version"]),
        ("package-lock.json version", lock["version"]),
        ("package-lock.json root package version", lock["packages"][""]["version"]),
    ):
        if actual != version:
            parser.error(f"frontend/{field}: expected {version}, got {actual!r}")

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = next((line for line in changelog.splitlines() if line.startswith("## ")), "")
    prefix = f"## [{version}] - "
    if not heading.startswith(prefix):
        parser.error(f"Expected first changelog heading to start with {prefix!r}")
    status = heading.removeprefix(prefix)
    if status != "Unreleased":
        try:
            released = date.fromisoformat(status)
        except ValueError:
            parser.error(f"Invalid changelog release date: {status!r}")
        if released.isoformat() != status:
            parser.error("Use YYYY-MM-DD for the release date")

    if args.tag is not None:
        if args.tag != f"v{version}":
            parser.error(f"Expected tag v{version}, got {args.tag!r}")
        if status == "Unreleased":
            parser.error("Cannot release an Unreleased changelog entry")
    print(f"Orbit {version} ({status})")


if __name__ == "__main__":
    main()
