import unittest

import config


class ConfigTest(unittest.TestCase):
    def test_dashboard_port_and_local_ollama(self) -> None:
        self.assertEqual(config.WEB_PORT, 80)
        self.assertEqual(config.OLLAMA_URL, "http://127.0.0.1:11434")

    def test_lfm3_chat_model_and_recommended_generation_options(self) -> None:
        self.assertEqual(config.CHAT_MODEL, "lfm3:1.7b")
        self.assertEqual(
            config.GENERATION_OPTIONS,
            {
                "temperature": 0.3,
                "top_k": 50,
                "repeat_penalty": 1.15,
                "repeat_last_n": -1,
            },
        )
