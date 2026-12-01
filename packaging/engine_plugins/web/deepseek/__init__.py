"""JARVIS DeepSeek official web provider; external to the vendor tree."""
from .provider import DeepSeekWebProvider

def register(ctx):
    ctx.register_web_search_provider(DeepSeekWebProvider())
