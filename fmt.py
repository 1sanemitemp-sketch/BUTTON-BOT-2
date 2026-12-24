"""Small text helpers shared by the manager bot and the admin panel (HTML parse mode)."""

import html


def chan_line(c: dict) -> str:
    """Channel name in bold, followed by its ID as tap-to-copy code."""
    name = html.escape(c.get("title") or "Unknown name")
    return f"<b>{name}</b> <code>{c['id']}</code>"


def chan_block(items, indent: str = "   ") -> str:
    """One channel per line, or a 'not set' marker."""
    if not items:
        return " ❌ not set"
    return "\n" + "\n".join(f"{indent}• {chan_line(c)}" for c in items)
