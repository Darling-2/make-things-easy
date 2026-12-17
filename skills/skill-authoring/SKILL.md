---
name: skill-authoring
description: Create and maintain Hermes skills with proper structure, frontmatter, and scaffolding.
version: "1.0"
author: agent-stack
tags:
  - skill
  - authoring
  - scaffolding
---

# skill-authoring

This skill provides tools and conventions for authoring Hermes skills.

## Structure

A skill directory contains:
- `SKILL.md` - This file with frontmatter metadata
- Optional `scaffold.py` - Script to bootstrap new skills
- Optional `scripts/` - Helper scripts
- Optional `references/` - Reference documentation
- Optional `templates/` - Template files

## Frontmatter Fields

| Field | Required | Description |
|-------|----------|-------------|
| name | Yes | Unique skill identifier (kebab-case) |
| description | Yes | One-line summary of what the skill does |
| version | No | Semantic version (default: "1.0") |
| author | No | Author name |
| tags | No | List of categorization tags |

## scaffold.py

The scaffold script creates a new skill directory with boilerplate:

```bash
python3 scaffold.py --name my-skill --description "Does something useful"
```

Options:
- `--name` - Skill name (required)
- `--description` - Skill description (required)
- `--target-dir` - Where to create the skill (default: current directory)
- `--help` - Show help and exit (exit code 0)