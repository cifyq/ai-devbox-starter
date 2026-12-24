from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import image_imports


class ImageImports(unittest.TestCase):
    def test_each_image_imports_its_entry_modules_from_only_the_files_it_copies(self):
        for dockerfile, stage, modules in image_imports.IMAGES:
            with self.subTest(dockerfile=dockerfile):
                self.assertEqual(image_imports.check(dockerfile, stage, modules), [])

    def test_a_missing_copy_is_detected(self):
        lines = image_imports.copy_lines("studio/runner/Dockerfile", None)
        self.assertTrue(any("studio/runner/contracts.py" in sources for sources, _ in lines))
        original = image_imports.copy_lines
        try:
            image_imports.copy_lines = lambda *_: [([s for s in sources if not s.endswith("contracts.py")], dest)
                                                   for sources, dest in original(*_)]
            self.assertTrue(image_imports.check("studio/runner/Dockerfile", None, ("broker",)))
        finally:
            image_imports.copy_lines = original


if __name__ == "__main__":
    unittest.main()
