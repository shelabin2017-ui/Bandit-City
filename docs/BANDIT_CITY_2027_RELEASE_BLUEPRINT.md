# BANDIT CITY 2027 — Release Blueprint

## Release target
- Coordinated launch with ORBITA: 2027-01-01 00:00:00 Europe/Moscow.
- Repository: `shelabin2017-ui/Bandit-City`.
- Release branch: `release/bandit-city-2027`.
- Keep gameplay changes isolated on this release branch until the release is verified. The only immediate `main`-branch change is a security redaction that moves private donation details out of tracked source; it does not deploy to the VPS or change the live service.

## Current production baseline (audited from repository)
- Python VK Long Poll game; SQLite with WAL.
- Runtime: `/root/Bandit-City`, `.venv`, `bandit.db`, `.env`; systemd unit `bandit-city.service`.
- Existing gameplay: registration/onboarding, profile, jobs and progression, businesses and stock, referrals/transfers, scams/robbery, cars/garage, item shop, casino, bank, daily rewards, achievements, leaderboard, contracts, gangs, PvP duels, NPCs, events, promo codes, role-based admin/moderation.
- `run.py` applies gameplay enhancements and phone input fixes before starting the stable `bot.py` core.
- Existing deployment script preserves `.env`, `bandit.db`, and `.venv`, runs compile/tests/selftest, restarts the service, and rolls back project files on failure.

## Non-negotiable safety
1. Do not reset, replace, or migrate the live player database destructively.
2. Keep `.env`, VK tokens, `bandit.db`, and `.venv` out of Git/release archives.
3. No second Long Poll process against the same community token during rollout.
4. Every economy mutation must be transactional and auditable; validate balance, ownership, cooldown, and role on the server side.
5. Keep idempotency for rewards, promo codes, purchases, and event claims.
6. Do not enable a 15-minute automatic release updater for the production service as part of this project. The coordinated launch is a controlled cutover.
7. Do not depend on paid GitHub Actions minutes. Use local/static validation where possible; report checks that were not run.

## 2027 workstreams
### A. Game loop and progression
- Audit balance sources/sinks, cooldowns, offline accrual, daily/weekly reset boundaries, and duplicate reward paths.
- Improve the player journey: onboarding, clear next goals, daily/weekly tasks, achievements, progression feedback, and return-after-absence messaging.
- Expand repeatable city activities without creating unbounded currency inflation.

### B. Economy and player retention
- Add transparent transaction history for all major cash changes.
- Ensure casino, robbery, transfers, duels, businesses, and rewards have server-side limits and atomic balance changes.
- Review business catch-up caps and stock limits so long downtime cannot create runaway payouts.
- Review anti-abuse controls for multi-account farming, referral abuse, promo abuse, and repeated event claims.

### C. City content and social systems
- Audit gangs, contracts, NPC jobs, city events, phone contacts, and duels for complete user flows and stale callbacks.
- Improve gang treasury controls and role permissions only with clear ledger entries.
- Keep moderation and owner actions permission-checked in the handler, not merely hidden in keyboards.

### D. Interface and media
- Audit every main menu and nested keyboard for reachable actions, pagination, stale states, and mobile readability.
- Review profile and feature cards, fallback behavior when VK photo upload fails, and card cache invalidation.
- Keep optional media failures from blocking core text/game actions.

### E. ORBITA integration
- Keep the integration isolated behind explicit configuration and signed, expiring, one-time claims.
- Bind VK ID and in-game nickname to the ORBITA account through a verifiable flow.
- Grant exactly +50 internal ORBITA currency once per eligible VK account/claim; store a durable claim record and reject replay.
- Do not expose VK tokens, ORBITA secrets, signatures, or personal account data in logs or client-visible messages.
- ORBITA integration failure must not break normal Bandit City gameplay.

## Release sequence
1. Complete static audit and implement changes on this branch only.
2. Add/adjust regression tests for economy, persistence, callbacks, roles, and integration replay protection.
3. Run compile checks, unit tests, and `selftest.py` locally or in an isolated environment; do not claim success when not run.
4. Test against a copied database, never the live `bandit.db`.
5. Prepare a versioned release archive that excludes secrets, databases, logs, backups, and virtualenv.
6. Verify archive integrity and rollback procedure.
7. Before launch, create and validate a fresh production backup; confirm service and database health.
8. Coordinate Bandit City and ORBITA cutover for 2027-01-01 00:00 Moscow time. If either system fails its health check, roll back that system without deleting player data.

## Acceptance checklist
- Existing player accounts, balances, inventory, cars, businesses, gangs, and progression survive update.
- No duplicate reward or payment can be claimed by replaying a callback/request.
- No economy action can produce a negative balance or bypass ownership/cooldown/role checks.
- Long Poll runs as one service instance.
- VK send/photo failures do not crash the game loop.
- Tests and selftest pass against isolated test data.
- Backup restore is documented and verified.
- ORBITA link is optional, signed, one-time, and isolated from core gameplay.
- Production deployment is separately confirmed; a Git commit or release archive is not proof of deployment.

## Implemented on the release branch (static review; tests not yet executed)
- Donation payment instructions are read from private `.env` settings. If any setting is missing, the game stores the request but fails closed and tells the player not to transfer money. No personal payment details remain hardcoded in `donation.py`.
- Daily and weekly contract periods use `Europe/Moscow`, so resets follow Moscow calendar boundaries.
- Gang leaders can transfer leadership to an existing member by VK ID; the status screen shows the command only to the leader when the gang has multiple members.
- Gang treasury deposits validate the player's available balance and guard SQLite's signed 64-bit integer limit.
- Duel settlement now debits both agreed stakes, credits the winner with the full pot, records the net transfer in the economy ledger, and rolls back failed settlements before marking the duel cancelled. Replayed accept callbacks remain rejected.
- Legacy and portfolio passive-business ticks now use the observed `last_tick` as a compare-and-set guard, preventing stale worker snapshots from crediting the same production interval twice.
- Regression tests were added for missing payment configuration, Moscow midnight rollover, gang leadership transfer, extreme gang deposits, stale business tick idempotency, duel payout accounting, ledger entry, replay protection, and balance changes before acceptance.
- The VPS deploy script now discovers both root-level `test_*.py` modules and the dedicated `tests/` suite, so existing and newly added regression tests are included in release validation.

- /orbita now creates a 15-minute HMAC-signed Telegram deep link bound to the player's VK ID and normalized Bandit City nickname. ORBITA validates the signature and entered nickname, records a unique durable claim, and credits +50 internal Orbits exactly once. The shared BANDIT_LINK_SECRET is required in both private .env files; the example stays blank.
- The link is optional and isolated from normal game actions. Production linking remains disabled until the same private secret is installed in both services and the ORBITA migration is applied.

## Reciprocal ORBITA partnership and button-first UX

- Main menu exposes **🤝 ORBITA × BANDIT CITY**; the secondary menu also exposes **🌌 ORBITA · партнёр проекта**. Both open the partner screen by button; `/orbita` remains as an advanced compatibility shortcut.
- The partner screen presents the official Telegram bot link, explains both products, and offers a personalized 15-minute signed link for the +50 internal Orbits reward when the shared secret is configured.
- If the secret is not configured, the screen still advertises ORBITA but clearly states that the account-link reward is not active yet. It never claims that an unconfigured reward was paid.
- ORBITA's main keyboard has a **🤝 Партнёры** entry. It links back to Bandit City only when the canonical public community URL is supplied through private `BANDIT_CITY_URL`; no guessed VK URL is permitted.
- Cross-promotion is mutual, labelled, and non-intrusive. Both projects remain independent products; partner screens do not block normal gameplay or dating flows.
- The partner UX and all linked account rewards are staged for **2027-01-01 00:00 Europe/Moscow** and are not live until both services are deployed and configured.


## Button-first game navigation

- Gang management is available through guided buttons: create, join by invite code, contribute to the treasury, transfer leadership, and leave with explicit confirmation. Text input is requested only for the one value required by the selected action.
- PvP duels are available through a dedicated **⚔️ Дуэли** menu with buttons to issue a challenge or accept an existing challenge. The 1,000 cash stake, five-minute expiry, target-only acceptance, and server-side settlement rules remain unchanged.
- Daily and weekly contract rewards are claimed through visible **🎁 Забрать** buttons. Slash commands remain available as optional shortcuts.
- The partner button is pinned in the main menu; the VK menu pager keeps it visible on every page, while long feature menus continue to paginate without dropping actions.
- This is a navigation improvement, not a removal of server-side validation. All economy and permission checks remain in the existing game services.
