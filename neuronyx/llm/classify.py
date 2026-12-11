"""Decide whether a request is a coding task (-> Qwen Coder) or general (-> Gemma).

Stage 1 is a deterministic scorer over word tokens and code-shaped lines (no
regex). Clear cases are decided immediately; ambiguous ones can be settled by a
one-word answer from the general model (cached in Redis per text hash).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from ..core.text import phrase_tuple, words

STRONG_PHRASES = [
    phrase_tuple(p)
    for p in (
        "write a function", "write code", "write a script", "write a program", "fix this code", "fix my code",
        "fix the bug", "debug", "stack trace", "traceback", "refactor", "unit test", "unit tests", "code review",
        "compile error", "compiler error", "syntax error", "runtime error", "segmentation fault", "null pointer",
        "regular expression", "sql query", "api endpoint", "time complexity", "data structure", "pull request",
        "git commit", "merge conflict", "dockerfile", "docker compose", "kubernetes", "bash script", "shell script",
        "powershell script", "type error", "typeerror", "valueerror", "keyerror", "indexerror", "exception thrown",
        "stack overflow", "leetcode", "big o", "source code", "codebase", "this code", "my code", "the code",
        "pseudo code", "pseudocode", "programming", "boilerplate", "linked list", "binary tree", "hash map",
        "rest api", "graphql", "json schema", "web scraper", "cli tool", "npm install", "pip install", "cargo build",
        "one-liner", "one liner", "oneliner", "code snippet", "snippet", "shell command", "bash command", "cron expression",
    )
]
BUILD_VERBS = frozenset(
    {"write", "create", "implement", "build", "generate", "fix", "debug", "refactor", "optimize", "optimise", "convert",
     "translate", "port", "code", "program", "parse", "scrape", "automate", "test", "deploy", "compile", "lint"}
)
LANG_WORDS = frozenset(
    {
        "python", "javascript", "typescript", "java", "kotlin", "swift", "golang", "rust", "php", "ruby", "scala",
        "haskell", "perl", "lua", "dart", "flutter", "react", "vue", "angular", "svelte", "django", "flask",
        "fastapi", "express", "nodejs", "node", "html", "css", "tailwind", "sql", "postgres", "postgresql", "mysql",
        "sqlite", "mongodb", "redis", "pandas", "numpy", "pytorch", "tensorflow", "c++", "cpp", "csharp", "c#",
        "jsx", "tsx", "wasm", "assembly", "verilog", "vhdl", "matlab", "regex", "jquery", "bash", "zsh",
    }
)
CODE_WORDS = frozenset(
    {
        "function", "functions", "method", "variable", "variables", "compile", "compiler", "debugging", "bug",
        "bugs", "algorithm", "algorithms", "recursion", "recursive", "async", "await", "api", "endpoint",
        "repository", "repo", "deploy", "backend", "frontend", "script", "scripts", "coding", "code", "program",
        "syntax", "class", "classes", "object", "array", "loop", "parse", "parser", "query", "schema", "lint",
        "unittest", "pytest", "jest", "module", "package", "library", "framework", "runtime", "stdout", "stderr",
    }
)
CODE_TOKENS = (
    "def ", "class ", "import ", "return ", "function ", "const ", "let ", "var ", "=>", "#include", "public static",
    "console.log", "print(", "printf(", "select ", "insert into", "create table", "fn ", "func ", "package ",
    "->", "::", "lambda", "async def", "await ", "elif ", "else:", "try:", "except ", "catch (", "throw new",
    "</div>", "/>", "#!/", "$ ", ">>> ",
)
FILE_EXTENSIONS = (
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".cpp", ".cc", ".rs", ".go", ".rb", ".php", ".cs", ".sql",
    ".html", ".css", ".json", ".yaml", ".yml", ".toml", ".sh", ".ps1", ".kt", ".swift", ".ipynb", ".dockerfile",
)


@dataclass(frozen=True, slots=True)
class Classification:
    route: str  # code | general
    score: int
    confident: bool


def _code_line(line: str) -> bool:
    stripped = line.strip()
    if len(stripped) < 2:
        return False
    if stripped.endswith((";", "{", "}", "):", "];", "),")):
        return True
    if line.startswith(("    ", "\t")) and any(ch in stripped for ch in "=(){}[];:"):
        return True
    lowered = stripped.lower()
    return lowered.startswith(("def ", "class ", "import ", "from ", "return ", "if (", "for (", "while (", "#include", "public ", "private ", "const ", "let ", "var ", "func ", "fn "))


def score_text(text: str) -> int:
    score = 0
    lowered = text.lower()
    if "```" in text:
        score += 6
    tokens = words(text)
    token_set = set(tokens)
    strong = sum(1 for phrase in STRONG_PHRASES if _contains(tokens, phrase))
    score += min(6, strong * 3)
    langs = sum(1 for word in LANG_WORDS if word in token_set or (not word.isalnum() and word in lowered))
    score += min(4, langs * 2)
    if langs and token_set & BUILD_VERBS:
        score += 3  # "write a python one-liner", "fix my sql" - a language plus a build verb is a coding task
    code_words = sum(1 for word in CODE_WORDS if word in token_set)
    score += min(3, code_words)
    hits = sum(1 for token in CODE_TOKENS if token in lowered)
    score += min(4, hits)
    if any(ext in lowered for ext in FILE_EXTENSIONS):
        score += 2
    lines = [line for line in text.split("\n") if line.strip()]
    if len(lines) >= 3:
        ratio = sum(1 for line in lines if _code_line(line)) / len(lines)
        if ratio >= 0.4:
            score += 5
        elif ratio >= 0.2:
            score += 2
    return score


def _contains(tokens: list[str], phrase: tuple[str, ...]) -> bool:
    size = len(phrase)
    if not size:
        return False
    first = phrase[0]
    for index in range(len(tokens) - size + 1):
        if tokens[index] == first and tuple(tokens[index : index + size]) == phrase:
            return True
    return False


def classify_text(text: str) -> Classification:
    score = score_text(text)
    if score >= 6:
        return Classification("code", score, True)
    if score <= 2:
        return Classification("general", score, True)
    return Classification("code" if score >= 4 else "general", score, False)


def cache_key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


ROUTER_SYSTEM = (
    "You are a request router. Decide if the user's message needs a programming specialist. "
    "Answer with exactly one word: CODE if it asks to write, read, review, debug, explain or design source code, "
    "scripts, SQL, configs or software; otherwise CHAT. TASK_ID: route_classify"
)
