import re
from dataclasses import dataclass

from app.config.settings import BOOKING
from app.observability.redaction import redact


@dataclass(frozen=True)
class Document:
    id: str
    source: str
    section: str
    content: str
    metadata: dict

    @property
    def ref(self):
        return self.id


def documents() -> list[Document]:
    result = []
    for directory in ("docs", "incidents"):
        for path in sorted((BOOKING / directory).glob("*.md")):
            source = path.relative_to(BOOKING).as_posix()
            text = path.read_text()
            for section in re.finditer(r"(?ms)^#{1,6} (.+?)\n(.*?)(?=^#{1,6} |\Z)", text):
                line = text.count("\n", 0, section.start()) + 1
                result.append(Document(
                    f"{source}#L{line}", source, section[1], redact(section[0])[:3500],
                    {"start_line": line, "service": "booking-demo", "category": directory},
                ))
    return result


def tokens(value: str):
    return re.findall(r"[^\W_]+", value.lower())
