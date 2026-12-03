"""The intended use and its limits: the statements gxp/intended-use.md makes about the code (CHY-300).

A supplier document is finished when every statement has a place where it is
checked (CHY-298, comment of 11.11.2026). Most statements of the intended use
point at tests that exist for their own sake — the gate rules, the data class,
the placeholders. These are the ones that had no test, because nobody had said
them before:

  - which review levels let an output pass before a person decides, and which
    classifications ask for which level — written from votes.py into the
    document by scripts/gxp_docs.py, its words held here in both directions;
  - that no setting switches the review off;
  - what the product sends a model: nothing that would make it deterministic,
    nothing that would let it call a tool;
  - that the product trains no model: no training library among its
    dependencies, and the gateway called for chat completions only.

Each rule is shown firing on a case that breaks it, next to the case that
holds, so a scan that found nothing could not pass for a clean result.
"""
from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pytest

from api.config import Settings
from contexts.orchestration import votes
from core import completion
from scripts import gxp_docs

ROOT = Path(__file__).resolve().parents[1]


# ── the review levels (section 4.3) ───────────────────────────────────────────

class TestReviewLevels:
    @pytest.mark.req("REQ-PURPOSE-002")
    def test_every_level_has_its_words(self):
        levels = gxp_docs.purpose_texts()["levels"]
        assert list(levels) == list(votes.LEVELS)
        assert all(str(levels[level].get(lang) or "").strip()
                   for level in levels for lang in gxp_docs.LANGUAGES)

    @pytest.mark.req("REQ-PURPOSE-002")
    def test_a_level_of_the_code_without_words_is_refused(self, monkeypatch):
        levels = dict(gxp_docs.purpose_texts()["levels"])
        del levels["approver"]
        monkeypatch.setattr(gxp_docs, "purpose_texts", lambda: {"levels": levels})
        with pytest.raises(ValueError, match="'approver' has no text"):
            gxp_docs.review_levels_block("en")

    def test_words_for_a_level_the_code_does_not_have_are_refused(self, monkeypatch):
        levels = {**gxp_docs.purpose_texts()["levels"], "glance": {"en": "x", "de": "x"}}
        monkeypatch.setattr(gxp_docs, "purpose_texts", lambda: {"levels": levels})
        with pytest.raises(ValueError, match="glance"):
            gxp_docs.review_levels_block("en")

    @pytest.mark.req("REQ-PURPOSE-002")
    def test_only_sample_lets_the_output_pass_before_a_person(self):
        """The column the intended use rests on: which level is a person in the loop."""
        rows = {line.split(" | ")[0].strip("| `"): line
                for line in gxp_docs.review_levels_block("en").splitlines()[2:]}
        assert set(rows) == set(votes.LEVELS)
        assert "| no — checked afterwards" in rows[votes.SAMPLE]
        assert all("| yes, a person decides |" in rows[level]
                   for level in votes.LEVELS if level != votes.SAMPLE)

    @pytest.mark.req("REQ-PURPOSE-002")
    def test_a_loosened_minimum_makes_the_document_stale(self, monkeypatch):
        """If `high` asked for one approver, the committed table would be wrong."""
        assert gxp_docs.problems() == []
        monkeypatch.setitem(votes.BY_RISK_CLASS, "high", votes.APPROVER)
        found = gxp_docs.problems()
        assert any("intended-use.md is not what --write writes" in p for p in found), found

    def test_unclassified_is_named_where_it_applies(self):
        """None in the code is "none set" in the document, under the strictest level."""
        block = gxp_docs.review_levels_block("en")
        four_eyes = next(line for line in block.splitlines() if line.startswith("| `four_eyes`"))
        assert four_eyes.endswith("| `critical` | `high`, none set |")


# ── no switch (section 4.3) ───────────────────────────────────────────────────

#: A setting whose name says it concerns review, oversight or gates.
_REVIEW_SETTING = re.compile(r"review|oversight|gate|human|hitl|approv|sample", re.IGNORECASE)


class TestNoSwitch:
    @pytest.mark.req("REQ-PURPOSE-003")
    def test_no_setting_configures_the_review(self):
        """The review is decided by classification and the graph, never by the environment."""
        assert len(Settings.model_fields) >= 10
        assert [name for name in Settings.model_fields if _REVIEW_SETTING.search(name)] == []

    def test_the_pattern_finds_a_switch(self):
        """Counter-probe: the names a switch would have are found."""
        names = ["skip_human_review", "gate_enabled", "oversight_off", "auto_approve",
                 "redis_url"]
        assert [n for n in names if _REVIEW_SETTING.search(n)] == names[:4]


# ── what the model receives (sections 4.2 and 5.1) ────────────────────────────

#: Everything the body for the gateway may carry. No `temperature`, `seed` or
#: `top_p`: the product does not pretend to make a model deterministic. No
#: `tools`, `functions` or `tool_choice`: a model is offered nothing to call.
_BODY_KEYS = {"model", "messages", "stream", "max_tokens", "response_format"}
_SAMPLING_OR_TOOLS = {"temperature", "seed", "top_p", "top_k", "n", "logit_bias", "tools",
                      "tool_choice", "functions", "function_call", "parallel_tool_calls"}


def _full_request() -> completion.CompletionRequest:
    """A request with every optional part of the body switched on."""
    return completion.CompletionRequest(prompt="p", model="m", system="s", max_tokens=10,
                                        json_object=True)


class TestWhatTheModelReceives:
    @pytest.mark.req("REQ-PURPOSE-004")
    def test_the_body_carries_nothing_but_the_call(self):
        body = completion.build_body(_full_request())
        assert set(body) == _BODY_KEYS
        assert {m["role"] for m in body["messages"]} == {"system", "user"}

    @pytest.mark.req("REQ-PURPOSE-004")
    def test_a_request_cannot_carry_a_sampling_parameter_or_a_tool(self):
        """Not only the body: the request type has no field that could fill one."""
        fields = set(completion.CompletionRequest.__dataclass_fields__)
        assert {"prompt", "model", "max_tokens"} <= fields
        assert fields & _SAMPLING_OR_TOOLS == set()

    def test_the_expected_keys_exclude_what_they_must(self):
        assert _BODY_KEYS & _SAMPLING_OR_TOOLS == set()


# ── no training (section 5.2) ─────────────────────────────────────────────────

#: Libraries whose purpose is to train, fine-tune or run model weights. Their
#: presence among the dependencies would contradict "the product trains no
#: model"; a client of a model API (langchain-openai, httpx) is not one.
TRAINING_LIBRARIES = frozenset({
    "torch", "tensorflow", "jax", "flax", "keras", "transformers", "trl", "peft",
    "accelerate", "datasets", "deepspeed", "bitsandbytes", "unsloth", "axolotl",
    "sentence-transformers", "scikit-learn", "xgboost", "lightgbm", "onnxruntime",
    "llama-cpp-python", "vllm", "mlx", "mlx-lm", "spacy",
})

#: Every pyproject.toml whose dependencies go into the image (Dockerfile).
PYPROJECTS = (ROOT / "pyproject.toml", ROOT / "pilots" / "study" / "pyproject.toml",
              ROOT / "pilots" / "banking" / "pyproject.toml")


def _name(requirement: str) -> str:
    """`uvicorn[standard]>=0.30` → `uvicorn`, normalised as PEP 503 does."""
    found = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    assert found, requirement
    return re.sub(r"[-_.]+", "-", found.group(1)).lower()


def declared_dependencies(paths=PYPROJECTS) -> set[str]:
    """Every dependency, required and optional, of every package in the image."""
    names: set[str] = set()
    for path in paths:
        with path.open("rb") as f:
            project = tomllib.load(f)["project"]
        groups = [project.get("dependencies", []),
                  *project.get("optional-dependencies", {}).values()]
        names |= {_name(r) for group in groups for r in group}
    return names


class TestNoTraining:
    @pytest.mark.req("REQ-PURPOSE-005")
    def test_no_dependency_trains_a_model(self):
        assert sorted(declared_dependencies() & TRAINING_LIBRARIES) == []

    def test_the_dependencies_are_read(self):
        """Counter-probe: the parser finds the product's and a pilot's dependencies."""
        found = declared_dependencies()
        assert {"fastapi", "httpx", "uvicorn", "langchain-openai"} <= found

    def test_a_training_library_would_be_found(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text('[project]\ndependencies = ["fastapi"]\n'
                        '[project.optional-dependencies]\ntune = ["Sentence_Transformers>=3"]\n',
                        encoding="utf-8")
        assert declared_dependencies((path,)) & TRAINING_LIBRARIES == {"sentence-transformers"}

    @pytest.mark.req("REQ-PURPOSE-005")
    def test_the_product_calls_the_gateway_for_chat_completions_only(self):
        assert gateway_paths(PRODUCT_DIRS) == {("core/completion.py", "/chat/completions")}

    def test_a_training_endpoint_would_be_found(self, tmp_path):
        """Counter-probe: an f-string to the fine-tuning API is found; a route of
        the product's own API and a docstring are not gateway calls."""
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "tune.py").write_text(
            '"""Calls /chat/completions — only a docstring."""\n'
            "@router.get('/files')\n"
            "def files(): ...\n"
            "async def tune(http, base):\n"
            "    await http.post(f'{base}/fine_tuning/jobs', json={})\n"
            "    await http.post(base + '/files', json={})\n",
            encoding="utf-8")
        assert gateway_paths(("pkg",), root=tmp_path) == {
            ("pkg/tune.py", "/fine_tuning/jobs"), ("pkg/tune.py", "/files")}


#: The product's own code, as tests/test_gxp_system_description.py scans it for
#: connections: what is in the image, without the tests.
PRODUCT_DIRS = ("api", "cli", "contexts", "core", "kernel", "router", "steps", "pilots")

#: The paths of an OpenAI-compatible API, the interface the gateway offers
#: (system-description section 5). Training needs `/files` and `/fine_tuning`
#: there; listing every path, not only those, shows that the one in use is the
#: one expected.
_GATEWAY_PATH = re.compile(
    r"/(?:v1/)?(?:chat/completions|completions|embeddings|fine_tuning|fine-tunes|files|uploads"
    r"|batches|models|moderations|audio|images|assistants|threads|responses|vector_stores)"
    r"(?:/[\w{}/-]*)?")


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def _decorator_arguments(tree: ast.AST) -> set[int]:
    """String arguments of decorators: the routes of the product's own API."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in node.decorator_list:
                found |= {id(n) for n in ast.walk(decorator) if isinstance(n, ast.Constant)}
    return found


def gateway_paths(dirs, root: Path = ROOT) -> set[tuple[str, str]]:
    """(module, path) for every string in the code that is a path of a model API."""
    found = set()
    for directory in dirs:
        for path in sorted((root / directory).rglob("*.py")):
            if "tests" in path.relative_to(root).parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            skip = _docstrings(tree) | _decorator_arguments(tree)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and id(node) not in skip):
                    match = _GATEWAY_PATH.fullmatch(node.value.strip())
                    if match:
                        found.add((path.relative_to(root).as_posix(), match.group(0)))
    return found


# ── the document itself (sections 2.3 and 3.1) ───────────────────────────────

INTENDED_USE = {lang: gxp_docs.GXP_DIR / name
                for lang, name in (("en", "intended-use.md"), ("de", "intended-use.de.md"))}

#: The sentences the intended use exists for, in the wording of the
#: sprachregelung (Einsatzgrenze): limited to non-critical GMP applications
#: with a person in the loop, critical GMP applications ruled out.
_LIMIT = {
    "en": ("non-critical GMP applications with a person in the loop", "**Critical GMP applications**"),
    "de": ("nicht GMP-kritische Anwendungen mit menschlicher Prüfung", "**GMP-kritische Anwendungen**"),
}


class TestTheDocument:
    @pytest.mark.req("REQ-PURPOSE-001")
    @pytest.mark.parametrize("lang", gxp_docs.LANGUAGES)
    def test_it_limits_the_use_and_rules_out_critical_gmp_applications(self, lang):
        text = " ".join(INTENDED_USE[lang].read_text(encoding="utf-8").split())
        assert all(sentence in text for sentence in _LIMIT[lang])

    @pytest.mark.req("REQ-PURPOSE-001")
    @pytest.mark.parametrize("lang", gxp_docs.LANGUAGES)
    def test_it_says_why(self, lang):
        """The reason is the probabilistic output, in the words of the draft itself."""
        text = " ".join(INTENDED_USE[lang].read_text(encoding="utf-8").split())
        assert "Models with a probabilistic output which, when given identical inputs" in text
        assert "should not be used in critical GMP applications" in text
