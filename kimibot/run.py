#!/usr/bin/env python3
"""Entry point for the Binance Futures Trading Bot."""

import argparse
import logging
import sys
import time
from pathlib import Path

import config


MAINNET_LOCK_FILE = Path(__file__).parent / "I_UNDERSTAND_I_CAN_LOSE_EVERYTHING.txt"
MAINNET_LOCK_PHRASE = "I accept that I can lose every cent in this account"


def setup_logging(level: str = "INFO") -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), format=fmt)
    logging.getLogger("ccxt").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _enforce_mainnet_lock(log: logging.Logger) -> None:
    """If TESTNET is false, require an explicit confirmation file.

    This is a deliberate speed bump to prevent accidental (or impulsive)
    mainnet runs. The file must exist in the project folder and contain the
    exact phrase. You have to create this yourself — intentionally, sober,
    with money you can afford to lose entirely.
    """
    if config.TESTNET:
        return

    if not MAINNET_LOCK_FILE.exists():
        log.error("=" * 70)
        log.error("MAINNET MODE REQUESTED (TESTNET=false in .env)")
        log.error("")
        log.error("Before the bot will trade with real money, you must create:")
        log.error("  %s", MAINNET_LOCK_FILE)
        log.error("")
        log.error("The file must contain exactly this line (and nothing else matters):")
        log.error("  %s", MAINNET_LOCK_PHRASE)
        log.error("")
        log.error("If you are trading with money you cannot afford to lose,")
        log.error("with borrowed money, or with money needed for essentials,")
        log.error("please do not create this file. The expected outcome is loss.")
        log.error("=" * 70)
        sys.exit(1)

    try:
        contents = MAINNET_LOCK_FILE.read_text()
    except Exception as e:
        log.error("Failed to read %s: %s", MAINNET_LOCK_FILE, e)
        sys.exit(1)

    if MAINNET_LOCK_PHRASE not in contents:
        log.error(
            "%s exists but does not contain the required phrase:\n  %s",
            MAINNET_LOCK_FILE, MAINNET_LOCK_PHRASE,
        )
        sys.exit(1)

    log.warning("=" * 70)
    log.warning("MAINNET MODE — REAL MONEY IS AT RISK")
    log.warning("Starting in 10 seconds. Ctrl-C to abort.")
    log.warning("=" * 70)
    try:
        time.sleep(10)
    except KeyboardInterrupt:
        log.info("Aborted by user.")
        sys.exit(0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Autonomous Binance Futures Trading Bot")
    parser.add_argument("--close-all", action="store_true", help="Close all open positions and exit")
    parser.add_argument("--status", action="store_true", help="Show wallet & position status and exit")
    parser.add_argument("--once", action="store_true", help="Run a single cycle then exit")
    parser.add_argument("--signals-only", action="store_true",
                        help="Run the loop in alert-only mode: scan + Telegram alert + log, no trades")
    parser.add_argument("--hybrid", action="store_true",
                        help="Hybrid mode: bot sends BUY signals you place manually, then auto-manages "
                             "exits (attach SL/TP, alert + auto-close on reversal). One position at a time.")
    parser.add_argument("--report", action="store_true", help="Print a P&L dashboard from the CSV log and exit")
    parser.add_argument("--watch", action="store_true", help="Like --report but auto-refreshes every 30 seconds")
    parser.add_argument("--test-telegram", action="store_true", help="Send a test Telegram message and exit")
    parser.add_argument("--scalp", action="store_true",
                        help="SCALPING MODE: 50-100x leverage, 1m timeframe, 10 trades/day max. "
                             "Target $100-500/day. HIGH RISK — small wallet only.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()

    setup_logging(args.log_level)
    log = logging.getLogger("main")

    # --report / --watch / --test-telegram don't need API keys; handle first.
    if args.report or args.watch:
        import tracking
        if args.watch:
            import os as _os
            try:
                while True:
                    _os.system("clear" if _os.name != "nt" else "cls")
                    print(tracking.format_report())
                    print("\n(auto-refresh every 30s, Ctrl-C to exit)")
                    time.sleep(30)
            except KeyboardInterrupt:
                print("\nbye.")
        else:
            print(tracking.format_report())
        return

    if args.test_telegram:
        import notifier
        if not notifier.enabled():
            print(
                "Telegram not configured. Set TELEGRAM_BOT_TOKEN and "
                "TELEGRAM_CHAT_ID in .env to enable notifications."
            )
            sys.exit(1)
        ok = notifier.send("✅ Test message from your Binance Futures Bot.")
        print("Sent." if ok else "Failed to send — check the bot log for details.")
        return

    if not config.API_KEY or not config.API_SECRET:
        log.error("BINANCE_API_KEY and BINANCE_API_SECRET must be set in .env")
        sys.exit(1)

    if not args.signals_only:
        _enforce_mainnet_lock(log)

    import bot
    from bot import create_exchange, run_cycle, main_loop
    import trader
    import wallet

    if args.signals_only:
        bot.NO_TRADE_MODE = True
        log.info("=" * 60)
        log.info("--signals-only mode: the bot will scan, alert, and log,")
        log.info("but will NOT place any orders.")
        log.info("=" * 60)

    if args.status:
        exchange = create_exchange()
        balance = wallet.get_futures_balance(exchange)
        free = wallet.get_free_balance(exchange)
        initial = wallet.get_initial_balance()
        positions = trader.get_open_positions(exchange)
        print(f"\n{'='*50}")
        print(f"  Futures Balance : {balance:.2f} USDT")
        print(f"  Free Balance    : {free:.2f} USDT")
        print(f"  Initial Balance : {initial:.2f} USDT")
        pnl = balance - initial if initial > 0 else 0
        pnl_pct = (pnl / initial * 100) if initial > 0 else 0
        print(f"  P&L             : {pnl:+.2f} USDT ({pnl_pct:+.1f}%)")
        print(f"  Open Positions  : {len(positions)}")
        for p in positions:
            sym = p.get("symbol", "?")
            side = p.get("side", "?")
            size = p.get("contracts", 0)
            upnl = p.get("unrealizedPnl", 0)
            print(f"    {sym} {side} size={size} uPnL={upnl}")
        print(f"{'='*50}\n")
        return

    if args.close_all:
        exchange = create_exchange()
        log.warning("Closing ALL open positions...")
        trader.close_all_positions(exchange)
        log.info("Done.")
        return

    if args.once:
        exchange = create_exchange()
        run_cycle(exchange)
        return

    if args.hybrid:
        import hybrid
        exchange = create_exchange()
        hybrid.run_hybrid_loop(exchange)
        return

    if args.scalp:
        import bot_scalp
        log.warning("=" * 70)
        log.warning("SCALPING MODE — 50-100x LEVERAGE — EXTREME RISK")
        log.warning("This mode uses high leverage with tight stops.")
        log.warning("You can lose your entire wallet on a single bad trade.")
        if not config.TESTNET:
            log.warning("Starting in 10 seconds. Ctrl-C to abort.")
            try:
                time.sleep(10)
            except KeyboardInterrupt:
                log.info("Aborted.")
                return
        log.warning("=" * 70)
        bot_scalp.run_scalp_loop()
        return

    main_loop()


if __name__ == "__main__":
    main()
