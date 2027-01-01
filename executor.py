"""
executor.py - Standalone Council Execution Engine & Optional External Webhook Bridge.

Triggered when consensus is reached in /exe (Vote & Execute) or /dve (Debate, Vote & Execute) modes.
Supports:
1. Standalone Paper Treasury (default: EXECUTION_MODE=paper) — zero external bot dependencies
2. Optional generic HTTP Webhook dispatch (EXECUTION_MODE=webhook + EXECUTION_WEBHOOK_URL)
3. Optional Telegram Signal Broadcast dispatch (EXECUTION_MODE=telegram + EXECUTION_TELEGRAM_CHAT_ID)
"""

import asyncio
import html
import json
import logging
import math
import os
import re
import secrets
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import aiohttp
from telegram import Bot

import config

logger = logging.getLogger("multi_agent_council.executor")

# Regex pattern for Solana Base58 Token Mint Addresses (32-44 characters)
SOLANA_CA_REGEX = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")

PAPER_WALLET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "paper_wallet.json")


@dataclass
class ExecutionResult:
    """Details of a trade execution attempt."""
    success: bool
    action: str
    mint: str
    amount: float
    message: str
    tx_hash: Optional[str] = None
    duration_seconds: float = 0.0
    dispatch_mode: str = "paper"
    raw_response: Optional[Dict[str, Any]] = None


class StandalonePaperWallet:
    """
    Built-in standalone paper/simulation treasury persisted atomically on disk.
    Allows Chatters Council to run completely standalone without any external trading daemon.
    """

    def __init__(self, filepath: str = PAPER_WALLET_FILE):
        self.filepath = filepath
        self.wallet_id: str = "COUNCIL-PAPER-TREASURY"
        self.sol_balance: float = float(getattr(config, "PAPER_WALLET_INITIAL_SOL", 10.0))
        self.holdings: Dict[str, float] = {}  # mint -> allocated SOL cost basis
        self.usdt_vault_sol: float = 0.0
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.filepath):
            return
        try:
            with open(self.filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.wallet_id = str(data.get("wallet_id") or self.wallet_id)
                bal = float(data.get("sol_balance", self.sol_balance))
                if math.isfinite(bal) and bal >= 0.0:
                    self.sol_balance = bal
                holdings = data.get("holdings")
                if isinstance(holdings, dict):
                    self.holdings = {
                        str(k): float(v)
                        for k, v in holdings.items()
                        if isinstance(v, (int, float)) and math.isfinite(v) and v > 0
                    }
                self.usdt_vault_sol = max(0.0, float(data.get("usdt_vault_sol", 0.0) or 0.0))
        except Exception as e:
            logger.error(f"Error loading standalone paper wallet from {self.filepath}: {e}")

    def _save(self) -> None:
        tmp_path = None
        try:
            parent_dir = os.path.dirname(self.filepath) or "."
            os.makedirs(parent_dir, exist_ok=True)
            payload = {
                "wallet_id": self.wallet_id,
                "sol_balance": round(self.sol_balance, 6),
                "holdings": {k: round(v, 6) for k, v in self.holdings.items()},
                "usdt_vault_sol": round(self.usdt_vault_sol, 6),
            }
            fd, tmp_path = tempfile.mkstemp(prefix=".paper_wallet_", suffix=".tmp", dir=parent_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.filepath)
            tmp_path = None
        except Exception as e:
            logger.error(f"Error saving standalone paper wallet to {self.filepath}: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def execute_trade(self, action: str, mint: str, amount: float) -> Tuple[bool, str, Optional[str]]:
        """Executes a simulated BUY or SELL against the standalone paper treasury."""
        if not math.isfinite(amount) or amount <= 0:
            return False, "Invalid trade amount.", None

        tx_id = f"paper_{secrets.token_hex(12)}"
        if action == "BUY":
            if self.sol_balance < amount:
                return (
                    False,
                    f"Insufficient paper SOL balance (Available: {self.sol_balance:.4f} SOL, Needed: {amount:.4f} SOL).",
                    None,
                )
            self.sol_balance = round(self.sol_balance - amount, 6)
            if mint == config.USDT_SOLANA_MINT:
                self.usdt_vault_sol = round(self.usdt_vault_sol + amount, 6)
            else:
                self.holdings[mint] = round(self.holdings.get(mint, 0.0) + amount, 6)
            self._save()
            return (
                True,
                f"Standalone paper BUY executed ({amount:.4f} SOL). Remaining paper balance: {self.sol_balance:.4f} SOL.",
                tx_id,
            )

        if action == "SELL":
            pct = max(1.0, min(100.0, amount))
            held_sol = self.holdings.get(mint, 0.0)
            if held_sol <= 0.0:
                return False, f"No standalone paper holding found for {mint[:6]}...{mint[-4:]}.", None
            sold_sol = round(held_sol * (pct / 100.0), 6)
            remaining = round(held_sol - sold_sol, 6)
            if remaining <= 1e-6 or pct >= 99.9:
                self.holdings.pop(mint, None)
            else:
                self.holdings[mint] = remaining
            self.sol_balance = round(self.sol_balance + sold_sol, 6)
            self._save()
            return (
                True,
                f"Standalone paper SELL ({pct:.0f}%) executed (~{sold_sol:.4f} SOL returned). Balance: {self.sol_balance:.4f} SOL.",
                tx_id,
            )

        return False, f"Unsupported action '{action}'.", None


paper_wallet = StandalonePaperWallet()


class SignalExtractor:
    """Extracts Solana contract addresses, actions, and trade parameters from prompt & consensus."""

    @classmethod
    def extract(cls, prompt: str, consensus_summary: str = "", reply_text: str = "") -> Tuple[str, str, float, str]:
        """
        Extracts (mint_address, action, amount, symbol) from prompt, consensus, or reply text.
        Defaults: action="BUY", amount=DEFAULT_TRADE_AMOUNT_SOL.
        """
        combined = f"{prompt} {consensus_summary} {reply_text}".strip()

        # 1. Extract Solana Mint Address
        dex_match = re.search(
            r"(?:pump\.fun/(?:coin/)?|pad\.pump\.fun/|dexscreener\.com/solana/|gmgn\.ai/sol/token/|birdeye\.so/token/|solscan\.io/token/|photon-sol\.tinyastro\.io/en/r/|bullx\.io/terminal\?(?:.*address=)?|axiom\.trade/token/|raydium\.io/swap/\?(?:.*outputMint=)?|jup\.ag/swap/(?:[A-Za-z0-9]+-)?)([1-9A-HJ-NP-Za-km-z]{32,44})",
            combined,
            re.IGNORECASE,
        )
        if dex_match:
            mint = dex_match.group(1)
        else:
            cas = SOLANA_CA_REGEX.findall(combined)
            valid_cas = [ca for ca in cas if len(ca) >= 32 and not ca.startswith("http")]
            mint = valid_cas[0] if valid_cas else ""

        # 2. Extract Action: BUY vs SELL
        # Evaluate explicit prompt intent first so AI commentary in consensus_summary
        # (e.g. "low dump risk, no sell pressure") never flips a BUY into a SELL.
        action = "BUY"
        prompt_has_buy = bool(re.search(r"\b(buy|ape|snipe|long)\b", prompt or "", re.IGNORECASE))
        prompt_has_sell = bool(re.search(r"\b(sell|dump|exit|liquidate|short)\b", prompt or "", re.IGNORECASE))
        if prompt_has_sell and not prompt_has_buy:
            action = "SELL"
        elif not prompt_has_buy and not prompt_has_sell:
            if re.search(r"\b(sell|dump|exit|liquidate|short)\b", combined, re.IGNORECASE):
                action = "SELL"

        # 3. Extract Amount (Snaps strictly to allowed investment options)
        amount = config.DEFAULT_TRADE_AMOUNT_SOL
        amt_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:sol|solana)\b", combined, re.IGNORECASE)
        if amt_match:
            try:
                parsed_amt = float(amt_match.group(1))
                if mint == config.USDT_SOLANA_MINT:
                    amount = round(parsed_amt, 4)
                else:
                    amount = config.validate_investment_amount(parsed_amt)
            except ValueError:
                amount = config.DEFAULT_TRADE_AMOUNT_SOL
        elif action == "SELL":
            pct_match = re.search(r"(\d{1,3})\s*%", combined)
            raw_pct = float(pct_match.group(1)) if pct_match else 100.0
            amount = max(1.0, min(100.0, raw_pct))

        # 4. Extract Symbol / Ticker (e.g. $BONK, $WIF)
        sym_match = re.search(r"\$([A-Za-z0-9]{2,10})\b", combined)
        symbol = sym_match.group(1).upper() if sym_match else ""

        return mint, action, amount, symbol


class TradeExecutor:
    """
    Standalone execution router for Council consensus decisions.
    Defaults to built-in paper execution; optionally dispatches to any configured
    generic HTTP webhook or Telegram channel without coupling to any specific bot.
    """

    @staticmethod
    def _effective_mode() -> str:
        mode = (
            getattr(config, "EXECUTION_MODE", "")
            or getattr(config, "MSNIFFER_DISPATCH_MODE", "")
            or "paper"
        ).strip().lower()
        return mode

    @staticmethod
    def _effective_webhook_url() -> str:
        return (
            getattr(config, "EXECUTION_WEBHOOK_URL", "")
            or getattr(config, "MSNIFFER_WEBHOOK_URL", "")
            or ""
        ).strip()

    @staticmethod
    def _effective_secret() -> str:
        return (
            getattr(config, "EXECUTION_SECRET", "")
            or getattr(config, "MSNIFFER_SECRET", "")
            or ""
        ).strip()

    @staticmethod
    def _effective_telegram_chat() -> str:
        return (
            getattr(config, "EXECUTION_TELEGRAM_CHAT_ID", "")
            or getattr(config, "MSNIFFER_CHAT_ID", "")
            or ""
        ).strip()

    @classmethod
    def _derive_health_url(cls) -> Optional[str]:
        """Derives /health URL from the configured external webhook URL, if set."""
        webhook_url = cls._effective_webhook_url()
        if not webhook_url:
            return None
        try:
            parts = urllib.parse.urlsplit(webhook_url)
            if parts.scheme in ("http", "https") and parts.netloc:
                return f"{parts.scheme}://{parts.netloc}/health"
        except Exception:
            pass
        return None

    @classmethod
    async def get_wallet_status(cls) -> Dict[str, Any]:
        """Returns treasury wallet status from standalone paper wallet or configured external webhook."""
        mode = cls._effective_mode()
        health_url = cls._derive_health_url()

        if mode == "paper" or not health_url:
            return {
                "online": True,
                "mode": "paper",
                "wallet": paper_wallet.wallet_id,
                "sol_balance": float(paper_wallet.sol_balance),
                "execution_user_id": 0,
            }

        headers = {}
        secret = cls._effective_secret()
        if secret:
            headers["X-Orchestrator-Secret"] = secret
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4.0)) as session:
                async with session.get(health_url, headers=headers) as response:
                    if response.status == 200:
                        data = await response.json()
                        return {
                            "online": True,
                            "mode": "webhook",
                            "wallet": data.get("execution_wallet", ""),
                            "sol_balance": float(data.get("sol_balance", 0.0) or 0.0),
                            "execution_user_id": data.get("execution_user_id", 0),
                        }
        except Exception as e:
            logger.debug(f"Could not connect to external execution health endpoint ({health_url}): {e}")

        return {
            "online": False,
            "mode": mode,
            "wallet": "Unavailable",
            "sol_balance": 0.0,
            "execution_user_id": 0,
        }

    @classmethod
    async def execute_consensus(
        cls,
        prompt: str,
        consensus_text: str,
        yes_count: int,
        total_votes: int,
        broadcaster_bot: Optional[Bot] = None,
        reply_to_chat_id: Optional[int] = None,
    ) -> ExecutionResult:
        """
        Entry point for executing approved council consensus.
        Runs standalone via built-in paper treasury by default, or dispatches via
        configured webhook / Telegram when explicitly enabled.
        """
        start_time = time.time()
        dispatch_mode = cls._effective_mode()
        mint, action, amount, symbol = SignalExtractor.extract(prompt, consensus_text)

        if not mint:
            return ExecutionResult(
                success=False,
                action=action,
                mint="",
                amount=amount,
                message="No valid Solana Contract Address (CA) was detected in the prompt or council consensus.",
                duration_seconds=time.time() - start_time,
                dispatch_mode=dispatch_mode,
            )

        # CRITICAL SAFETY INVARIANT: Bot is NEVER permitted to automatically sell USDT back to SOL
        if mint == config.USDT_SOLANA_MINT and action == "SELL":
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message="SECURITY VIOLATION: Automated conversion of USDT to SOL is strictly prohibited. Only the Admin can manually swap USDT.",
                duration_seconds=time.time() - start_time,
                dispatch_mode=dispatch_mode,
            )

        # Pre-execution treasury check: verify wallet has sufficient SOL
        wallet_info = await cls.get_wallet_status()
        if wallet_info.get("online") and action == "BUY":
            sol_bal = wallet_info.get("sol_balance", 0.0)
            if sol_bal < amount:
                raw_wallet = str(wallet_info.get("wallet") or "N/A")
                wallet_display = (
                    f"{raw_wallet[:6]}...{raw_wallet[-4:]}"
                    if len(raw_wallet) >= 10
                    else raw_wallet
                )
                return ExecutionResult(
                    success=False,
                    action=action,
                    mint=mint,
                    amount=amount,
                    message=(
                        f"Execution halted: Insufficient SOL balance in wallet {wallet_display} "
                        f"(Available: {sol_bal:.4f} SOL, Required: {amount:.2f} SOL). "
                        f"Please fund the wallet to execute trades."
                    ),
                    duration_seconds=time.time() - start_time,
                    dispatch_mode=dispatch_mode,
                    raw_response=wallet_info,
                )

        approval_pct = (yes_count / total_votes * 100.0) if total_votes > 0 else 0.0
        reason = (
            f"Council Consensus PASSED ({yes_count}/{total_votes} YES, "
            f"{approval_pct:.0f}% approval). Prompt: {prompt[:120]}"
        )

        # Standalone Paper Execution (Default)
        if dispatch_mode == "paper":
            ok, msg, tx_id = paper_wallet.execute_trade(action, mint, amount)
            return ExecutionResult(
                success=ok,
                action=action,
                mint=mint,
                amount=amount,
                message=msg,
                tx_hash=tx_id,
                duration_seconds=time.time() - start_time,
                dispatch_mode="paper",
                raw_response={"paper_sol_balance": paper_wallet.sol_balance},
            )

        result: Optional[ExecutionResult] = None

        if dispatch_mode in ("webhook", "all"):
            result = await cls._dispatch_webhook(mint, action, amount, symbol, reason, start_time)

        if dispatch_mode in ("telegram", "all") and (not result or not result.success or dispatch_mode == "all"):
            tg_result = await cls._dispatch_telegram(
                mint, action, amount, symbol, reason, broadcaster_bot, reply_to_chat_id, start_time
            )
            if not result or (not result.success and tg_result.success):
                result = tg_result

        if not result:
            result = ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message=f"No execution dispatcher succeeded for mode '{dispatch_mode}'.",
                duration_seconds=time.time() - start_time,
                dispatch_mode=dispatch_mode,
            )

        return result

    @classmethod
    async def _dispatch_webhook(
        cls, mint: str, action: str, amount: float, symbol: str, reason: str, start_time: float
    ) -> ExecutionResult:
        """Dispatches an HTTP POST request to an optional configured external execution webhook."""
        url = cls._effective_webhook_url()
        if not url:
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message="No external EXECUTION_WEBHOOK_URL configured. Switch to EXECUTION_MODE=paper for standalone mode or configure EXECUTION_WEBHOOK_URL.",
                duration_seconds=time.time() - start_time,
                dispatch_mode="webhook",
            )

        secret = cls._effective_secret()
        payload = {
            "action": action,
            "mint": mint,
            "amount": amount,
            "symbol": symbol,
            "slippage_bps": config.DEFAULT_SLIPPAGE_BPS,
            "reason": reason,
        }
        headers = {"Content-Type": "application/json"}
        if secret:
            headers["X-Orchestrator-Secret"] = secret

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20.0)) as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    duration = time.time() - start_time
                    status = response.status
                    try:
                        data = await response.json()
                    except Exception:
                        raw_body = await response.text()
                        data = {"error": raw_body.strip() if raw_body else f"HTTP status {status}"}

                    is_success = bool(data.get("success", True)) if status in (200, 201) else False
                    tx_hash = data.get("tx_hash") or data.get("signature") or data.get("tx")

                    if is_success:
                        msg = data.get("message") or f"Dispatched successfully to execution webhook via HTTP ({status})"
                    else:
                        err_detail = data.get("error") or data.get("message") or data.get("detail") or f"HTTP status {status}"
                        msg = f"Execution webhook notice: {err_detail}"

                    return ExecutionResult(
                        success=is_success,
                        action=action,
                        mint=mint,
                        amount=amount,
                        message=msg,
                        tx_hash=tx_hash,
                        duration_seconds=duration,
                        dispatch_mode="webhook",
                        raw_response=data,
                    )

        except (asyncio.TimeoutError, aiohttp.ServerTimeoutError):
            logger.warning(f"Execution webhook timed out after 20s at {url}")
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message="Webhook request timed out after 20s. External executor may still be processing.",
                duration_seconds=time.time() - start_time,
                dispatch_mode="webhook",
            )
        except aiohttp.ClientConnectorError as e:
            logger.warning(f"Could not connect to execution webhook at {url}: {e}")
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message=f"Webhook connection error: endpoint unreachable at {url} ({e})",
                duration_seconds=time.time() - start_time,
                dispatch_mode="webhook",
            )
        except Exception as e:
            err_msg = str(e) or type(e).__name__
            logger.error(f"Error dispatching webhook to {url}: {err_msg}", exc_info=True)
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message=f"Webhook dispatch exception: {err_msg}",
                duration_seconds=time.time() - start_time,
                dispatch_mode="webhook",
            )

    @classmethod
    async def _dispatch_telegram(
        cls,
        mint: str,
        action: str,
        amount: float,
        symbol: str,
        reason: str,
        broadcaster_bot: Optional[Bot],
        reply_to_chat_id: Optional[int],
        start_time: float,
    ) -> ExecutionResult:
        """Dispatches a structured Telegram consensus signal to a configured target chat."""
        target_chat = cls._effective_telegram_chat() or (str(reply_to_chat_id) if reply_to_chat_id else "")
        if not broadcaster_bot or not target_chat:
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message="Cannot dispatch Telegram signal: No active bot or target chat configured.",
                duration_seconds=time.time() - start_time,
                dispatch_mode="telegram",
            )

        cmd_text = f"/signal {action} {mint} {amount} {config.DEFAULT_SLIPPAGE_BPS}"

        try:
            sent_msg = await broadcaster_bot.send_message(
                chat_id=target_chat,
                text=cmd_text,
                parse_mode=None,
            )
            return ExecutionResult(
                success=True,
                action=action,
                mint=mint,
                amount=amount,
                message=f"Dispatched signal '{action} {mint}' via Telegram (Chat: {target_chat})",
                duration_seconds=time.time() - start_time,
                dispatch_mode="telegram",
                raw_response={"message_id": sent_msg.message_id},
            )
        except Exception as e:
            logger.error(f"Error dispatching Telegram signal to {target_chat}: {e}")
            return ExecutionResult(
                success=False,
                action=action,
                mint=mint,
                amount=amount,
                message=f"Telegram dispatch failed: {str(e)}",
                duration_seconds=time.time() - start_time,
                dispatch_mode="telegram",
            )


# Backward-compatible alias so existing imports continue working seamlessly
MSnifferExecutor = TradeExecutor


def format_execution_announcement(result: ExecutionResult) -> str:
    """Formats the execution outcome into a clean Telegram HTML message for the group."""
    status_icon = "🚀" if result.success else "⚠️"
    status_title = "EXECUTION SIGNAL DISPATCHED" if result.success else "EXECUTION DISPATCH NOTICE"
    action_badge = "🟢 BUY" if result.action == "BUY" else "🔴 SELL"
    amount_str = f"{result.amount:.2f} SOL" if result.action == "BUY" else f"{result.amount:.1f}%"

    lines = [
        f"{status_icon} <b>{status_title}</b>",
        "───────────────────────────────",
        f"🎯 <b>Action:</b> {action_badge} (<code>{amount_str}</code>)",
        f"🪙 <b>Target CA:</b> <code>{html.escape(result.mint)}</code>" if result.mint else "🪙 <b>Target CA:</b> <i>None</i>",
        f"📡 <b>Channel:</b> <code>{html.escape(result.dispatch_mode.upper())}</code>",
        f"⚡ <b>Latency:</b> <code>{result.duration_seconds:.2f}s</code>",
        f"📋 <b>Outcome:</b> <i>{html.escape(result.message)}</i>",
    ]

    if result.tx_hash and not str(result.tx_hash).startswith("paper_"):
        solscan_url = f"https://solscan.io/tx/{html.escape(result.tx_hash, quote=True)}"
        lines.append(f"🔗 <a href='{solscan_url}'>View Solana Transaction</a>")
    elif result.mint:
        dex_url = f"https://dexscreener.com/solana/{html.escape(result.mint, quote=True)}"
        lines.append(f"📊 <a href='{dex_url}'>View DexScreener Chart</a>")

    lines.append("───────────────────────────────")
    return "\n".join(lines)
