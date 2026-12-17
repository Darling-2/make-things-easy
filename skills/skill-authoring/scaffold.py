#!/usr/bin/env python3
"""Scaffold a new Hermes skill."""

import argparse
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create a new Hermes skill directory with boilerplate.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 scaffold.py --name my-skill --description "Does something useful"
  python3 scaffold.py -n my-skill -d "Does something" -t /path/to/skills
        """,
    )
    parser.add_argument(
        "-n", "--name",
        required=True,
        help="Skill name (kebab-case, required)",
    )
    parser.add_argument(
        "-d", "--description",
        required=True,
        help="One-line skill description (required)",
    )
    parser.add_argument(
        "-t", "--target-dir",
        default=".",
        help="Target directory to create skill in (default: current directory)",
    )
    parser.add_argument(
        "--version",
        default="1.0",
        help="Initial version (default: 1.0)",
    )
    parser.add_argument(
        "--author",
        default="",
        help="Author name (optional)",
    )
    parser.add_argument(
        "--tags",
        default="",
        help="Comma-separated tags (optional)",
    )

    args = parser.parse_args()

    # Validate name format
    if not args.name or not args.name.replace("-", "").replace("_", "").isalnum():
        parser.error("Skill name must be alphanumeric with hyphens/underscores only")

    target = Path(args.target_dir) / args.name
    if target.exists():
        parser.error(f"Directory {target} already exists")

    # Create skill directory
    target.mkdir(parents=True)

    # Prepare tags
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else []

    # Generate SKILL.md
    frontmatter = [
        "---",
        f"name: {args.name}",
        f'description: "{args.description}"',
        f'version: "{args.version}"',
    ]
    if args.author:
        frontmatter.append(f"author: {args.author}")
    if tags:
        frontmatter.append("tags:")
        for tag in tags:
            frontmatter.append(f"  - {tag}")
    frontmatter.append("---")

    skill_md = "\n".join(frontmatter) + "\n\n# " + args.name + "\n\n" + args.description + "\n"
    (target / "SKILL.md").write_text(skill_md)

    # Generate scaffold.py (copy of self, but we'll just create a minimal one)
    scaffold_py = '''#!/usr/bin/env python3
"""Scaffold a new Hermes skill."""

import argparse
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create a new Hermes skill directory with boilerplate.",
    )
    parser.add_argument("-n", "--name", required=True, help="Skill name (kebab-case)")
    parser.add_argument("-d", "--description", required=True, help="Skill description")
    parser.add_argument("-t", "--target-dir", default=".", help="Target directory")
    parser.add_argument("--version", default="1.0", help="Initial version")
    parser.add_argument("--author", default="", help="Author name")
    parser.add_argument("--tags", default="", help="Comma-separated tags")
    args = parser.parse_args()

    target = Path(args.target_dir) / args.name
    if target.exists():
        print(f"Error: {target} already exists", file=sys.stderr)
        return 1

    target.mkdir(parents=True)

    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else []

    lines = ["---", f"name: {args.name}", f'description: "{args.description}"', f'version: "{args.version}"']
    if args.author:
        lines.append(f"author: {args.author}")
    if tags:
        lines.append("tags:")
        for tag in tags:
            lines.append(f"  - {tag}")
    lines.append("---")

    content = "\\n".join(lines) + f"\\n\\n# {args.name}\\n\\n{args.description}\\n"
    (target / "SKILL.md").write_text(content)

    print(f"Created skill at {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
    (target / "scaffold.py").write_text(scaffold_py)
    (target / "scaffold.py").chmod(0o755)

    print(f"Created skill at {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())