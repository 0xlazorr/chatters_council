import asyncio
import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

import config
from executor import MSnifferExecutor, SignalExtractor
import telemetry
from vault import ProfitVaultManager


def test_signal_extractor_does_not_flip_buy_to_sell_from_consensus_commentary():
    mint = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    prompt = f"BUY 0.25 SOL of {mint}"
    consensus = "Low dump risk, no insider sell pressure, clean liquidity. Vote YES."
    extracted_mint, action, amount, _ = SignalExtractor.extract(prompt, consensus)
    assert extracted_mint == mint
    assert action == "BUY"
    assert amount == 0.25

    # Explicit SELL in prompt still extracts SELL
    _, sell_action, sell_pct, _ = SignalExtractor.extract(f"SELL 50% of {mint}", "Taking profit")
    assert sell_action == "SELL"
    assert sell_pct == 50.0


def test_wallet_status_derives_url_and_sends_secret_header():
    captured = {}

    class FakeResp:
        status = 200
        async def json(self):
            return {"execution_wallet": "Wallet111111", "sol_balance": 2.5, "execution_user_id": 42}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass
        def get(self, url, headers=None):
            captured["url"] = url
            captured["headers"] = headers or {}
            return FakeResp()
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    with patch.object(config, "EXECUTION_MODE", "webhook"), \
         patch.object(config, "EXECUTION_WEBHOOK_URL", "http://127.0.0.1:9099/trade"), \
         patch.object(config, "EXECUTION_SECRET", "top_secret_token"), \
         patch("executor.aiohttp.ClientSession", FakeSession):
        status = asyncio.run(MSnifferExecutor.get_wallet_status())

    assert status["online"] is True
    assert status["sol_balance"] == 2.5
    assert captured["url"] == "http://127.0.0.1:9099/health"
    assert captured["headers"].get("X-Orchestrator-Secret") == "top_secret_token"


def test_standalone_paper_execution_works_without_external_daemon():
    from executor import StandalonePaperWallet, TradeExecutor
    import executor as exec_mod

    mint = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    with tempfile.TemporaryDirectory() as tmpdir:
        pw = StandalonePaperWallet(filepath=os.path.join(tmpdir, "paper.json"))
        pw.sol_balance = 5.0
        with patch.object(config, "EXECUTION_MODE", "paper"), \
             patch.object(config, "EXECUTION_WEBHOOK_URL", ""), \
             patch.object(exec_mod, "paper_wallet", pw):
            status = asyncio.run(TradeExecutor.get_wallet_status())
            assert status["online"] is True
            assert status["mode"] == "paper"
            assert status["sol_balance"] == 5.0

            buy_res = asyncio.run(TradeExecutor.execute_consensus(
                prompt=f"BUY 0.50 SOL of {mint}",
                consensus_text="Low dump risk, strong liquidity",
                yes_count=5,
                total_votes=5,
            ))
            assert buy_res.success is True
            assert buy_res.dispatch_mode == "paper"
            assert pw.sol_balance == 4.5

            sell_res = asyncio.run(TradeExecutor.execute_consensus(
                prompt=f"SELL 100% of {mint}",
                consensus_text="Taking profit",
                yes_count=5,
                total_votes=5,
            ))
            assert sell_res.success is True
            assert pw.sol_balance == 5.0

            # One-way USDT safety invariant still enforced in standalone mode
            usdt_sell = asyncio.run(TradeExecutor.execute_consensus(
                prompt=f"SELL 100% of {config.USDT_SOLANA_MINT}",
                consensus_text="Should be blocked",
                yes_count=5,
                total_votes=5,
            ))
            assert usdt_sell.success is False
            assert "SECURITY VIOLATION" in usdt_sell.message


def test_telemetry_reads_rugcheck_token_authorities_and_marks_missing_unverified():
    mint = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    dex_payload = json.dumps({
        "pairs": [
            {"chainId": "ethereum", "liquidity": {"usd": 9999999}, "baseToken": {"name": "FakeETH", "symbol": "FETH"}},
            {"chainId": "solana", "liquidity": {"usd": 50000}, "priceUsd": "0.01", "baseToken": {"name": "RealSol", "symbol": "RSOL"}},
        ]
    }).encode()
    rug_honeypot = json.dumps({
        "token": {"mintAuthority": "AttackerMintAuth11111", "freezeAuthority": "AttackerFreezeAuth111"},
        "tokenMeta": {"name": "RealSol", "symbol": "RSOL"},
        "score": 5000,
        "topHolders": [{"pct": "42.5%"}],
    }).encode()

    class FakeHttpResp:
        def __init__(self, body):
            self._body = body
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=6):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "dexscreener.com" in url:
            return FakeHttpResp(dex_payload)
        if "rugcheck.xyz" in url:
            return FakeHttpResp(rug_honeypot)
        raise RuntimeError("unexpected url")

    with patch("telemetry.urllib.request.urlopen", side_effect=fake_urlopen):
        dossier = asyncio.run(telemetry.fetch_token_dossier(mint))

    assert dossier is not None
    assert dossier["name"] == "RealSol"
    assert "ACTIVE" in dossier["mint_authority"]
    assert "ACTIVE" in dossier["freeze_authority"]
    assert dossier["top1_pct"] == 42.5

    # When RugCheck fails, authorities must be UNVERIFIED (not REVOKED!)
    def fake_urlopen_no_rug(req, timeout=6):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "dexscreener.com" in url:
            return FakeHttpResp(dex_payload)
        raise OSError("rugcheck down")

    with patch("telemetry.urllib.request.urlopen", side_effect=fake_urlopen_no_rug):
        dossier2 = asyncio.run(telemetry.fetch_token_dossier(mint))

    assert "UNVERIFIED" in dossier2["mint_authority"]
    assert "UNVERIFIED" in dossier2["freeze_authority"]


def test_vault_rejects_nan_and_inf():
    with tempfile.TemporaryDirectory() as tmpdir:
        vm = ProfitVaultManager(filepath=os.path.join(tmpdir, "vault.json"))
        ok_nan, _ = vm.set_threshold(float("nan"))
        ok_inf, _ = vm.set_threshold(float("inf"))
        assert not ok_nan
        assert not ok_inf
        with pytest.raises(ValueError):
            vm.reset_baseline(float("nan"))
