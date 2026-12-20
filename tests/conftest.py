# tests/conftest.py
"""
pytest loads this file before any test module imports server.py.
An empty GEMINI_API_KEY in the environment wins over the one in .env
(python-dotenv does not override variables that already exist), so the tests
never call the real Gemini API: they use the stub, or the fake in test_gpt.py.
"""
import os

os.environ["GEMINI_API_KEY"] = ""
