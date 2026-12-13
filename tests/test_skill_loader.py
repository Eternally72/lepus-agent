import hashlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml

from lepus_agent.skills import SkillFormatError, load_skill, parse_skill
from lepus_agent.skills.frontmatter import MAX_FRONTMATTER_BYTES, MAX_YAML_DEPTH
from lepus_agent.skills.loader import MAX_SKILL_BYTES

FIXTURE = Path(__file__).parent / "fixtures" / "skills" / "project-guide" / "SKILL.md"
HEADER = "---\nname: example\ndescription: Read the docs.\n---\n"


class SkillLoaderTests(unittest.TestCase):
    def test_project_guide_preserves_order_and_source_ranges(self):
        doc = load_skill(FIXTURE)
        self.assertEqual(doc.name, "project-guide")
        self.assertIn("阅读项目文档", doc.description)
        self.assertEqual(doc.source.encode(), FIXTURE.read_bytes())
        self.assertEqual(
            [s.title for s in doc.sections], ["适用条件", "步骤", "约束", "验收"]
        )
        self.assertEqual(
            [r.kind for r in doc.rules],
            ["prerequisite", "step", "step", "constraint", "verification"],
        )
        self.assertEqual([r.start_line for r in doc.rules], [7, 10, 11, 14, 17])
        lines = doc.source.splitlines(keepends=True)
        for span in (*doc.sections, *doc.rules):
            original = "".join(lines[span.start_line - 1 : span.end_line])
            self.assertEqual(span.text, original)
            self.assertEqual(
                span.content_hash, hashlib.sha256(original.encode()).hexdigest()
            )

    def test_extensions_and_multiline_description_are_data(self):
        doc = parse_skill("""---
name: demo-3
description: |-
  Analyze this document.
  ---
  Check the result.
license: MIT
compatibility: Python 3.14
allowed-tools: Read Bash
metadata:
  vendor:
    labels: [research, development]
platforms: [linux, macos]
---
An introduction.
## Prerequisites
- A document
## STEPS:
1. Read it.
## Constraints
- Do not write files.
## Pitfalls
Missing input
## Fallback
Ask the user.
## Verification
Report the filename.""")
        self.assertEqual(
            doc.description, "Analyze this document.\n---\nCheck the result."
        )
        self.assertEqual(doc.frontmatter["allowed-tools"], "Read Bash")
        self.assertEqual(doc.frontmatter["platforms"], ["linux", "macos"])
        self.assertEqual(doc.frontmatter["metadata"]["vendor"]["labels"][0], "research")
        self.assertEqual(
            [r.kind for r in doc.rules],
            [
                "other",
                "prerequisite",
                "step",
                "constraint",
                "pitfall",
                "fallback",
                "verification",
            ],
        )

    def test_common_words_stay_text_and_extension_types_are_preserved(self):
        doc = parse_skill(
            "---\nname: on\ndescription: No\nversion: 2026-12-13\n"
            "metadata: {yes: true, off: false}\n---\nBody"
        )
        self.assertEqual((doc.name, doc.description), ("on", "No"))
        self.assertEqual(doc.frontmatter["version"], "2026-12-13")
        self.assertEqual(doc.frontmatter["metadata"], {"yes": True, "off": False})

    def test_escaped_invalid_characters_in_nested_yaml(self):
        for escape in (r"\x00", r"\uD800", r"\uDFFF"):
            with (
                self.subTest(escape=escape),
                self.assertRaisesRegex(SkillFormatError, "第 4 行"),
            ):
                parse_skill(
                    f'---\nname: x\ndescription: Valid\nextra: ["{escape}"]\n---\ntext'
                )

    def test_bom_crlf_setext_and_missing_final_newline(self):
        body = "Steps\r\n-----\r\n\r\n1. First\r\n2. Last"
        data = ("\ufeff" + HEADER.replace("\n", "\r\n") + body).encode()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "example" / "SKILL.md"
            path.parent.mkdir()
            path.write_bytes(data)
            doc = load_skill(path)
        self.assertEqual(doc.content_hash, hashlib.sha256(data).hexdigest())
        self.assertEqual(doc.body, body)
        self.assertEqual(doc.sections[0].level, 2)
        self.assertEqual(doc.sections[0].text, body)
        self.assertEqual([r.text for r in doc.rules], ["1. First\r\n", "2. Last"])
        self.assertEqual(doc.rules[-1].end_line, 9)

    def test_nested_lists_fences_and_quotes_do_not_create_headings(self):
        body = """## 步骤
1. Inspect
   - Substep A
   - Substep B

   ```sh
   ## Hidden
   - Not a rule
   ```
2. Report

## 验收
> ## Also hidden
> - Quoted instructions
"""
        doc = parse_skill(HEADER + body)
        self.assertEqual([s.title for s in doc.sections], ["步骤", "验收"])
        first, second, quoted = doc.rules
        self.assertIn("Substep B", first.text)
        self.assertIn("## Hidden", first.text)
        self.assertEqual((first.start_line, first.end_line), (6, 13))
        self.assertEqual(second.text, "2. Report\n")
        self.assertIn("> ## Also hidden", quoted.text)

    def test_ambiguous_content_falls_back_to_a_whole_section(self):
        for text in (
            "Use these together.\n\n- First\n- Second\n",
            "- First\n- Second\n\nThen verify both.",
            "- [Source][doc]\n- Verify\n\n[doc]: https://example.org\n",
            "~~~python\n## Still code\n1. Not a step\n~~~\n",
            "- One list\n\n1. Another list",
        ):
            with self.subTest(text=text):
                doc = parse_skill(HEADER + "## Workflow\n" + text)
                self.assertEqual(len(doc.rules), 1)
                self.assertEqual(doc.rules[0].text, text)
                self.assertEqual(doc.rules[0].kind, "step")

    def test_unstructured_document_and_empty_sections(self):
        body = "Keep the original.\n\nPreserve this too."
        doc = parse_skill(HEADER + body)
        self.assertEqual(doc.sections[0].level, 0)
        self.assertEqual([r.text for r in doc.rules], [body])
        doc = parse_skill(HEADER + "# Title\n## Empty\n\n## Checks\nVerify")
        self.assertEqual([len(s.rules) for s in doc.sections], [0, 0, 1])

    def test_inert_markdown_and_yaml_constructor(self):
        with patch("os.system") as execute:
            body = "```python\nimport os\nos.system('example')\n```\n\n[ref](scripts/run.sh)"
            self.assertEqual(parse_skill(HEADER + body).body, body)
            with self.assertRaises(SkillFormatError):
                parse_skill(
                    HEADER.replace(
                        "Read the docs.", "!!python/object/apply:os.system ['example']"
                    )
                    + "Body"
                )
            execute.assert_not_called()

    def test_required_fields_and_boundaries(self):
        valid = (
            "name: "
            + "a" * 64
            + "\ndescription: "
            + "文" * 1024
            + "\ncompatibility: "
            + "X" * 500
        )
        self.assertEqual(parse_skill(f"---\n{valid}\n---\n正文").name, "a" * 64)
        for fields in (
            "name: example",
            "description: Example",
            "name: x\ndescription: '   '",
            "name: x\ndescription: [one]",
            "name: x\ndescription: " + "文" * 1025,
            "name: x\ndescription: OK\ncompatibility: " + "x" * 501,
            "name: x\ndescription: OK\nmetadata: [value]",
            "name: x\ndescription: OK\nallowed-tools: {run: true}",
        ):
            with self.subTest(fields=fields), self.assertRaises(SkillFormatError):
                parse_skill(f"---\n{fields}\n---\n正文")

    def test_name_and_directory_validation(self):
        for name in (
            "",
            "A",
            "-a",
            "z-",
            "a--z",
            "a_b",
            "a/b",
            "../file",
            "a b",
            "x" * 65,
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(SkillFormatError, "name"),
            ):
                parse_skill(HEADER.replace("example", name) + "Body")
        with self.assertRaisesRegex(SkillFormatError, "目录"):
            parse_skill(HEADER + "Body", directory_name="another")

    def test_missing_delimiters_bad_yaml_and_invalid_text(self):
        for source in (
            "",
            "No header",
            "---\nname: unclosed",
            "---\n---\ntext",
            "---\n- bad\n---\nbody",
            "---\nname: x\ndescription: [broken\n---\ntext",
            HEADER + "  \n",
            HEADER + "nul\x00byte",
            HEADER + "\ud800",
        ):
            with self.subTest(source=source), self.assertRaises(SkillFormatError):
                parse_skill(source)

    def test_duplicate_keys_and_unsafe_nesting(self):
        for extra, reason in (
            ("name: replaced", "重复"),
            ("metadata: {key: 1, key: 2}", "重复"),
            ("metadata: &nested [*nested]", "别名"),
            ("custom: " + "[" * MAX_YAML_DEPTH + "]" * MAX_YAML_DEPTH, "嵌套"),
        ):
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(SkillFormatError, reason),
            ):
                parse_skill("---\nname: x\ndescription: Test\n" + extra + "\n---\ntext")
        self.assertEqual(yaml.safe_load("key: 1\nkey: 2"), {"key": 2})

    def test_yaml_errors_use_original_line_numbers_without_echoing_source(self):
        with self.assertRaises(SkillFormatError) as caught:
            parse_skill("---\nname: x\ndescription: 'private' invalid\n---\nBody")
        self.assertIn("第 3 行", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))

    def test_file_identity_encoding_and_byte_limit(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "SKILL.md"
            for data, message in (
                (b"\xff\xfe", "UTF-8"),
                (b"x" * (MAX_SKILL_BYTES + 1), "字节"),
                ((HEADER + "正文").encode(), "目录"),
            ):
                path.write_bytes(data)
                with self.assertRaisesRegex(SkillFormatError, message):
                    load_skill(path)
            link = root / "example" / "SKILL.md"
            link.parent.mkdir()
            link.symlink_to(path)
            with self.assertRaisesRegex(SkillFormatError, "普通文件"):
                load_skill(link)

    def test_size_limits_use_utf8_bytes(self):
        with self.assertRaisesRegex(SkillFormatError, "字节"):
            parse_skill(HEADER + "文" * (MAX_SKILL_BYTES // 3))
        large = "文" * (MAX_FRONTMATTER_BYTES // 3)
        with self.assertRaisesRegex(SkillFormatError, "元数据"):
            parse_skill(f"---\nname: x\ndescription: OK\nextra: {large}\n---\ntext")
