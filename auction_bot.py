import os
import uuid
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite
import discord
from discord import app_commands

DB_PATH = "auctions.db"
OWNER_ID = 1188086108593061941  # your Discord user id

# One-time database reset if you set Railway variable RESET_DB=1
if os.getenv("RESET_DB", "0") == "1":
    try:
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
            print("RESET_DB=1 -> auctions.db deleted.")
    except Exception as e:
        print("Failed to reset DB:", e)

intents = discord.Intents.default()
intents.members = True

bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

CREATE_AUCTIONS = """
CREATE TABLE IF NOT EXISTS auctions (
    auction_id TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    media_url TEXT,
    media_content_type TEXT,
    start_bid REAL NOT NULL,
    min_increment REAL NOT NULL,
    highest_bid REAL NOT NULL DEFAULT 0,
    highest_bidder_id INTEGER,
    ends_at TEXT NOT NULL,
    is_closed INTEGER NOT NULL DEFAULT 0
);
"""

CREATE_SETTINGS = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    auction_role_id INTEGER,
    log_channel_id INTEGER
);
"""

async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(CREATE_AUCTIONS)
        await db.execute(CREATE_SETTINGS)
        await db.commit()

async def get_settings(guild_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

async def set_setting_role(guild_id: int, role_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO guild_settings (guild_id, auction_role_id) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET auction_role_id=excluded.auction_role_id",
            (guild_id, role_id),
        )
        await db.commit()

async def set_setting_log_channel(guild_id: int, channel_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO guild_settings (guild_id, log_channel_id) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET log_channel_id=excluded.log_channel_id",
            (guild_id, channel_id),
        )
        await db.commit()

def money(x: float) -> str:
    return f"${x:,.2f}"

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def discord_time_block(ends_at: datetime) -> str:
    unix = int(ends_at.timestamp())
    return f"<t:{unix}:R>\n(<t:{unix}:F>)"

async def has_permission(member: discord.Member) -> bool:
    if member.id == OWNER_ID or member.guild_permissions.administrator:
        return True
    settings = await get_settings(member.guild.id)
    if settings and settings["auction_role_id"]:
        return any(r.id == settings["auction_role_id"] for r in member.roles)
    return False

def is_image(media_url: Optional[str], content_type: Optional[str]) -> bool:
    if not media_url:
        return False
    if content_type and content_type.startswith("image/"):
        return True
    u = media_url.lower().split("?")[0]
    return u.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))

def build_embed(row: dict) -> discord.Embed:
    e = discord.Embed(
        title=f"🏷️ {row['title']}" + (" • CLOSED" if row["is_closed"] else ""),
        description=row["description"],
        color=discord.Color.blurple(),
    )

    ends_at = datetime.fromisoformat(row["ends_at"])
    time_value = "Closed" if row["is_closed"] else discord_time_block(ends_at)

    e.add_field(name="Time Remaining", value=time_value, inline=False)
    e.add_field(name="Start Bid", value=money(row["start_bid"]), inline=True)
    e.add_field(name="Min Increment", value=money(row["min_increment"]), inline=True)

    highest = money(row["highest_bid"]) if row["highest_bid"] > 0 else "—"
    bidder = f"<@{row['highest_bidder_id']}>" if row["highest_bidder_id"] else "—"
    e.add_field(name="Current Highest", value=highest, inline=True)
    e.add_field(name="Highest Bidder", value=bidder, inline=True)

    e.add_field(name="Auction ID", value=f"`{row['auction_id']}`", inline=False)

    media_url = row.get("media_url") or None
    media_ct = row.get("media_content_type") or None
    if media_url:
        if is_image(media_url, media_ct):
            e.set_image(url=media_url)
        else:
            e.add_field(name="Media", value=media_url, inline=False)

    e.set_footer(text="Wky Auction Bot • Auction System")
    return e

class BidModal(discord.ui.Modal, title="Place a Bid"):
    amount = discord.ui.TextInput(
        label="Enter bid amount",
        placeholder="e.g. 15 or 15.50",
        required=True,
        max_length=32
    )

    def __init__(self, auction_id: str):
        super().__init__()
        self.auction_id = auction_id

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        raw = str(self.amount.value).strip().replace(",", "")
        try:
            bid_amount = float(raw)
        except ValueError:
            await interaction.followup.send("Invalid number. Example: 15 or 15.50", ephemeral=True)
            return

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            try:
                await db.execute("BEGIN IMMEDIATE")
                cur = await db.execute("SELECT * FROM auctions WHERE auction_id = ?", (self.auction_id,))
                row = await cur.fetchone()

                if not row or row["is_closed"]:
                    await db.execute("ROLLBACK")
                    await interaction.followup.send("Auction not active.", ephemeral=True)
                    return

                ends_at = datetime.fromisoformat(row["ends_at"])
                if now_utc() >= ends_at:
                    await db.execute("ROLLBACK")
                    await interaction.followup.send("This auction has ended (closing soon).", ephemeral=True)
                    return

                required = row["start_bid"] if row["highest_bid"] == 0 else (row["highest_bid"] + row["min_increment"])
                if bid_amount < required:
                    await db.execute("ROLLBACK")
                    await interaction.followup.send(f"Minimum bid: {money(required)}", ephemeral=True)
                    return

                await db.execute(
                    "UPDATE auctions SET highest_bid = ?, highest_bidder_id = ? WHERE auction_id = ?",
                    (bid_amount, interaction.user.id, self.auction_id),
                )
                await db.commit()
            except Exception as e:
                try:
                    await db.execute("ROLLBACK")
                except Exception:
                    pass
                await interaction.followup.send("Something went wrong while placing the bid.", ephemeral=True)
                print("Bid error:", e)
                return

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM auctions WHERE auction_id = ?", (self.auction_id,))
            updated = await cur.fetchone()

        try:
            guild = interaction.guild
            if guild:
                channel = guild.get_channel(updated["channel_id"])
                if isinstance(channel, discord.TextChannel):
                    msg = await channel.fetch_message(updated["message_id"])
                    embed = build_embed(dict(updated))
                    view = AuctionView(self.auction_id)
                    bot.add_view(view, message_id=updated["message_id"])
                    await msg.edit(embed=embed, view=view)
        except Exception as e:
            print("Failed to edit auction message after bid:", e)

        await interaction.followup.send("Bid placed ✅", ephemeral=True)
        try:
            await interaction.channel.send(f"✅ {interaction.user.mention} bid {money(bid_amount)} on **{updated['title']}**")
        except Exception:
            pass

class AuctionView(discord.ui.View):
    def __init__(self, auction_id: str):
        super().__init__(timeout=None)
        self.auction_id = auction_id
        self.add_item(
            discord.ui.Button(
                label="Place Bid",
                style=discord.ButtonStyle.success,
                custom_id=f"wky_bid:{auction_id}",
            )
        )

@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type == discord.InteractionType.component and interaction.data:
        cid = interaction.data.get("custom_id")
        if isinstance(cid, str) and cid.startswith("wky_bid:"):
            auction_id = cid.split("wky_bid:", 1)[1].strip()
            await interaction.response.send_modal(BidModal(auction_id))
            return
    await bot.process_application_commands(interaction)

auction = app_commands.Group(name="auction", description="Auction system")
tree.add_command(auction)

@auction.command(name="setrole", description="Admins: set the role that can manage auctions.")
async def setrole_cmd(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator and interaction.user.id != OWNER_ID:
        await interaction.response.send_message("Admin only.", ephemeral=True)
        return
    await set_setting_role(interaction.guild_id, role.id)
    await interaction.response.send_message(f"{role.mention} can now manage auctions.")

@auction.command(name="setlogchannel", description="Admins: set the channel where auction results are logged.")
async def setlog_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator and interaction.user.id != OWNER_ID:
        await interaction.response.send_message("Admin only.", ephemeral=True)
        return
    await set_setting_log_channel(interaction.guild_id, channel.id)
    await interaction.response.send_message(f"{channel.mention} set as auction logs channel.")

@auction.command(name="create", description="Create an auction (duration in hours). Supports PC upload attachments.")
@app_commands.describe(duration_hours="Auction duration in hours", attachment="Upload an image or video from your PC (optional)")
async def create_cmd(
    interaction: discord.Interaction,
    title: str,
    description: str,
    start_bid: float,
    min_increment: float,
    duration_hours: int,
    attachment: Optional[discord.Attachment] = None,
):
    if not await has_permission(interaction.user):
        await interaction.response.send_message("No permission.", ephemeral=True)
        return

    if duration_hours <= 0:
        await interaction.response.send_message("duration_hours must be > 0.", ephemeral=True)
        return
    if min_increment <= 0:
        await interaction.response.send_message("min_increment must be > 0.", ephemeral=True)
        return
    if start_bid < 0:
        await interaction.response.send_message("start_bid must be >= 0.", ephemeral=True)
        return

    auction_id = f"auc_{uuid.uuid4().hex[:8]}"
    ends_at = now_utc() + timedelta(hours=duration_hours)

    media_url = attachment.url if attachment else None
    media_ct = getattr(attachment, "content_type", None) if attachment else None

    await interaction.response.send_message("Creating auction...", ephemeral=True)

    msg = await interaction.channel.send("Initializing auction...")

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO auctions (auction_id, guild_id, channel_id, message_id, title, description, media_url, media_content_type, "
            "start_bid, min_increment, highest_bid, highest_bidder_id, ends_at, is_closed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, 0)",
            (
                auction_id,
                interaction.guild_id,
                interaction.channel_id,
                msg.id,
                title,
                description,
                media_url,
                media_ct,
                float(start_bid),
                float(min_increment),
                ends_at.isoformat(),
            ),
        )
        await db.commit()

    row = {
        "auction_id": auction_id,
        "guild_id": interaction.guild_id,
        "channel_id": interaction.channel_id,
        "message_id": msg.id,
        "title": title,
        "description": description,
        "media_url": media_url,
        "media_content_type": media_ct,
        "start_bid": float(start_bid),
        "min_increment": float(min_increment),
        "highest_bid": 0.0,
        "highest_bidder_id": None,
        "ends_at": ends_at.isoformat(),
        "is_closed": 0,
    }

    view = AuctionView(auction_id)
    bot.add_view(view, message_id=msg.id)
    await msg.edit(content=None, embed=build_embed(row), view=view)

@auction.command(name="extend", description="Extend an auction (hours).")
async def extend_cmd(interaction: discord.Interaction, auction_id: str, extend_hours: int):
    if not await has_permission(interaction.user):
        await interaction.response.send_message("No permission.", ephemeral=True)
        return
    if extend_hours == 0:
        await interaction.response.send_message("extend_hours must not be 0.", ephemeral=True)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM auctions WHERE auction_id = ?", (auction_id,))
        row = await cur.fetchone()
        if not row or row["is_closed"]:
            await interaction.response.send_message("Auction not active.", ephemeral=True)
            return
        new_end = datetime.fromisoformat(row["ends_at"]) + timedelta(hours=extend_hours)
        await db.execute("UPDATE auctions SET ends_at = ? WHERE auction_id = ?", (new_end.isoformat(), auction_id))
        await db.commit()

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM auctions WHERE auction_id = ?", (auction_id,))
        updated = await cur.fetchone()

    try:
        channel = interaction.guild.get_channel(updated["channel_id"])
        if isinstance(channel, discord.TextChannel):
            msg = await channel.fetch_message(updated["message_id"])
            embed = build_embed(dict(updated))
            view = AuctionView(auction_id)
            bot.add_view(view, message_id=updated["message_id"])
            await msg.edit(embed=embed, view=view)
    except Exception as e:
        print("Extend edit failed:", e)

    await interaction.response.send_message(f"⏫ Auction `{auction_id}` extended by {extend_hours} hour(s).")

@auction.command(name="list", description="List active auctions (title, time left, ID).")
async def list_cmd(interaction: discord.Interaction):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT title, auction_id, ends_at FROM auctions WHERE guild_id = ? AND is_closed = 0 ORDER BY ends_at ASC",
            (interaction.guild_id,),
        )
        rows = await cur.fetchall()

    if not rows:
        await interaction.response.send_message("No active auctions.", ephemeral=True)
        return

    lines = []
    for r in rows[:25]:
        unix = int(datetime.fromisoformat(r["ends_at"]).timestamp())
        lines.append(f"• **{r['title']}** — `{r['auction_id']}` — <t:{unix}:R>")

    await interaction.response.send_message("\n".join(lines), ephemeral=True)

async def close_auction(row: aiosqlite.Row):
    auction_id = row["auction_id"]
    guild = bot.get_guild(row["guild_id"])
    if not guild:
        return
    channel = guild.get_channel(row["channel_id"])
    if not isinstance(channel, discord.TextChannel):
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE auctions SET is_closed = 1 WHERE auction_id = ?", (auction_id,))
        await db.commit()

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM auctions WHERE auction_id = ?", (auction_id,))
        updated = await cur.fetchone()

    try:
        msg = await channel.fetch_message(updated["message_id"])
        embed = build_embed(dict(updated))
        await msg.edit(embed=embed, view=None)
    except Exception as e:
        print("Close edit failed:", e)

    winner_id = updated["highest_bidder_id"]
    final_amount = updated["highest_bid"]
    settings = await get_settings(guild.id)

    if winner_id:
        await channel.send(
            f"🔒 Auction Closed!\n"
            f"🏆 Winner: <@{winner_id}>\n"
            f"💰 Final Bid: {money(final_amount)}\n"
            f"🧾 Auction: **{updated['title']}** (`{auction_id}`)"
        )

        if settings and settings["log_channel_id"]:
            log_ch = guild.get_channel(settings["log_channel_id"])
            if isinstance(log_ch, discord.TextChannel):
                await log_ch.send(f"📜 <@{winner_id}> won **{updated['title']}** with {money(final_amount)} (ID: `{auction_id}`)")

        try:
            user = await bot.fetch_user(winner_id)
            await user.send(
                f"🎉 Congrats! You have won the bid to **{updated['title']}**.\n\n"
                f"DM a member of the server staff to proceed with payment and claim your items."
            )
        except Exception:
            pass
    else:
        await channel.send(f"🔒 Auction Closed! No bids placed. (`{auction_id}`)")

async def auction_watcher():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM auctions WHERE is_closed = 0")
                rows = await cur.fetchall()

            now = now_utc()
            for row in rows:
                if now >= datetime.fromisoformat(row["ends_at"]):
                    await close_auction(row)
        except Exception as e:
            print("Watcher error:", e)

        await asyncio.sleep(10)

async def register_persistent_views():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT auction_id, message_id FROM auctions WHERE is_closed = 0")
        rows = await cur.fetchall()
    for r in rows:
        try:
            bot.add_view(AuctionView(r["auction_id"]), message_id=r["message_id"])
        except Exception:
            pass

@bot.event
async def on_ready():
    await db_init()
    await register_persistent_views()
    await tree.sync()
    bot.loop.create_task(auction_watcher())
    print(f"Logged in as {bot.user}")

bot.run(os.getenv("DISCORD_TOKEN"))
