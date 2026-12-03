#!/usr/bin/env python3
"""Telegram bot for the day-trader-skill pack (all 11 skills).

Each command runs the skill's own Python script as a subprocess and sends the
report back to Telegram. Nothing here places an order: trader-broker only
shows tickets and records your yes. Paper trading is the pack's default.

Setup: see BOT_README.md. Needs: pip install -r requirements.txt
"""
import asyncio
import html
import json
import logging
import os
import re
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("daytrader-bot")

# ---------------------------------------------------------------- settings --


def load_env(path):
    """Tiny .env reader (no extra dependency)."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(ROOT / ".env")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "6050583747:AAHl8YpsDKTQL47FgmwaGeA8y6z29O4Jzm8")
ALLOWED = {int(x) for x in re.findall(r"\d+", os.environ.get("ALLOWED_USER_IDS", "6446529683"))}
AUTO_ALERTS = os.environ.get("AUTO_ALERTS", "1") == "1"
PELOSI_MEMBER = os.environ.get("PELOSI_MEMBER", "Pelosi")
MAX_CHUNK = 3500

# Flags a Telegram user may not pass: they point at arbitrary files/paths.
# (--write is added by the bot itself where the pipeline needs it.)
BLOCKED_FLAGS = {
    "--offline", "--out", "--pdf-dir", "--state", "--rules", "--prices-out",
    "--config", "--orders", "--portfolio", "--risk", "--plan", "--from",
    "--metrics", "--watchlist", "--universe", "--targets", "--write",
    "--now", "--today", "--user-agent",
}

SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,12}$")

# ---------------------------------------------------------------- commands --
# name -> script, fixed leading args, how bare words are read, auto flags,
#         timeout seconds, one-line help
COMMANDS = {
    # 1 scanner
    "universe": dict(script="trader-scanner/scan.py", pre=["universe"], timeout=600,
                     help="download the Nasdaq/NYSE symbol list (run once)"),
    "scan_daily": dict(script="trader-scanner/scan.py", pre=["daily"], bare="--symbols",
                       timeout=1800, help="pre-market setups. /scan_daily [TSLA AAPL] [--limit 300]"),
    "scan_orb": dict(script="trader-scanner/scan.py", pre=["orb"], bare="--symbols",
                     timeout=1800, help="opening-range breakouts. /scan_orb [TSLA AAPL] [--limit 300]"),
    # 2 news
    "news": dict(script="trader-news/news.py", pre=[], bare="--tickers", timeout=180,
                 help="news + SEC filings. /news TSLA AAPL [--hours 12]"),
    # 3 entry
    "entry": dict(script="trader-entry/entry.py", pre=["check"], bare="positional",
                  auto=["--write"], timeout=120,
                  help="is the setup triggered? /entry TSLA [--setup orb]"),
    "entry_list": dict(script="trader-entry/entry.py", pre=["watchlist"], timeout=300,
                       help="check every hit in the scanner watchlist"),
    # 4 exit
    "exit_plan": dict(script="trader-exit/exit.py", pre=["plan"], auto=["--write"], timeout=120,
                      help="stop + target from the last /entry. /exit_plan [--stop or-low --target 1.5R]"),
    "exit_show": dict(script="trader-exit/exit.py", pre=["show"], timeout=60,
                      help="show the current plan"),
    # 5 time machine
    "replay": dict(script="trader-timemachine/timemachine.py", pre=["run"], auto=["--write"],
                   timeout=900, help="10,000 simulated sessions + history. /replay [--replays 10000]"),
    "replay_chart": dict(script="trader-timemachine/timemachine.py", pre=["chart"], timeout=900,
                         help="ASCII fan chart of the replay"),
    # 6 risk
    "risk": dict(script="trader-risk/check.py", pre=[], timeout=120,
                 help="check proposed orders against your limits (PASS/BLOCK)"),
    # 7 budget
    "size": dict(script="trader-budget/size.py", pre=[], auto=["--write"], timeout=120,
                 help="position size. /size [--budget 5000] [--limit]"),
    # 8 broker (tickets only, never places orders)
    "ticket": dict(script="trader-broker/ticket.py", pre=["show"], timeout=60,
                   help="show order ticket(s)"),
    "tradelog": dict(script="trader-broker/ticket.py", pre=["log"], timeout=60,
                     help="today's broker decisions"),
    # 9 alerts
    "clock": dict(script="trader-alerts/alerts.py", pre=["clock"], timeout=30,
                  help="is the NYSE open?"),
    "quote": dict(script="trader-alerts/alerts.py", pre=["quote"], bare="positional",
                  auto=["--write"], timeout=120, help="delayed quotes. /quote TSLA AAPL"),
    "alerts": dict(script="trader-alerts/alerts.py", pre=["list"], timeout=30,
                   help="list alert rules"),
    "alert_add": dict(script="trader-alerts/alerts.py", pre=["add"], timeout=30,
                      help="/alert_add --symbol TSLA --above 400  |  --from-plan"),
    "alert_check": dict(script="trader-alerts/alerts.py", pre=["check"], timeout=120,
                        help="check every rule now"),
    # 10 analyst
    "earnings": dict(script="trader-analyst/facts.py", pre=[], bare="positional", timeout=180,
                     help="earnings reader. /earnings AAPL KO [--quarters 4]"),
    # 11 pelosi
    "pelosi": dict(script="trader-pelosi/ptr.py", pre=["index", "--member", PELOSI_MEMBER],
                   timeout=180, help="latest Congress trade filings. /pelosi [--limit 10]"),
    "pelosi_new": dict(script="trader-pelosi/ptr.py", pre=["new", "--member", PELOSI_MEMBER],
                       timeout=300, help="filings not seen at the last check"),
}

# ----------------------------------------------------------------- running --


class ArgError(ValueError):
    pass


def build_args(spec, tokens):
    """Turn the words after /command into a safe argv for the script."""
    for t in tokens:
        flag = t.split("=", 1)[0]
        if flag in BLOCKED_FLAGS:
            raise ArgError(f"{flag} is not allowed from Telegram")
    bare, rest = [], list(tokens)
    mode = spec.get("bare")
    if mode:
        while rest and not rest[0].startswith("-"):
            bare.append(rest.pop(0))
        syms = [s.strip().upper() for b in bare for s in b.split(",") if s.strip()]
        for s in syms:
            if not SYMBOL_RE.match(s):
                raise ArgError(f"bad symbol: {s}")
    else:
        syms = []
    argv = list(spec["pre"])
    if mode == "--symbols" and syms:
        argv += ["--symbols", ",".join(syms)]
    elif mode == "--tickers" and syms:
        argv += ["--tickers", *syms]
    elif mode == "positional":
        argv += syms
    argv += rest + spec.get("auto", [])
    return argv


async def run_script(script, argv, timeout):
    """Run one skill script from the project root. Returns (exit_code, text)."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / script), *argv,
        cwd=str(ROOT), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"Timed out after {timeout}s. Try a smaller --limit."
    return proc.returncode, out.decode("utf-8", "replace").strip() or "(no output)"


def chunks(text, size=MAX_CHUNK):
    text = text.strip() or "(empty)"
    while text:
        if len(text) <= size:
            yield text
            return
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        yield text[:cut]
        text = text[cut:].lstrip("\n")


async def send(bot, chat_id, text):
    for part in chunks(text):
        await bot.send_message(chat_id, f"<pre>{html.escape(part)}</pre>", parse_mode="HTML")


# ----------------------------------------------------------------- handlers --


def authorized(update):
    u = update.effective_user
    return bool(u and u.id in ALLOWED)


def make_handler(name, spec):
    async def handler(update, context):
        if not authorized(update):
            return
        try:
            tokens = shlex.split(" ".join(context.args or []))
            argv = build_args(spec, tokens)
        except (ArgError, ValueError) as e:
            await update.message.reply_text(f"Error: {e}")
            return
        await update.message.reply_text(f"Running /{name} ...")
        code, out = await run_script(spec["script"], argv, spec["timeout"])
        await send(context.bot, update.effective_chat.id, out)
    return handler


async def help_cmd(update, context):
    if not authorized(update):
        return
    lines = ["Day Trader bot (paper trading default, no auto orders)\n"]
    for n, s in COMMANDS.items():
        lines.append(f"/{n} - {s['help']}")
    lines += [
        "/approve N yes - record your yes for ticket N",
        "/decline N - record a no for ticket N",
        "/flatten SYMBOL [qty] - build a sell ticket to close a position",
        "/setup - create trader/config.json from the example",
        "\nTypical trade: /scan_orb -> /news -> /entry -> /exit_plan -> /replay -> /size -> /risk -> /ticket -> /approve",
    ]
    await send(context.bot, update.effective_chat.id, "\n".join(lines))


async def approve_cmd(update, context):
    if not authorized(update):
        return
    args = context.args or []
    if len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text("Usage: /approve 1 yes   (ticket number, then your reply, e.g. yes)")
        return
    reply = " ".join(args[1:])
    code, out = await run_script("trader-broker/ticket.py",
                                 ["approve", "--index", args[0], "--reply", reply], 60)
    if "Recorded your yes" in out:
        out += ("\n\nThe bot does NOT place the order. Place exactly this order yourself "
                "in your broker (paper account), or through the Alpaca connector in Claude.")
    await send(context.bot, update.effective_chat.id, out)


async def decline_cmd(update, context):
    if not authorized(update):
        return
    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Usage: /decline 1")
        return
    _, out = await run_script("trader-broker/ticket.py", ["decline", "--index", args[0]], 60)
    await send(context.bot, update.effective_chat.id, out)


async def flatten_cmd(update, context):
    if not authorized(update):
        return
    args = context.args or []
    if not args or not SYMBOL_RE.match(args[0]):
        await update.message.reply_text("Usage: /flatten TSLA [qty]")
        return
    argv = ["flatten", "--symbol", args[0].upper()]
    if len(args) > 1 and args[1].isdigit():
        argv += ["--qty", args[1]]
    _, out = await run_script("trader-broker/ticket.py", argv, 60)
    await send(context.bot, update.effective_chat.id, out)


async def setup_cmd(update, context):
    if not authorized(update):
        return
    dest = ROOT / "trader" / "config.json"
    dest.parent.mkdir(exist_ok=True)
    if dest.exists():
        msg = "trader/config.json already exists. Edit it on the server to change limits."
    else:
        src = ROOT / "trader-budget" / "config.example.json"
        cfg = json.loads(src.read_text())
        ua = os.environ.get("SEC_USER_AGENT")
        if ua:
            cfg["sec_user_agent"] = ua
        cfg["paper"] = True
        dest.write_text(json.dumps(cfg, indent=2))
        msg = "Created trader/config.json (paper=true). Edit budget and limits on the server."
    await update.message.reply_text(msg)


# ----------------------------------------------------------- background jobs --


async def market_open():
    code, out = await run_script("trader-alerts/alerts.py", ["clock", "--json"], 30)
    try:
        return bool(json.loads(out).get("market", {}).get("open"))
    except Exception:
        return False


async def notify(bot, text):
    for uid in ALLOWED:
        try:
            await send(bot, uid, text)
        except Exception as e:  # user may not have started the bot yet
            log.warning("notify %s failed: %s", uid, e)


async def job_alerts(context):
    if not await market_open():
        return
    code, out = await run_script("trader-alerts/alerts.py", ["check", "--json"], 120)
    try:
        rings = json.loads(out).get("rings") or []
    except Exception:
        return
    if rings:
        await notify(context.bot, "ALERT\n" + json.dumps(rings, indent=1))


async def job_news(context):
    if not await market_open():
        return
    code, out = await run_script("trader-news/news.py", ["--json"], 180)
    try:
        data = json.loads(out)
    except Exception:
        return
    items = (data.get("items") or []) + (data.get("moves") or [])
    if items:
        await notify(context.bot, "NEWS\n" + json.dumps(items, indent=1)[:6000])


async def job_pelosi(context):
    code, out = await run_script("trader-pelosi/ptr.py",
                                 ["new", "--member", PELOSI_MEMBER, "--json"], 300)
    try:
        data = json.loads(out)
    except Exception:
        return
    if data.get("new"):
        await notify(context.bot, "NEW CONGRESS FILING\n" + json.dumps(data, indent=1)[:6000])


# --------------------------------------------------------------------- main --


def main():
    if not TOKEN or not ALLOWED:
        sys.exit("Set TELEGRAM_BOT_TOKEN and ALLOWED_USER_IDS in .env (see .env.example).")
    from telegram.ext import Application, CommandHandler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    app = Application.builder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler(["start", "help"], help_cmd))
    app.add_handler(CommandHandler("approve", approve_cmd))
    app.add_handler(CommandHandler("decline", decline_cmd))
    app.add_handler(CommandHandler("flatten", flatten_cmd))
    app.add_handler(CommandHandler("setup", setup_cmd))
    for name, spec in COMMANDS.items():
        app.add_handler(CommandHandler(name, make_handler(name, spec)))

    if AUTO_ALERTS and app.job_queue:
        app.job_queue.run_repeating(job_alerts, interval=60, first=20)
        app.job_queue.run_repeating(job_news, interval=900, first=60)
        app.job_queue.run_repeating(job_pelosi, interval=6 * 3600, first=120)
    elif AUTO_ALERTS:
        log.warning("job-queue extra missing: pip install 'python-telegram-bot[job-queue]'")

    log.info("bot running; allowed users: %s", sorted(ALLOWED))
    app.run_polling()


if __name__ == "__main__":
    main()
