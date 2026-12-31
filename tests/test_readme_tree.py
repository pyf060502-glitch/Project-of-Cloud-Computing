"""检查文件树与源码同步、用途说明和生成范围。"""

import unittest

from scripts.update_readme_tree import END, ROOT, START, inventory, render, updated


class ReadmeTreeTests(unittest.TestCase):
    def test_repository_tree_is_current(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        expected = updated(readme, inventory(ROOT))
        self.assertTrue(expected == readme, "请复核用途并运行 python -X utf8 scripts/update_readme_tree.py")

    def test_stable_order_line_endings_and_human_sections(self):
        files = {"rental/__main__.py": b"pass\n", "tests/test_demo.py": b"pass\n"}
        alternate = {key: b"pass\r\n" for key in reversed(files)}
        original = f"手写说明\r\n{START}\r\n{END}\r\n结尾\r\n"
        result = updated(original, files)
        self.assertEqual(updated(result, alternate), result)
        self.assertTrue(result.startswith("手写说明\r\n"))
        self.assertTrue(result.endswith("结尾\r\n"))
        self.assertEqual(result.count("<details>"), 1)
        self.assertEqual(result.count("test_demo.py"), 1)
        self.assertEqual(result.count("__main__.py"), 1)
        self.assertNotIn("\n", result.replace("\r\n", ""))
        with self.assertRaises(ValueError):
            updated(original + END, files)

    def test_changes_moves_and_new_descriptions(self):
        source = '"""查找房源。"""\n'.encode("utf-8")
        files = {"rental/new.py": source}
        first = render(files)
        self.assertIn("查找房源", first)
        self.assertNotEqual(first, render({"rental/new.py": source + b"pass"}))
        moved = render({"rental/tools/moved.py": source})
        self.assertIn("moved.py", moved)
        self.assertNotIn("new.py", moved)
        with self.assertRaisesRegex(ValueError, "empty.py"):
            render({"rental/empty.py": b"pass"})
        with self.assertRaisesRegex(ValueError, "new_directory/"):
            render({"new_directory/module.py": source})
