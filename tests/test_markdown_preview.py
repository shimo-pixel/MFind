from pathlib import Path
import tempfile
from threading import Event
import unittest

from PIL import Image

from find_app.docx_preview import OBJECT
from find_app.preview import read_preview
from find_app.ranking import Result


class MarkdownPreviewTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def preview(self, source, query="", passage="", extension=".md"):
        path = self.folder / ("sample" + extension)
        path.write_text(source, encoding="utf-8")
        item = Result(path.name, passage, True, .9 if passage else None, bool(passage))
        result = read_preview(None, path, item, query, bool(passage), False, Event(), allow_external=True)
        self.assertFalse(result.notice)
        return result

    def test_formula_types_and_navigation(self):
        result = self.preview(r"""# 笔记
行内 $E=mc^2$ 和 \(\frac{1}{2}\)。

$$
\int_0^\infty e^{-x^2}\,dx = \frac{\sqrt{\pi}}{2}
$$

\[
\begin{pmatrix}a&b\\c&d\end{pmatrix}
\]

~~~math
\sum_{i=1}^n i
~~~

\begin{equation}x=y\end{equation}
""", "frac", extension=".MARKDOWN")
        images = result.formatting.images
        self.assertEqual([i.inline for i in images], [True, True, False, False, False, False])
        self.assertTrue(all(i.image.getbbox() for i in images))
        self.assertEqual(result.matches, tuple((i.position, i.position + 1) for i in images[1:3]))
        self.assertTrue(all(result.text[i.position] == OBJECT for i in images))

    def test_repeated_matches_survive_styling_and_embedded_math(self):
        passage = "**目标** 和 $x^2$ 还有目标"
        result = self.preview("# 目标\n\n> " + passage + "\n\n- [x] 目标\n\n"
                              "| 标题 | 列 |\n| --- | ---: |\n| 目标 | 其它 |", "目标", passage)
        self.assertEqual([result.text[a:b] for a, b in result.matches], ["目标"] * 5)
        a, b = result.block
        self.assertEqual(result.text[a:b], "目标 和 " + OBJECT + " 还有目标")
        self.assertTrue(any(block.layout.columns for block in result.formatting.blocks))
        self.assertIn("☑", result.text)
        self.assertNotIn("**", result.text)

    def test_literal_code_prices_and_bad_formula(self):
        result = self.preview(r"""原价 $10，现价 $5，公式 $2 + x$。转义 \$y\$。

~~~python
print("$x$")
~~~

`$abc$` 和 $\badcmd{a}$。
""")
        self.assertEqual(len(result.formatting.images), 1)
        for literal in ("$10", "$5", "$y$", 'print("$x$")', "$abc$", r"\badcmd{a}"):
            self.assertIn(literal, result.text)

    def test_local_images_and_hidden_link_target(self):
        Image.new("RGB", (25, 10), "blue").save(self.folder / "img.png")
        source = "![本地](img.png) ![远程](https://example.org/img.png) ![上层](../img.png) 结束"
        result = self.preview(source, "结束")
        self.assertEqual(len(result.formatting.images), 1)
        self.assertIn("远程", result.text)
        self.assertIn("上层", result.text)
        a, b = result.matches[0]
        self.assertEqual(result.text[a:b], "结束")
        result = self.preview("[标签](https://example.org)", "example.org")
        self.assertIsNone(result.formatting)
        self.assertIn("example.org", result.text)
