"""Models are obtained only through prepa.llm.ModelRegistry (see docs/llm.md).

If this test fails, ask the registry for a Role instead of building a provider client:
`ModelRegistry().get(Role.X)`. A new kind of job gets a new Role in prepa/llm/roles.py.
"""

import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "prepa"
CLIENTS = (
    "OpenRouterLLM",
    "OpenRouterSettings",
    "TutoringSummarySettings",
    "OllamaLLM",
    "OllamaSettings",
    "OpenAILLM",
    "OpenAISettings",
    "RateLimitFallbackLLM",
)
PATTERN = re.compile(r"\b(" + "|".join(CLIENTS) + r")\b")


def test_provider_clients_are_used_only_inside_llm_package():
    offenders = [
        f"{path.relative_to(SOURCE)}:{number}: {line.strip()}"
        for path in SOURCE.rglob("*.py")
        if path.parent.name != "llm"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if PATTERN.search(line)
    ]
    assert not offenders, "Use ModelRegistry roles instead:\n" + "\n".join(offenders)
