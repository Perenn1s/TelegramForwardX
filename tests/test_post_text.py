import _local_dir  # noqa: F401  (isolates local data; must stay first)
import re
import unittest

from post_text import MAX_WEIGHT, split_post, weighted_length

# The shape of the live message that X refused: short lines and paragraphs of
# Chinese text ending in a hashtag, far over 280.
ESSAY = ("骗家人去考研了\n其实弃考了，因为压根没复习，早上坐在教室里身冷心更冷，下午果断弃考，\n"
         "现在一个人坐公交到处乱逛\n等时间到了，再回家说自己考完了。\n\n" * 6) + "#考研小作文"


def visible(text):
    return re.sub(r"\s", "", text)


class WeightTests(unittest.TestCase):
    def test_counts_like_x(self):
        cases = {
            "hello": 5, "中文": 4, "全角，标点。": 12, "\u3000": 2,
            # One emoji, with or without its variation selector, counts 2.
            "🐈": 2, "❤️": 2, "©️": 2,
            # Every link counts 23, however long; punctuation after it on its own.
            "https://example.com/" + "a" * 80: 23, "see https://t.co/abc.": 4 + 23 + 1,
            # A bare domain may be linked by X: never counted below 23.
            "example.com": 23,
            "e\u0301": 1,  # normalized to é first, like X
        }
        for text, weight in cases.items():
            with self.subTest(text=ascii(text)):
                self.assertEqual(weighted_length(text), weight)

    def test_never_counts_less_than_x_for_emoji_sequences(self):
        # X counts each as 2; a higher count only ends a part a little early.
        for text in ("👍🏽", "👨\u200d👩\u200d👧", "1️⃣", "🇨🇳"):
            with self.subTest(text=ascii(text)):
                self.assertGreaterEqual(weighted_length(text), 2)

    def test_live_message_is_over_the_limit(self):
        self.assertGreater(weighted_length(ESSAY), MAX_WEIGHT)


class SplitTests(unittest.TestCase):
    def test_text_that_fits_is_unchanged(self):
        for text in ("hello", "中" * 140, " caption with spaces \n", "a" * 280):
            with self.subTest(length=len(text)):
                self.assertEqual(split_post(text), [text])
        self.assertEqual(len(split_post("中" * 141)), 2)

    def test_parts_fit_and_keep_all_text_in_order(self):
        samples = [ESSAY, "啊" * 1000, ("This is a sentence. " * 60).strip(), "x" * 900,
                   ("第一段很长的内容。" * 20 + "\n") * 5, "🐈" * 400,
                   ("link https://example.com/" + "p" * 40 + " 后面是中文。") * 20]
        for text in samples:
            with self.subTest(text=text[:20]):
                parts = split_post(text)
                self.assertGreater(len(parts), 1)
                for part in parts:
                    self.assertLessEqual(weighted_length(part), MAX_WEIGHT)
                    self.assertEqual(part, part.strip(), "no part starts or ends blank")
                    self.assertTrue(part)
                self.assertEqual(visible("".join(parts)), visible(text))

    def test_cuts_at_paragraphs_and_keeps_the_hashtag_with_its_text(self):
        parts = split_post(ESSAY)
        for part in parts[:-1]:
            self.assertTrue(part.endswith("考完了。"), part[-10:])
        self.assertTrue(parts[-1].endswith("考完了。\n\n#考研小作文"))
        for part in parts:
            self.assertTrue(part.startswith("骗家人去考研了"))

    def test_prefers_line_then_sentence_then_comma(self):
        lines = ("一行字" * 10 + "\n") * 8
        self.assertTrue(all(part.endswith("一行字") for part in split_post(lines)))
        sentences = "这是一个句子，还没有结束，现在结束了。" * 20
        self.assertTrue(all(part.endswith("。") for part in split_post(sentences)[:-1]))
        clauses = "没有句号的长句子，" * 40
        self.assertTrue(all(part.endswith("，") for part in split_post(clauses)[:-1]))

    def test_never_cuts_inside_a_link_or_an_emoji(self):
        link = "https://example.com/" + "q" * 30
        for text in ("字" * 130 + " " + link + " " + "字" * 200, "字" * 139 + "👨\u200d👩\u200d👧" + "字" * 200):
            with self.subTest(text=text[130:140]):
                parts = split_post(text)
                if link in text:
                    self.assertTrue(any(link in part for part in parts))
                else:
                    self.assertTrue(any("👨\u200d👩\u200d👧" in part for part in parts))

    def test_early_break_is_not_used_when_it_wastes_most_of_a_post(self):
        text = "短句。" + "字" * 400
        parts = split_post(text)
        self.assertEqual(weighted_length(parts[0]), MAX_WEIGHT)


if __name__ == "__main__":
    unittest.main()
