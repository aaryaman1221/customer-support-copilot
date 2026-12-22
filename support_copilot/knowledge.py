import json
from datetime import date
from pathlib import Path

from .domain import Chunk


def load_knowledge(manifest: Path) -> dict[str, Chunk]:
    """Load version metadata and named Markdown sections from a local snapshot."""
    snapshot = json.loads(manifest.read_text(encoding="utf-8"))
    chunks: dict[str, Chunk] = {}
    root = manifest.parent.resolve()

    for article in snapshot["articles"]:
        content_path = (root / article["file"]).resolve()
        if not content_path.is_relative_to(root):
            raise ValueError(f"knowledge document outside snapshot: {article['file']}")
        sections = _read_sections(content_path)
        effective_from = date.fromisoformat(article["effective_from"])
        raw_end = article.get("effective_until")
        effective_until = date.fromisoformat(raw_end) if raw_end is not None else None
        if effective_until is not None and effective_until <= effective_from:
            raise ValueError(f"invalid effective dates: {content_path.name}")

        for section in article["sections"]:
            source_id = f"{article['id']}@{article['version']}#{section['id']}"
            if source_id in chunks:
                raise ValueError(f"duplicate knowledge source: {source_id}")
            heading = section["heading"]
            if heading not in sections or not sections[heading]:
                raise ValueError(f"missing or empty section {heading!r} in {content_path.name}")
            section_text = sections[heading]
            verbatim_reply = section.get("verbatim_reply")
            if verbatim_reply is not None and (
                not isinstance(verbatim_reply, str) or not verbatim_reply.strip()
                or verbatim_reply not in section_text
            ):
                raise ValueError(f"verbatim reply must quote its source section: {source_id}")
            fact = section.get("fact", {})
            chunks[source_id] = Chunk(
                source_id=source_id,
                title=article["title"],
                heading=heading,
                text=section_text,
                effective_from=effective_from,
                effective_until=effective_until,
                approved=article["status"] == "approved",
                plans=tuple(plan.casefold() for plan in section.get("plans", [])),
                fact_key=fact.get("key"),
                fact_value=fact.get("value"),
                verbatim_reply=verbatim_reply,
            )

    if not chunks:
        raise ValueError("knowledge snapshot contains no sections")
    return chunks


def _read_sections(path: Path) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    heading = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            if heading in sections:
                raise ValueError(f"duplicate heading {heading!r} in {path.name}")
            sections[heading] = []
        elif heading is not None:
            sections[heading].append(line)
    return {heading: "\n".join(lines).strip() for heading, lines in sections.items()}
