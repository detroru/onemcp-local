"""Тесты каталога навыков (mcp_server/skills_catalog.py и файлы mcp_server/skills/*).

Запуск из python-services: python -m unittest tests.test_skills_catalog
"""
import os
import sys
import unittest
from pathlib import Path

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)

from mcp_server import skills_catalog as sc  # noqa: E402

SKILL = "collect-bsp-and-patterns"
URL = "http://onemcp.example:8080/"


class FrontmatterTest(unittest.TestCase):
    def test_parse(self):
        meta = sc.parse_frontmatter('---\nname: x\ndescription: "Описание: с двоеточием"\n---\nтело')
        self.assertEqual(meta, {"name": "x", "description": "Описание: с двоеточием"})

    def test_yaml_semantics(self):
        # Разбор как у YAML-клиента: многострочное значение и комментарий
        meta = sc.parse_frontmatter("---\nname: x  # имя\ndescription: >-\n  строка один\n  строка два\n---\n")
        self.assertEqual(meta, {"name": "x", "description": "строка один строка два"})

    def test_invalid_yaml_or_not_mapping(self):
        with self.assertRaises(ValueError):
            sc.parse_frontmatter("---\nname: [незакрыто\n---\n")
        with self.assertRaises(ValueError):
            sc.parse_frontmatter("---\n- список\n---\n")

    def test_missing_or_unterminated(self):
        with self.assertRaises(ValueError):
            sc.parse_frontmatter("без блока")
        with self.assertRaises(ValueError):
            sc.parse_frontmatter("---\nname: x\n")

    def test_skill_frontmatter_matches_directory(self):
        for name in sc.list_skill_names():
            text = (sc.SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
            meta = sc.parse_frontmatter(text)
            self.assertEqual(set(meta), {"name", "description"})
            self.assertEqual(meta["name"], name)
            self.assertTrue(1 <= len(meta["description"]) <= 1024)

    def test_skill_listed(self):
        self.assertIn(SKILL, sc.list_skill_names())


class RenderTest(unittest.TestCase):
    def test_with_url(self):
        text = sc.render_skill_file(SKILL, "SKILL.md", URL).decode("utf-8")
        self.assertIn("http://onemcp.example:8080/collector/onemcp_collect.py", text)
        self.assertIn("--url http://onemcp.example:8080 --kind", text)
        self.assertNotIn("{{", text)

    def test_without_url_asks_user(self):
        text = sc.render_skill_file(SKILL, "SKILL.md", "").decode("utf-8")
        self.assertIn("спросите у пользователя адрес веб-интерфейса", text)
        self.assertIn("<адрес веб-интерфейса>", text)
        self.assertNotIn("{{", text)

    def test_reference_keeps_json_braces(self):
        text = sc.render_skill_file(SKILL, "references/code_patterns_format.md", "").decode("utf-8")
        self.assertIn('{"metadata": {"total_patterns"', text)
        self.assertNotIn("{{", text)

    def test_script_path_matches_indexing_api_route(self):
        # Скрипт отдаёт indexing_api; путь в инструкции должен совпадать с его маршрутом
        with open(Path(PYTHON_SERVICES) / "indexing_api" / "main.py", encoding="utf-8") as f:
            self.assertIn(f'@app.get("{sc.COLLECTOR_SCRIPT_PATH}")', f.read())

    def test_traversal_and_unknown(self):
        for skill, rel in ((SKILL, "../../tools.py"), (SKILL, "../tools.py"),
                           (SKILL, os.path.abspath(__file__)), (SKILL, "/etc/passwd"),
                           (SKILL, "references"), (SKILL, "нет.md"), (SKILL, ""),
                           ("unknown", "SKILL.md"), ("..", "SKILL.md"), ("", "SKILL.md")):
            with self.subTest(skill=skill, rel=rel):
                with self.assertRaises(sc.SkillNotFound):
                    sc.render_skill_file(skill, rel, URL)
        with self.assertRaises(sc.SkillNotFound):
            sc.list_skill_files("unknown")


class FilesAndInstructionsTest(unittest.TestCase):
    def test_list_skill_files_order(self):
        files = sc.list_skill_files(SKILL)
        self.assertEqual(files[0], "SKILL.md")
        self.assertEqual(files[1:], sorted(files[1:]))
        self.assertIn("references/code_patterns_format.md", files)

    def test_instructions_text(self):
        text = sc.render_instructions_text(SKILL, URL)
        self.assertTrue(text.startswith("# Сбор методов БСП"))
        self.assertNotIn("---\nname:", text)
        self.assertNotIn("description:", text.split("## Шаги")[0])
        self.assertIn("## Шаги", text)
        self.assertIn("references/code_patterns_format.md", text)
        self.assertIn("# Формат code_patterns.json", text)          # содержимое references
        self.assertIn("common_mistakes", text)
        self.assertNotIn("{{", text)


class HiddenFilesIgnoredTest(unittest.TestCase):
    def test_hidden_and_cache_ignored(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "demo" / "references").mkdir(parents=True)
            (root / "demo" / "__pycache__").mkdir()
            (root / "demo" / ".hidden").mkdir()
            (root / ".hiddenskill").mkdir()
            (root / ".hiddenskill" / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
            (root / "demo" / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
            (root / "demo" / "references" / "a.md").write_text("a", encoding="utf-8")
            for junk in (".DS_Store", "references/.DS_Store", "__pycache__/x.pyc", ".hidden/f.md"):
                (root / "demo" / junk).write_text("junk", encoding="utf-8")
            with mock.patch.object(sc, "SKILLS_DIR", root):
                self.assertEqual(sc.list_skill_names(), ["demo"])
                self.assertEqual(sc.list_skill_files("demo"), ["SKILL.md", "references/a.md"])


if __name__ == "__main__":
    unittest.main()
