"""Hermetic defaults must be established before test modules import settings."""
import os
import ipaddress
import socket

import pytest

os.environ['ZAUQ_ENV_FILE'] = '/dev/null'
os.environ['DEVELOPMENT_MODE'] = 'true'
for key in ('GEMINI_API_KEY','ANTHROPIC_API_KEY','QWEN_API_KEY','DEEPSEEK_API_KEY',
            'SERPER_API_KEY','DO_MODEL_ACCESS_KEY','SUPABASE_URL','SUPABASE_KEY',
            'DISCORD_BOT_TOKEN','INTERNAL_API_KEY','ADMIN_API_KEY','KAGGLE_TUNNEL_URL',
            'KAGGLE_API_KEY','JINA_API_KEY','REDIS_URL','SANDBOX_RUNNER_URL',
            'OLLAMA_BASE_URL','TIER3_ALLOWED_HOSTS'):
    os.environ[key] = ''
os.environ['MCP_ENABLED'] = 'false'
os.environ['AGENT_RUNTIME_ENABLED'] = 'false'
os.environ['MODEL_PRICING_JSON'] = '{}'


@pytest.fixture(autouse=True)
def isolate_external_services(monkeypatch):
    from backend.memory.db import db_helper
    from backend.memory.metrics import IN_MEMORY_LOGS
    from backend.memory.embeddings import embedding_client
    from backend.middleware.rate_limiter import reset_rate_limiters
    from backend.models import kaggle_client, router as model_router
    from backend.search import quota as search_quota
    from backend.search.cache import search_cache, fetch_cache
    from backend.search.fetcher import _neg_fetch_cache, reset_jina_circuit_breaker
    from backend.security import ssrf

    monkeypatch.setattr(db_helper, 'supabase', None)
    db_helper._local_channel_endpoints.clear()
    db_helper._local_guild_endpoints.clear()
    db_helper._local_channel_personas.clear()
    IN_MEMORY_LOGS.clear()
    monkeypatch.setattr(search_quota, '_default_persist_path', lambda: None)
    search_quota.serper_quota.reset()
    search_cache.clear()
    fetch_cache.clear()
    _neg_fetch_cache.clear()
    reset_jina_circuit_breaker()
    reset_rate_limiters()
    model_router._MEDIA_FALLBACK_CACHE.clear()
    ssrf._TIER3_VALIDATED_IPS.clear()
    kaggle_client._PROBE_CACHE.clear()
    embedding_client._cache.clear()
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guard(original, sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            try:
                local = ipaddress.ip_address(address[0]).is_loopback
            except ValueError:
                local = address[0] == 'localhost'
            if not local:
                raise AssertionError('External network connections are forbidden in tests; use a mock or loopback fixture.')
        return original(sock,address)
    monkeypatch.setattr(socket.socket,'connect',lambda sock,address:guard(original_connect,sock,address))
    monkeypatch.setattr(socket.socket,'connect_ex',lambda sock,address:guard(original_connect_ex,sock,address))
