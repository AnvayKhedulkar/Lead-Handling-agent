"""Convert common Markdown formatting to WhatsApp-friendly plain text.
Keep ordinary lines and paragraph breaks intact.
"""

import re


def to_whatsapp(text: str) -> str:
    lines = []
    source_lines = text.splitlines()
    in_table = False
    for index, line in enumerate(source_lines):
        stripped = line.strip()
        if "|" not in stripped:
            in_table = False
        if stripped.startswith(("```", "~~~")):
            continue
        if re.fullmatch(r"#{1,6}\s+.+", stripped):
            heading = stripped.split(maxsplit=1)[1]
            heading = re.sub(r"\*\*(.+?)\*\*", r"\1", heading)
            line = f"*{heading}*"
        elif "|" in stripped:
            if in_table and _is_table_separator(stripped):
                continue
            next_line = source_lines[index + 1] if index + 1 < len(source_lines) else ""
            in_table = in_table or _is_table_separator(next_line)
            if in_table:
                cells = [cell.strip() for cell in stripped.strip("|").split("|")]
                line = "- " + " | ".join(cells)
        lines.append(re.sub(r"\*\*(.+?)\*\*", r"*\1*", line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _is_table_separator(line: str) -> bool:
    cells = line.strip().strip("|").split("|")
    return len(cells) > 1 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in cells)
