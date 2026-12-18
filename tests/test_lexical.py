import unittest

from lepus_agent.memory.lexical import match_query, normalize, query_terms, terms


class LexicalTests(unittest.TestCase):
    def test_normalization_and_mixed_language_index_tokens(self):
        self.assertEqual(normalize("  ＬＥＰＵＳ Straße  "), "lepus strasse")
        self.assertEqual(
            terms("知识图谱 ＡＰＩ_v2 兔"), ["知识", "识图", "图谱", "api", "v2", "兔"]
        )

    def test_query_omits_noise_and_quotes_operators_as_literals(self):
        self.assertEqual(query_terms("怎么 使用 兔 ＡＰＩ api 知识"), ["api", "知识"])
        self.assertEqual(match_query('API OR "知识"*'), '"api" OR "or" OR "知识"')
        self.assertEqual(match_query("我 你 什么"), "")

    def test_query_limits_unique_terms_in_input_order(self):
        query = "first first " + " ".join(f"token{i}" for i in range(80))
        words = query_terms(query)
        self.assertEqual((len(words), words[0], words[-1]), (64, "first", "token62"))
