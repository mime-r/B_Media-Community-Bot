# B_Media Community Bot

Simple Discord bot (discord.py) with slash commands, plus @mention commands.

The bot uses **no privileged intents**, so it can't read normal messages. Text commands therefore need an @mention in servers: `@B_Media Community Bot ping`. In DMs, plain `!ping` works too (prefix set by `PREFIX`, default `!`).

## Commands
| Slash | @mention | What |
|---|---|---|
| **General** | | |
| `/help` | `@bot help` | List commands |
| `/ping` | `@bot ping` | Latency |
| `/hello` | `@bot hello` | Greeting |
| `/serverinfo` | `@bot serverinfo` | Server stats |
| `/userinfo [member]` | `@bot userinfo [member]` | Member info |
| **Setup profiles** | | |
| `/setup edit` | — | Panel with 3 forms: Source/DAC/Amp · Headphones/IEMs/Speakers · Extras (accessories, genres, notes) |
| `/setup view [member]` | `@bot setup [member]` | Show a setup embed |
| `/setup clear` | — | Delete your setup (with confirm) |
| `/whohas <gear>` | `@bot whohas <gear>` | Find members owning gear (autocomplete, fuzzy: `hd800s` matches `HD 800 S`) |
| **Moderation** | | |
| `/warn <member> <reason>` | — | Warn + DM them; shows their warning count |
| `/kick <member> [reason]` | — | Kick a member. They're DMed the reason first |
| `/ban <user> [reason] [delete_messages]` | — | Ban by member or pasted user ID; optionally delete last hour/24h/7d of messages |
| `/softban <user> [reason] [delete_messages]` | — | Ban + instant unban: removes them and wipes recent messages (default 24h); they can rejoin |
| `/unban <user> [reason]` | — | Lift a ban (paste user ID) |
| `/mute <member> <duration> [reason]` | — | Discord timeout: `10m`, `1h30m`, `2d`… (max 28d; plain number = minutes) |
| `/unmute <member> [reason]` | — | End a timeout |
| `/cases <user>` | — | A member's moderation history (paged, totals per action) |
| `/case view <number>` | — | One case card |
| `/case reason <number> <reason>` | — | Fix a reason; the log message updates too. Case's mod or Manage Server |
| `/case delete <number>` | — | **Manage Server** only. Delete a case (numbers are never reused) |
| `/modconfig logchannel [channel]` | — | **Manage Server** only. Private channel for mod action logs (empty = off; cases are still saved) |
| `/modconfig addrole <role>` / `removerole <role>` | — | **Manage Server** only. Roles allowed to use the mod commands above |
| `/modconfig view` | — | Setup health check: log channel, mod roles, bot permissions, role position |
| `/slowmode <seconds> [channel]` | `@bot slowmode <seconds> [#channel]` | Mods only. Native Discord slowmode with any value 0–21600s (e.g. 3s, below the app's 5s preset) |
| `/setup remove <user>` | — | **Manage Server** only. Delete someone's setup; paste a user ID for members who left |
| **IEMRanking** | | |
| `/search <name>` | `@bot search <name>` | IEMRanking profile: reviewer + user score, rank, launch price, photo. Autocomplete; dropdown to switch to other matches |
| `/top [sort] [type] [price] [tuning] [brand]` | — | Ranking lists (reviewer score, best bass, price-to-performance…), paged with ◀️ ▶️ |
| `/compare <first> <second>` | — | Two products side by side, winner per metric marked ✅ |
| `/recommend` | — | Private questionnaire (type, budget, sound, priority) → top 5 picks, most suitable first. Share to channel or start over |
| `/upgrade [current] [budget]` | — | Better-scoring IEMs/headphones in the same price range + one above. No product given → pick from your setup |
| **Games** | | |
| `/iemdle play` | — | Today's guess-the-IEM puzzle: board + rules |
| `/iemdle guess <iem>` | — | Guess (6 tries). Hints: brand, price, score, rank (⬆️⬇️ 🟩🟨⬛). Spoiler-free grid posted in the day's thread when done |
| `/iemdle stats` | — | Streak, best streak, solve rate, guess distribution |
| `/iemcup start <name> <size> [round_length] [fill] [sort] [type] [price] [tuning] [min_reviews] [entries] [channel]` | — | Mods. 8/16/32-entrant bracket: top of an IEMRanking list, a random draw, or your own entries; members vote with buttons |
| `/iemcup status` | — | Bracket so far |
| `/iemcup cancel` | — | Mods. Stop the running event |
| `/leaderboard [game]` | — | Top 10 in this server + your rank |
| `/gamesconfig channel <channel> [daily_iemdle] [ping_role]` | — | Admins. Make a channel the bot-run game channel (see below) |
| `/gamesconfig view` / `off` | — | Admins. Health check / stop and unlock the channel |
| `/gamesconfig answer` | — | Admins. Privately see today's IEMdle answer (spoiler-tagged; each look is logged) |
| **Giveaways** | | |
| `/giveaway start [title] [duration] [prize] [description] [winners] [emoji] [channel] [ping_role] [winner_role] [required_role] [excluded_roles] [bonus_roles] [min_account_days] [starts_in] [preset]` | — | Mods. Start a giveaway now, or later with `starts_in`. With `preset`, everything else is optional and overrides it |
| 🎉 **Enter** button | — | On every giveaway card. Opens a quick math question; answer it to join. Already in? You get a Leave button |
| `/giveaway enter [giveaway]` / `answer <number>` | — | Same as the button, as slash commands |
| `/giveaway leave [giveaway]` | — | Leave a giveaway you joined |
| `/giveaway draw [giveaway]` | — | Mods. End it now and draw (it also draws automatically when time runs out) |
| `/giveaway reroll [giveaway] [winner]` | — | Mods. Redraw all winners, or with `winner` replace just that one |
| `/giveaway cancel [giveaway]` | — | Mods. Stop a running or scheduled giveaway |
| `/giveaway list [limit]` | — | This server's giveaways, with winners |
| `/giveaway entries [giveaway]` | — | Who's in a giveaway, with bonus tickets |
| `/giveaway check` | — | Giveaway settings + a permission health check |
| `/giveaway preset create <name> [title] [duration] [winners] [prize]` | — | Mods. Make a preset and open its editor |
| `/giveaway preset edit <name>` | — | Mods. Editor: buttons for basics / prizes / entry rules, pickers for channel, ping role, winner role and bonus roles |
| `/giveaway preset save <name> [giveaway] [overwrite]` | — | Mods. Save an existing giveaway's setup as a preset |
| `/giveaway preset apply <name> [title] [duration] [prize] [winners] [channel] [starts_in]` | — | Mods. Start a giveaway from a preset |
| `/giveaway preset schedule <name> <every> [first_in] [channel]` / `unschedule <name>` | — | Mods. Repeat a preset automatically (e.g. every `7d`), or stop it |
| `/giveaway preset list` / `view` / `rename` / `duplicate` / `delete` | — | Mods. Manage presets |

Right-click a user → **Apps → View Setup** also works.

IEMRanking commands need `IEMRANKING_API_KEY` set (env var / `.env`). Answers are cached 5 min to save quota; on rate limit the bot tells users when to retry.

Rate limits (tune at the top of `cogs/iemranking.py`):
- **Per user:** 4 uses/minute and 30/hour across `/search`, `@bot search`, `/top` (+ new pages), `/compare`, `/upgrade`, `/iemcup start` and *Get my picks*. Members with **Manage Server** are exempt.
- **IEMdle:** loads its pool once per UTC day and saves it in the database: 1 `/catalog` download + 1 `/random` call with catalog access, else 6 `/ranking` pages. Guesses and autocomplete never call the API.
- **Autocomplete:** cached suggestions are free; new lookups capped at 15/min per user and paused when the bot is busy or the key's quota runs low.
- **Bot-wide:** at most `IEMRANKING_MAX_PER_MINUTE` (default 20) real API calls per minute. When the API reports ≤5 requests left, autocomplete pauses so commands get the rest.

## Moderation setup
1. `/modconfig logchannel #mod-log` — a private channel the bot can see, send and embed in.
2. `/modconfig addrole @Moderator` — repeat for each mod role.
3. Drag the bot's role **above** every role it should be able to kick/ban/mute (Server Settings → Roles).

Every action becomes a numbered **case** (per server), saved even when no log channel is set.

Who can use `/warn` `/kick` `/ban` `/softban` `/unban` `/mute` `/unmute` `/cases`: Administrators, Manage Server, members with the matching Discord permission (Kick/Ban/Timeout Members), or anyone with a configured mod role. The bot acts with **its own** permissions, so mod roles don't need Discord permissions themselves. The commands are visible to everyone but refuse non-mods.

Safety rules: no acting on yourself, the owner, the bot, anyone with an equal/higher top role, or other mods (admins excepted). Targets are DMed before kick/ban/softban and on mute; the log notes if the DM failed. Every action also lands in Discord's Audit Log with the mod's name and reason.

## Games
- **Game channel**: create a channel, then `/gamesconfig channel #games`. The bot locks it: members can read it and chat in its threads, but can't post in the channel itself or open threads. The bot posts one message + thread per game. It needs **View Channel, Send Messages, Embed Links, Read Message History, Create Public Threads, Send Messages in Threads, Manage Threads** and **Manage Permissions** in that channel. Staff without Administrator are locked out too; add a channel override for your mod role if they should post.
- **IEMdle**: everyone gets the same mystery IEM each UTC day (no repeat within 60 days). With catalog access, any ranked IEM can be guessed and the answer is a seeded `/random` pick among IEMs with 6+ reviews; without it, the pool is the top 150 and the answer comes from the top 100. In the game channel a new thread opens at 00:00 UTC with **Play** / **My stats** buttons; guesses stay private and finished grids are posted in the thread. The next day the thread gets the answer and stats and is locked. Points: 7 − tries.
- **IEM Cup**: mods run a bracket (goes to the game channel by default). The announcement shows the seeds; every match is posted in the event's thread with two vote buttons (one vote per member, tap again to switch). Rounds close automatically (checked every minute); ties go to the higher reviewer score. Buttons keep working after a restart. Correct votes earn 1 prediction point. One event per server at a time.
- Test an IEM Cup quickly with `round_length: 1m`.

## Giveaways
- **Starting one**: `/giveaway start title:"HD 800 S" duration:2d prize:"A pair of HD 800 S"`. Mods only (Administrators, Manage Server, or a configured mod role). Add `starts_in:2h` to post it later. The card, its button and the timer live in the database, so they survive restarts.
- **Joining**: members click **🎉 Enter** on the card and answer a small math question (`7 + 5 = ?`) in a pop-up. The question is tied to one giveaway and one user, expires after 10 minutes, and 5 wrong answers lock them out for a minute — enough to stop bots, not enough to bother people. `/giveaway enter` + `/giveaway answer` do the same without the button.
- **Drawing**: the bot checks every minute and draws when the timer runs out. Winners are pinged under the card and DMed their prize. Mods can end early (`/giveaway draw`), redraw everyone (`/giveaway reroll`) or replace one winner who didn't claim (`/giveaway reroll winner:@them`).
- **Prizes**: one prize for everyone, or a prize per place (🥇 🥈 🥉 …), set in a preset's **Prizes** form, one per line.
- **Entry rules**: required roles (any or all of them), excluded roles, minimum account age. They're re-checked at draw time: someone who lost the role or left the server isn't drawn.
- **Bonus entries**: pick roles in the preset editor's 🎟️ picker. Each gets +1 extra entry; change amounts in **Entry rules** (`Server Booster = 2` means 2 extra, so 3 entries). A member gets their best bonus (not the sum), up to +9. On `/giveaway start` write it as `bonus_roles:"@Server Booster=1, @Patron=2"`.
- **Winner role**: optional. The bot grants it to winners, so it needs **Manage Roles** and its role must sit above the winner role (it checks and tells you if not).
- **Presets**: `/giveaway preset create weekly` opens an editor. Buttons open forms for basics, prizes and entry rules (role lists are one per line, by name, mention or ID); pickers set the channel, ping role and winner role. Every change saves right away. Then `/giveaway preset apply weekly` (or `/giveaway start preset:weekly`) runs it; options you pass override the preset. `/giveaway preset save` turns a past giveaway into a preset. Up to 25 per server, mods only.
- **Repeating giveaways**: `/giveaway preset schedule weekly every:7d channel:#giveaways` starts a giveaway from the preset every 7 days (interval at least `1h` and at least the giveaway's duration). `/giveaway preset unschedule weekly` stops it.
- **Picking a giveaway**: the `giveaway` option suggests giveaways as you type (`ID 5 · Monthly Giveaway · running`). If a mod command like `draw` or `cancel` could mean more than one giveaway, the bot lists them and asks you to pick, instead of guessing.
- **Deleting a giveaway card cancels the giveaway**, so it can't draw later. Use `/giveaway cancel` to keep the card visible as cancelled.
- **Durations** can be written naturally: `1 week`, `2 days 12 hours`, `1 hour and 30 minutes`, `a month` (30 days), or short like `1h30m`. `m` means minutes, `mo` months. Same everywhere a duration is asked for (giveaways, `/mute`, IEM Cup).
- **Test it quickly** with `duration:1m`; the bot draws about a minute later.

## Data
Setups, moderation settings and cases, game channel settings, IEMdle plays, IEM Cup events/votes, game points and giveaways (with their presets, entries and captchas) are stored in `bmedia.db` (SQLite, created automatically next to `main.py`). Override location with `DB_PATH` env var. **Back this file up** — deleting it wipes all profiles.

## Legal
- [Terms of Service](TERMS.md)
- [Privacy Policy](PRIVACY.md)

## 1. Create the bot (Discord Developer Portal)
1. https://discord.com/developers/applications → **New Application** → name `B_Media Community Bot`.
2. **Bot** tab → **Reset Token** → copy token (keep secret).
3. Same tab → no privileged intents needed (Server Members and Message Content can stay off). Prefix commands then only work by @mentioning the bot, e.g. `@B_Media Community Bot ping`.
4. **OAuth2 → URL Generator** → scopes `bot` + `applications.commands`; permissions: Send Messages, Embed Links, Read Message History, View Channels, Manage Channels (for `/slowmode`), Kick Members, Ban Members, Moderate Members (for `/mute`), Manage Roles (only if giveaways grant a winner role). Already invited? Add these to the bot's role in Server Settings → Roles instead. Open URL → invite to server.

## 2. Run locally (optional)
```
pip install -r requirements.txt
copy .env.example .env   # then paste token into .env
python main.py
```

## 3. Deploy on Pella
1. Create a new **Python** server on Pella.
2. Upload `main.py`, `requirements.txt` and the `cogs/` folder (don't upload `.env` with a real token publicly).
3. Set the token: add `DISCORD_TOKEN` in Pella's environment variables / `.env` file panel (plus `IEMRANKING_API_KEY` and optional `PREFIX`).
4. Set startup/main file to `main.py` and start. Pella installs `requirements.txt` automatically.
5. Console should show `B_Media Community Bot online as ...`. Slash commands may take a minute to appear.
