# Changelog

All notable changes to Linux Game Bench will be documented here.

## 2026-11-03

### Added
- Automatic updates for pipx, AppImage and Steam Deck (signature-checked, never during a game)
- FAQ: AppImage prerequisites per distribution and Steam Deck install buttons

### Fixed
- Updating no longer removes the GUI

## 2026-10-27

### Fixed
- Runs recorded with the Steam Deck recorder on a desktop PC are now listed as that PC (named from the MangoHud log) instead of as a Steam Deck
- Profile pages without benchmarks no longer stop with a script error
- Logging in with two open tabs no longer logs one of them out

### Added
- Valve's Steam Machine is recognised and listed with the PCs

### Changed
- Faster homepage and faster responses under load

## 2026-10-23

### Added
- Steam Deck support: one-click install from linuxgamebench.com/steamdeck (or one terminal line), then hold L1 + R1 and press VIEW in any game to record 60 seconds - the run uploads by itself
- Linking an account is optional: Deck runs can be uploaded anonymously, or linked later with a short code on linuxgamebench.com/link
- Other handhelds (beta, not tested on real devices yet): ROG Ally, Legion Go, MSI Claw, AYANEO, GPD and ONEXPLAYER are recognised and get their own /handhelds page
- Steam Deck page with the latest Deck runs, a sortable game list and side-by-side comparison of two runs (FPS chart, time on pace, power draw, efficiency, battery used)
- Deck runs record the device itself: GPU / CPU load and clock, load per CPU core, temperatures, power (whole Deck, APU, CPU, GPU), memory, disk reads, throttling, battery, fan, TDP, render resolution, refresh rate and shader cache
- Handheld runs are rated against their own frame rate (a steady 30 or 40 FPS is no longer "Poor"), with hitches of 100 ms and more counted from the raw log
- Non-Steam games (emulators, Heroic "Add to Steam", own builds) are recognised by their Steam shortcut name and listed as "(Non-Steam)"
- How-to video for the Deck in English and German
- Hall of Fame on the leaderboard with each contributor's favourite game and main GPU

### Changed
- Benchmark details on the home page now use cards like My Benchmarks: stat tiles, GPU and CPU charts side by side, hardware stats per row; compare mode shows Main, Compare and the difference
- My Benchmarks shows CPU load (it was recorded but not shown) and, for handheld runs, the device panel and sensor charts
- Redesigned GPU, CPU and game pages, the GPU compare view, the profile page, account settings, login / register and the legal pages
- The FAQ has distro tabs, numbered steps and a contents list

### Fixed
- An expired login no longer bounces between the login page and the previous page; "Log in" returns you to the page you were on
- Open drop-down lists are readable on every page (they were white on white)
- A Steam Deck run opened from a list now opens that run, not an unrelated PC benchmark

## 2026-10-23

Website update only — no new client version, nothing to install.

### Fixed
- Game, GPU, CPU, profile and FAQ pages no longer jump around while they load

### Changed
- Amazon partner links are now marked "Ad" right next to the link

## 2026-10-08

Website update only — no new client version, nothing to install.

### Added
- **More Linux benchmarks** — game pages now suggest the six most-benchmarked other games.

### Fixed
- Relative times ("3h ago") on the website no longer depend on your time zone.
- The rank trophy on your profile now opens the *Most viewed* leaderboard tab.

## 2026-10-07

**Client 0.1.48 — everyone has to log in once again** (website, app and `lgb login`).

### Changed
- **Shorter login sessions** — your login is now renewed automatically in the background (each session token lasts 15 minutes, a login stays valid for up to 30 days of use). Because of this, all existing logins ended with this update.
- Stricter limits on uploads (log size and length) and on many heavy requests at once, so one big request can no longer slow down the site for everyone.

### Fixed
- **App and terminal open at the same time** — renewing the login in one no longer logs you out of the other. A short server hiccup or a rate limit no longer ends your login either.
- Your saved login file (`~/.config/lgb/auth.json`) is now readable only by you.
- Text entered by users (game names, comments, notes, settings) is now always shown as plain text on the website instead of being interpreted.
- The FAQ download button shows the current version.

## 2026-09-30

Website update only — no new client version, nothing to install.

### Added
- **My Benchmarks by game** — one card per game with your latest FPS, a trend line and where your latest run stands in the community ("▲ 8% vs typical 7900 XTX" or "#2 of 6 setups"). A green ✓ shows when your average FPS reaches your target. Switch to *All runs* for the classic list.
- **Trend arrows** — ▲/▼ next to your average FPS on My Benchmarks and profiles, compared with your previous run of the same game on the same GPU, resolution and settings.
- **Performance overview** — Performance now opens with a card per game and *What changed your FPS* (the average effect of driver, kernel and Proton changes). The detail view only compares runs with the same setup (resolution, preset, upscaling) and marks every change with a numbered badge in the chart.
- **Account menu** — a *Home* entry, an unread counter on *Communication* and a *Next badge* card ("10 more benchmarks to Bronze"). The phone menu has Log in / Register for visitors.
- **Better game, GPU and CPU pages** — *FPS by GPU* bar chart with resolution tabs, most-tested games with their resolution, a *Benchmark your rig* button, and richer link previews when a page is shared.
- **Leaderboard tabs** — *Most benchmarks*, *Most games* and *Most viewed*.
- **Homepage** — a short *How it works* in three steps.

### Changed
- One consistent date format across the whole site, shown in your local time.
- Performance shows each step's total difference once, with the changes as chips — no more percentages repeated per change.

### Fixed
- **Top contributors** on GPU and CPU pages showed inflated run counts (81 runs were shown as "6561 runs").
- **Security:** GPU, CPU and comparison names from the address bar are now escaped in page titles, and game names are escaped everywhere in My Benchmarks (XSS hardening).
- Performance no longer scrolls sideways on phones, and a very long game name no longer stretches the My Benchmarks filters.
- Warning and ban notification emails to moderated users are now actually sent.

## 2026-09-25 — client 0.1.47

### Added
- **New look for the whole site** — a new homepage with a *Featured game of the day*, a *Fresh from the community* feed and *Browse by GPU*. Every page now shares the same header with search and menu, and works on phones.
- **Search finds CPUs** — the search in the header now finds games, GPUs and CPUs.
- **Proton version per benchmark** — the app now records which Proton build a game actually ran with (e.g. *Experimental 11.0 (2026-09-17b)*, *GE-Proton10-15*, *CachyOS 11.0*). It is shown in the benchmark details, can be filtered on the overview and is marked in Performance History when it changes.
- **See where your PC stands right after uploading** — the app shows your share link and how your run compares ("Faster than 72% of 14 other setups in Cyberpunk 2077 at 1440p").
- **New achievement: Pioneer 🧭** — for the first benchmark of a game on a GPU model.
- **Share links with a preview card** — links to a single run show a picture with the game, FPS, GPU and CPU on Reddit, Discord, X and co.
- **"Most wanted"** — the homepage suggests popular games that nobody has benchmarked on your GPU yet.
- **Community challenges** — a banner on the homepage while a challenge is running, with progress and the leading contributors.
- **Re-run hint** — after a driver, kernel or Proton update the app reminds you which games are worth benchmarking again.

### Changed
- **Faster homepage** — the benchmark overview loads much faster.
- **Screenshot check uses a new AI model** — if the automatic check is not available, screenshots now wait for a manual review instead of going public right away.
- **AppImage updates** — when a new version is out, the AppImage now opens the download page (pipx installs still get the `pipx upgrade` command).

### Fixed
- **Snap Steam** is detected, and `lgb scan --steam-path` now remembers a custom Steam folder.
- Proton and the Steam Linux Runtime no longer show up as games in your library.
- Game, GPU, CPU and Communication pages no longer scroll sideways on phones.

## 2026-08-23

### Added
- **GUI as AppImage download** — the FAQ now offers the Linux Game Bench GUI as a portable AppImage (~130 MB, x86_64): download, `chmod +x`, run. No terminal or pipx needed. MangoHud still has to be installed on your system.
- **Video guide on the FAQ page** — the FAQ can now show an embedded YouTube walkthrough at the top (English and German tabs).
- **Edit your benchmark comment after upload** — the public comment on your benchmarks (e.g. "recorded with OBS running") can now be added or changed any time in My Benchmarks, just like private notes and game settings.
- **FAQ: how to update** — new entry explaining `pipx upgrade linux-game-benchmark` (plus the PySide6 re-inject for GUI users).

### Fixed
- **Security:** benchmark comments are now HTML-escaped on profile pages and in the liked-benchmarks view (stored-XSS hardening).

## 2026-07-15

### Fixed
- **Frametime chart no longer gets stuck on "No frametime data available"** — selecting a benchmark without frametime data used to break the chart for every benchmark you picked afterwards.
- Hidden benchmarks no longer show up in the Main/Compare benchmark lists.

## 2026-07-10

### Added
- **Performance History** (📈 in your user menu) — did your PC get faster? Pick one of your games, tick the runs you want to compare, and see your FPS over time: an Avg / 1% Low / 0.1% Low chart plus change chips showing what happened between runs — driver updates, kernel updates, settings, resolution, even GPU swaps ("Driver 25.3.3 → 25.4.0: +8%"). Needs at least 2 benchmarks of the same game.
- **Download your benchmarks** (⭐ premium and up) — a new Download action below "Expand" in My Benchmarks exports any of your own benchmarks as JSON (all stats, settings and frametimes) or as the original raw MangoHud CSV log.

## 2026-07-09

### Added
- **Compare GPUs** — pick two graphics cards on the homepage and see their Linux gaming FPS side by side across every game both were benchmarked on: visual FPS bars, switchable metric (Avg / 1% Low / 0.1% Low / combined), resolution & game filters, and an overall "X% faster" verdict. The second picker only offers cards that actually share benchmarks with your first choice.
- **Shareable comparison pages** — every matchup has its own link, e.g. `/compare/gpu/RX 6800-vs-RX 9070`.

## 2026-07-08

### Fixed
- **Benchmarks for games with a "/" in their name** (e.g. *SHENZHEN I/O*) now open correctly — the frametime & hardware charts and the uploader name were failing to load, leaving the entry looking empty with "User: -".
- **Clearer "No GPU sensor data" notice** — when MangoHud couldn't read the GPU sensors (load, clock, temperature and power all logged as zero), the benchmark used to show an empty/flat GPU chart; it now says *"No GPU sensor data"* in both the stats and the chart area.
- **Graphics driver label** in the benchmark details now correctly shows *NVIDIA* or *Mesa* (NVIDIA drivers were sometimes labelled "Mesa").
- **Amazon buy icons** next to the GPU/CPU no longer disappear once a benchmark finishes loading.
- The ⓘ info icon in the benchmark details is visible again on desktop.

### Added
- **"Support without paying"** in the footer — opens the newest benchmark and highlights the Amazon buy icons, so you can support the site for free by ordering anything through those links.

## 2026-06-30

### Added
- **Personalized GPU banner** on the homepage — detects your graphics card and invites you to contribute the first benchmark for it (NVIDIA / AMD / Intel)

### Changed
- **Mobile homepage overhaul** — much nicer to use on phones:
  - Filter bar trimmed to GPU + Game, with the rest tucked behind a "More filters" toggle
  - Each benchmark now shows a full-width game banner; tap it to expand
  - Cleaner card layout (game name, settings badges, and FPS/rating on their own rows)
  - Bigger tap targets and more breathing room in the expanded benchmark view

### Fixed
- **Trending feed on touch devices** — the "Recently Uploaded" row was stuck on phones; it's now swipeable with prev/next arrows
- Tapping a trending card now opens the matching benchmark directly instead of the game overview page
- The benchmark info (ⓘ) popup no longer runs off the edge of the screen on mobile

## 2026-06-05

### Added
- Recently-uploaded benchmarks now show their graphics driver (Mesa/NVIDIA) as a ribbon.

### Fixed
- Screenshots appear immediately after upload.

### Changed
- Faster, more reliable page loads.

## 2026-05-16

### Fixed
- **Kernel & Mesa Version** - Each run now records its own kernel/Mesa version instead of inheriting frozen values from the first run on that system
- **Settings Badges** - Summary row badges now refresh when switching between runs in the same benchmark group

## 2026-05-13

### Fixed
- **Like Button** - More reliable behaviour when clicked quickly
- **Screenshot Upload Limit** - Now enforced correctly under all upload conditions
- **Chart Data Decoding** - Better error handling for frametime and hardware chart data

### Changed
- **2FA Recovery Codes** - Strengthened (existing codes keep working)
- **Web Security Headers** - Hardened across all pages
- **User Content Escaping** - Improved on community pages
- **My Benchmarks & Profile Pages** - Noticeably faster, especially on accounts with many uploads
- **Database** - Now runs in WAL mode for better behaviour under simultaneous reads and writes

## 2026-05-06

### Added
- **GUI Quick-Access Button** - "Use the GUI" button in the homepage hero next to "Install CLI", linking directly to the GUI install section in the FAQ

### Fixed
- **OS Filter Duplicates** - Fedora, Ubuntu and other distros no longer appear multiple times in the OS dropdown; selecting one matches all versions
- **Gentoo Display Name** - Gentoo no longer shows up with surrounding quotes (`'Gentoo'`) in the OS filter and detail view
- **Kernel & Mesa Sort Order** - Kernel and Mesa dropdowns now list the newest version first, with a proper version-aware sort so `6.18.x` ranks above `6.5.x`
- **Missing Game Images** - Recently released titles (e.g. Resident Evil Requiem, Assetto Corsa Rally, Where Winds Meet, Edge of Destruction, PowerWash Simulator 2) now display correctly across the trending feed, profile, comments, GPU/CPU pages and "My Benchmarks" lists

### Removed
- **FAQ Video Tutorial Placeholder** - Removed the "coming soon" video section from the FAQ (EN/DE)

## 2026-03-02

### Added
- **Game Landing Pages** - Each game now has its own page (`/game/{id}`) with stats, top GPUs, top contributors, and benchmark table
- **GPU/CPU Landing Pages** - Dedicated pages for each GPU and CPU with game performance cards and affiliate links
- **Trending Feed** - Recently uploaded benchmarks scroll across the homepage with game images and Mesa/NVIDIA driver badges
- **Hero Section** - Welcome banner on homepage for new visitors (dismissible)
- **Share Buttons** - Share benchmarks on Reddit, X, or copy link directly from detail view
- **Amazon Affiliate Links** - Cart icon next to GPU/CPU names for quick hardware shopping
- **Auto-Premium Badges** - Earn Bronze (25 benchmarks/5 games), Silver (100/15), Gold (250/25) through activity
- **Badge Progress** - See your progress toward the next badge in Account Settings and your profile
- **Ko-fi Support Link** - Footer link on all pages to support the project
- **Dynamic Sitemap** - 170+ URLs for better search engine indexing (games, hardware, profiles)

### Changed
- Game names in benchmark table now link to game landing pages
- GPU/CPU names in detail view now link to hardware landing pages
- Screenshot limit label changed from "Premium: 5" to "Bronze: 5"
- OC tooltip now uses fixed positioning (no more clipping)

### Fixed
- Double OC tooltip (native + custom) removed
- Screenshot upload limit increased to 6MB (Nginx: 7MB)

## 2026-02-03

### Added
- **PySide6 GUI** - Optional graphical interface for Linux Game Bench
  - Games library view with Steam game scanning
  - Benchmark view with settings profiles (save/load per game)
  - My Benchmarks view for local results
  - System Info view
  - Settings view with UI scale support
  - Login/Logout with 2FA support
  - Dark gaming theme
- GUI installation instructions added to FAQ (EN/DE)
- GUI installation section added to README

### Installation
```bash
# New install with GUI:
pipx install "linux-game-benchmark[gui]" git+https://github.com/taaderbe/linuxgamebench.git

# Add GUI to existing install:
pipx inject linux-game-benchmark PySide6

# Launch:
lgb-gui
```

### Fixed
- HTML report "Runs anzeigen" button not working
- HTML report hash navigation to open specific runs

## 2026-01-27

### Added
- Screenshot upload for benchmarks (Free: 1, Premium: 5) - publicly visible
- Account deletion - permanently delete your account in Settings
- Terms of Service and Privacy Policy acceptance required for all users
- Report screenshots and benchmarks for inappropriate content

### Changed
- Reserved usernames blocked (anonymous, admin, system, etc.)

## 2026-01-25

### Added
- Comments on benchmarks - discuss and ask questions
- Direct messaging between users
- Friends system with friend requests
- Block/ignore users feature
- Achievement badges (15 different achievements)
- Saved profiles for premium users
- Format toolbar in messages (bold, italic, lists, emoji)
- Notification bell for unread messages and friend requests
- ProtonDB links on game images

### Changed
- "Comments" page renamed to "Communication" (includes Messages, Friends, Blocked tabs)
- Premium subscription text updated to "one-time purchase"

## 2026-01-24

### Added
- User Profile Pages (`/profile.html?user={username}`) - view any user's public benchmarks
- Leaderboard Page (`/leaderboard.html`) - top viewed profiles
- Profile View Counter (IP-based, max 1 per day)
- Like Button on profile page benchmarks
- Quick Stats Bar on profiles (Benchmarks, Games, GPUs, CPUs, OS)

## 2026-01-23

### Added
- Screenshot upload for benchmarks (Free: 1, Premium: 5 per benchmark)
- Lightbox with keyboard navigation for screenshots
- Like count badge on My Benchmarks cards
- FAQ entry for driver version detection (install mesa-utils or nvidia-utils)

### Fixed
- Like button now disabled for own benchmarks
- iOS touch/hover issues on buttons
- Summary row now updates FPS values when Main Filter is applied (no need to expand first)
- Driver version detection fallback via vulkaninfo for AMD/Mesa GPUs
- Consistent terminology: "None" instead of "Off" for game settings (RT, Frame Gen, AA)

## 2026-01-22

### Added
- Like/Unlike benchmarks feature (premium)
- Report benchmark feature
- Premium tiers (Bronze, Silver, Gold) with badges and stars
- Liked benchmarks filter in My Benchmarks

### Fixed
- Frame Distribution hidden when compare is active
- Compare filter excludes currently selected Main run

## 2026-01-21

### Added
- Hardware comparison view on homepage
- Frame Distribution chart in comparison view

## 2026-01-17

### Fixed
- Layout shift when pagination changes
- Multi-GPU sensor metrics display

### Added
- Page size selector (5/10/25/50 benchmarks per page)

## 2026-01-07

### Changed
- Documentation restructure

### Fixed
- BASE_URL default configuration

## 2026-01-06

### Added
- Email authentication (register, verify, login, password reset)
- Two-factor authentication (2FA/TOTP)
- JWT tokens with 30-day expiry
- CLI login with 2FA support

## 2026-01-05

### Added
- openSUSE Tumbleweed support

## 2026-01-01

### Added
- Initial release
- Steam game detection and benchmarking
- MangoHud integration for frametime recording
- HTML reports with interactive charts
- Upload to community database
- Multi-GPU support
- Game settings tracking (preset, RT, upscaling, etc.)
