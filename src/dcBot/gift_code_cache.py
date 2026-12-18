import aiohttp
import asyncio
import random
import re
import discord
from discord.ext import tasks
from datetime import datetime
from typing import Dict, Any, Callable, List, Optional, Tuple

from giftcode_api.redeem import redeem_giftcode_for_all_players
from config.config import GIFT_CODE_CHECK_INTERVAL_HOURS
from dcBot.alliance_sync import onboard_new_members
from services.mightpulse_client import MightPulseClient
from services.player_sync import refresh_all_players

WIKI_URL = "https://kingshotwiki.com/giftcodes/"


class GiftCodeCacheManager:
    def __init__(
        self,
        bot: discord.Client,
        bot_data: Dict[str, Any],
        save_data_func: Callable[[Dict[str, Any]], None],
        mightpulse_client: MightPulseClient,
    ):
        self.bot = bot
        self.bot_data = bot_data
        self.save_data = save_data_func
        self.mightpulse_client = mightpulse_client
        self.api_url = "https://kingshot.net/api/gift-codes"

        self.check_codes.change_interval(hours=self._get_stored_interval())
        self.check_codes.start()

    def _get_stored_interval(self) -> int:
        config = self.bot_data.get("botConfig", {})
        stored = config.get("gift_code_check_interval_hours")
        if stored is not None:
            return max(1, int(stored))
        return GIFT_CODE_CHECK_INTERVAL_HOURS

    def set_interval(self, hours: int) -> None:
        hours = max(1, int(hours))
        if "botConfig" not in self.bot_data:
            self.bot_data["botConfig"] = {}
        self.bot_data["botConfig"]["gift_code_check_interval_hours"] = hours
        self.save_data(self.bot_data)
        self.check_codes.change_interval(hours=hours)

    def unload(self):
        self.check_codes.cancel()

    def _is_code_valid(self, code_data: Dict[str, Any]) -> bool:
        expires_at = code_data.get("expiresAt")
        if expires_at is None:
            return True
        try:
            expiry_time = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
            return expiry_time > datetime.now(expiry_time.tzinfo)
        except (ValueError, AttributeError):
            return False

    async def _fetch_wiki_codes(self, session: aiohttp.ClientSession) -> Optional[List[str]]:
        """
        Scrape active codes from the wiki gift code page.
        Returns a list of code strings on success, or None if the fetch failed
        (so callers can distinguish "no codes listed" from "fetch error").

        Page structure (as of 2026-06):
          <p><strong>Active Codes:</strong></p>   <- NOT a heading tag
          <ul>...<ul>...<ul>...<ul>
            <li><span class="code">CODENAME</span><button>Copy</button></li>
        Codes live in <span class="code">, not in <h> tags.
        """
        try:
            async with session.get(
                WIKI_URL,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    print(f"⚠️ Wiki gift code page returned HTTP {response.status}")
                    return None
                html = await response.text()

            # Skip <head> to avoid matching "Active Codes" inside meta description tags
            body_start = html.lower().find('<body')
            search_html = html[body_start:] if body_start != -1 else html

            # Find the "Active Codes:" label in the page body
            section_match = re.search(r'Active\s+Codes\s*:', search_html, re.IGNORECASE)
            if not section_match:
                print("⚠️ Could not find 'Active Codes' section on wiki page")
                return []

            # Bound the window to avoid spilling into other sections (e.g. Concierge codes)
            section_html = search_html[section_match.start():]
            stop = re.search(r'Concierge|<h[1-6][^>]*>', section_html, re.IGNORECASE)
            if stop:
                section_html = section_html[:stop.start()]

            # Codes are in <span class="code">
            raw = re.findall(
                r'<span[^>]+class=["\']code["\'][^>]*>(.*?)</span>',
                section_html,
                re.DOTALL | re.IGNORECASE,
            )
            codes = []
            for item in raw:
                text = re.sub(r'<[^>]+>', '', item).strip()
                if text and re.fullmatch(r'[A-Za-z0-9]{3,30}', text):
                    codes.append(text)

            return codes

        except Exception as e:
            print(f"⚠️ Failed to fetch wiki gift codes: {e}")
            return None

    @tasks.loop(hours=1)
    async def check_codes(self):
        try:
            async with aiohttp.ClientSession() as session:
                # --- Fetch from API ---
                api_gift_codes = []
                try:
                    async with session.get(self.api_url) as response:
                        if response.status == 200:
                            data = await response.json()
                            api_gift_codes = data.get("data", {}).get("giftCodes", [])
                        else:
                            print(f"❌ Failed to check gift codes from API: HTTP {response.status}")
                except Exception as e:
                    print(f"❌ API gift code fetch error: {e}")

                # --- Fetch from wiki ---
                wiki_codes = await self._fetch_wiki_codes(session)
                # None  → fetch failed (be conservative, don't invalidate wiki codes)
                # []    → fetch succeeded but no active codes listed
                # [..] → codes found

                # --- Merge: API first, then wiki-only additions ---
                api_code_keys = {obj.get("code") for obj in api_gift_codes if obj.get("code")}
                gift_codes = list(api_gift_codes)
                wiki_only_count = 0
                if wiki_codes:
                    for code in wiki_codes:
                        if code not in api_code_keys:
                            gift_codes.append({"code": code, "expiresAt": None, "_source": "wiki"})
                            wiki_only_count += 1

                if not gift_codes:
                    print("⚠️ No gift codes found from any source — skipping cache update")
                    return

                if "gift_code_cache" not in self.bot_data:
                    self.bot_data["gift_code_cache"] = {}

                cache = self.bot_data["gift_code_cache"]
                current_time = datetime.now(datetime.now().astimezone().tzinfo).isoformat()
                new_codes = []

                for code_obj in gift_codes:
                    code = code_obj.get("code")
                    if not code:
                        continue

                    is_valid = self._is_code_valid(code_obj)
                    was_new = code not in cache
                    is_manually_expired = cache.get(code, {}).get("manually_expired", False)
                    # Seen before but its auto-redeem never finished (crash,
                    # exception, rate limit) -- try it again this run.
                    was_pending = cache.get(code, {}).get("pending_redeem", False)
                    source = "wiki" if code_obj.get("_source") == "wiki" else "api"
                    needs_redeem = (was_new or was_pending) and is_valid and not is_manually_expired

                    cache[code] = {
                        "status": "invalid" if is_manually_expired else ("valid" if is_valid else "invalid"),
                        "expires": code_obj.get("expiresAt"),
                        "last_checked": current_time,
                        "source": source,
                        **({"manually_expired": True} if is_manually_expired else {}),
                        **({"pending_redeem": True} if needs_redeem else {}),
                    }

                    if needs_redeem:
                        new_codes.append(code)

                # --- Invalidate codes that have disappeared from their source ---
                # If the wiki fetch failed, preserve wiki-only codes (don't invalidate them).
                # If the wiki fetch succeeded (even empty), codes absent from both are gone.
                wiki_fetch_ok = wiki_codes is not None
                all_seen = {obj.get("code") for obj in gift_codes if obj.get("code")}

                for cached_code in list(cache.keys()):
                    if cached_code in all_seen:
                        continue
                    cached_source = cache[cached_code].get("source", "api")
                    if cached_source == "wiki" and not wiki_fetch_ok:
                        continue  # wiki is down — preserve this code
                    if not cache[cached_code].get("manually_expired"):
                        cache[cached_code]["status"] = "invalid"

                # --- Auto-redeem new codes ---
                if new_codes:
                    # Persist pending_redeem now, so an exception or restart
                    # past this point retries these codes next run.
                    self.save_data(self.bot_data)

                    # Only spend MightPulse quota when a code actually drops:
                    # sync tracked alliances (registers new members) and
                    # refresh everyone's name/kingdom/alliance *before*
                    # redeeming, so a player who transferred is redeemed
                    # against their new kingdom. Best-effort: a MightPulse
                    # failure must not stop the redemption itself.
                    sync_report = None
                    try:
                        sync_report = await refresh_all_players(
                            self.bot_data, self.mightpulse_client, add_new_members=True
                        )
                        self.save_data(self.bot_data)
                        if sync_report.changed():
                            print("💾 MightPulse refresh: " + " | ".join(sync_report.summary_lines()))
                    except Exception as e:
                        print(f"⚠️ MightPulse refresh failed before auto-redeem, redeeming anyway: {e}")

                    players = self.bot_data.get("players", [])
                    if not players:
                        for code in new_codes:
                            cache[code].pop("pending_redeem", None)
                    if players:
                        print(f"🎁 Found {len(new_codes)} new code(s). Auto-redeeming for {len(players)} player(s)...")
                        redeemed_codes = self.bot_data.setdefault("redeemed_codes", {})
                        # code -> (players who got it, why the run stopped early or "")
                        outcomes: Dict[str, Tuple[int, str]] = {}
                        # codes at least one player got on *this* run (a retry
                        # that redeems nobody new isn't announced again)
                        fresh_codes: set = set()

                        for code in new_codes:
                            code_list = redeemed_codes.setdefault(code, [])
                            # On a retry of a pending code, skip players who
                            # already got it on the interrupted run.
                            already = set(code_list)
                            todo = [p for p in players if p.get("player_id") not in already]
                            got_it = len(players) - len(todo)
                            stopped = ""
                            rate_limited = False

                            result = []
                            if todo:
                                await asyncio.sleep(random.uniform(5, 10))
                                result = await redeem_giftcode_for_all_players(todo, code)

                            for item in result or []:
                                error_code = item.get("errorCode", "")

                                if error_code == "EXPIRED":
                                    cache[code]["status"] = "invalid"
                                    cache[code]["manually_expired"] = True
                                    # "has expired" or "has reached its claim limit"
                                    stopped = item.get("message") or "Gift code has expired."
                                    print(f"⏰ Gift code [{code}] reported expired by game — marked invalid. ({stopped})")
                                    break

                                if error_code == "INVALID_CODE":
                                    stopped = "Gift code not recognized by the game."
                                    break

                                if error_code == "RATE_LIMITED":
                                    rate_limited = True
                                    stopped = "Rate limited — the rest will be picked up on the next check/catchup."
                                    print(f"🚦 Gift code [{code}] auto-redeem rate limited — remaining players will be picked up on the next check/catchup.")
                                    break

                                if item.get("success"):
                                    got_it += 1
                                    fresh_codes.add(code)
                                    player_id = item.get("player_id")
                                    if player_id and player_id not in code_list:
                                        code_list.append(player_id)
                            outcomes[code] = (got_it, stopped)
                            # Done unless rate limited -- then the next check
                            # picks up the players not reached yet.
                            if not rate_limited:
                                cache[code].pop("pending_redeem", None)
                            print(f"🎁 [{code}] redeemed for {got_it}/{len(players)} player(s)"
                                  + (f" — stopped: {stopped}" if stopped else ""))

                            # Save after each code so a crash mid-loop doesn't lose progress
                            self.save_data(self.bot_data)

                        # New alliance members just got the new code(s) above;
                        # give them every other active code too.
                        onboard_lines = []
                        if sync_report is not None:
                            onboard_lines = await onboard_new_members(
                                self.bot_data, sync_report.added, self.save_data
                            )

                        # Send Discord notification -- only for codes at least
                        # one player actually got. A code nobody could redeem
                        # (claim limit already reached, expired) isn't
                        # announced: people shared those outside the bot and
                        # they didn't work.
                        announce = [c for c in new_codes if c in fresh_codes]
                        if not announce:
                            print(f"🔕 Not announcing {', '.join(new_codes)}: no player could redeem "
                                  f"{'it' if len(new_codes) == 1 else 'them'}.")
                        try:
                            config = self.bot_data.get("botConfig", {})
                            channel_id = config.get("allowed_channel")
                            if channel_id and announce:
                                channel = self.bot.get_channel(channel_id)
                                if channel:
                                    lines = []
                                    for c in announce:
                                        got_it, stopped = outcomes[c]
                                        line = (f"`{c}` — redeemed for {got_it}/{len(players)} "
                                                f"player{'s' if len(players) > 1 else ''}")
                                        if stopped:
                                            line += f" ({stopped.rstrip('.')})"
                                        lines.append(line)
                                    message = (
                                        f"🎁 **New Gift Code{'s' if len(announce) > 1 else ''}!**\n"
                                        + "\n".join(lines)
                                    )
                                    extra = (sync_report.summary_lines() if sync_report else []) + onboard_lines
                                    if extra:
                                        message += "\n\n" + "\n".join(extra)
                                    if len(message) > 1900:
                                        message = message[:1900] + "\n…(truncated)"
                                    await channel.send(message)
                        except Exception as e:
                            print(f"⚠️ Could not send gift code notification: {e}")

                self.save_data(self.bot_data)
                print(
                    f"✅ Gift code cache updated. "
                    f"API: {len(api_gift_codes)}, Wiki-only: {wiki_only_count}, "
                    f"New: {len(new_codes)}"
                )

        except Exception as e:
            print(f"❌ Error checking gift codes: {e}")

    @check_codes.before_loop
    async def before_check_codes(self):
        await self.bot.wait_until_ready()
