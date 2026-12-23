# Changelog

## Unreleased

Needs the next aioprotegewx release: raise the pin in `manifest.json` before releasing this.

- Security: a command (unlock, disarm, arm...) is no longer sent a second time when the controller's reply is lost or can't be read, because it may already have run (aioprotegewx). You get an error instead; check the door or area before trying again.
- Security: disarming an area now also stops its **Arm when ready**. Before, the wait carried on, so the area armed as soon as the last door closed behind whoever had just disarmed it. This covers the alarm panel, the all-areas panel, `protege_wx.disarm_all`, voice, notification buttons, Alarmo, and a disarm at a keypad, a reader or by a schedule. The wait ends as `cancelled`.
- Security: a visitor unlock saves its re-lock before it unlocks the door. Before, if the controller unlocked the door but its reply was lost, or Home Assistant stopped at that moment, the door stayed unlocked with nothing to lock it. If the controller refuses the unlock, no re-lock is left behind. A lock that was still finishing when a visitor unlock started (locking the door, turning **Hold open** off, or an earlier visitor's time running out) no longer removes the new re-lock either.
- Security: PIN guessing is limited properly. A right PIN no longer clears the count of wrong ones (anyone with a PIN of their own could keep guessing), and 20 wrong PINs in a day now lock too, however slowly they're tried. To keep a guesser from shutting the household out, a lockout now lasts at most an hour (it was up to a day) and the doubling starts afresh after a day without one. A longer lockout saved by an earlier version is cut to an hour.
- Security: the PIN of a user who is turned off, expired, outside their hours or not allowed to do something now gets the same "Wrong PIN" answer as any other, without the user's name, and counts as a wrong PIN. The reason goes to Home Assistant's log at info level.
- Fixed: the **door unlock schedule** blueprint left the door unlocked if the controller was offline, or the lock command failed, when the schedule ended. It now locks the door when the controller is back, and tries again every 30 seconds until it's locked. A visitor unlock that starts between tries, or is still running when the controller comes back, is left alone (the **Hold open** switch now has a `visitor_until` attribute for this). With an area picked, a controller coming back no longer locks the door during open hours, and never unlocks it, so a schedule that starts while the controller is offline leaves the door locked. **Import the blueprint again to get this.**
- Fixed: when an automation was restarted or stopped while one of its commands was finishing, every entity went unavailable until the next poll, and Home Assistant silently skips commands to unavailable entities, a disarm included. The status read after a command now always finishes.
- Fixed: one empty or `FAIL` reply to a status read made every area, zone or door unavailable for a moment. The last readings are now kept for up to two such replies in a row, as they already were for a "command failed" reply.
- Fixed: old event-log lines could be sent to automations as if they had just happened: everything on the first page when the first read after a start came back empty, and whatever happened during an outage of more than 2 minutes when nothing newer followed. They're now kept as history. Alarms (fire too), failures to arm and forced doors from the last 10 minutes are still announced, both after an outage and on the first read. Duress, panic and medical alarms are announced however old they are, except on the first read, where the same 10 minutes apply.
- Fixed: on the first read after a start, an alarm or emergency stamped slightly ahead of Home Assistant's clock was filed as history instead of being announced. A door forced open while Home Assistant was starting is now announced too.
- Fixed: "Can I arm?" and "Is the house armed?" answered from old readings while the controller was unreachable, so they could say the house was ready to arm, or armed, when it wasn't. They now say they can't tell.
- Privacy: diagnostics no longer contain the names of areas, doors, inputs and outputs, or the name of the person who raised a panic, medical or hold-up alarm. Records keep their numbers, and event lines that aren't recognised keep only their first word.
- Changed: a command that fails now says "The command wasn't confirmed" with the reason, because with a lost reply the controller may have run it.
- Fixed: the Repair saying a door won't lock after a visitor unlock stayed when the door was locked after a reload of the integration. It now clears once the door is locked.
- Fixed: removing a controller that never came back left its "unreachable" Repair behind for good.
- Fixed: when a controller came back but refused the login, the "unreachable" Repair stayed next to the request for a new password.
- Fixed: the alarm history calendar went off while an area was still armed, as soon as an alarm, a failure to arm or another area's period had started later and ended.
- Fixed: arming an area that was already armed (home to away, say) wiped the first period from the alarm history calendar. It now ends where the new one starts.
- Fixed: the alarm history calendar missed whatever happened while Home Assistant was restarting or the controller was unreachable, so an area disarmed then showed as armed from there on. It now catches up from the controller's log. Automations still get only news.
- Fixed: the alarm history calendar lost what was added in the last 5 seconds before a reload of the integration.
- Fixed: the alarm history calendar now follows the areas' live status whenever the log has a gap (a long outage, a page that couldn't be read, the controller's clock set back). An area found disarmed ends its period, one found armed starts one, and the period of a renamed or deleted area ends. The entry says when a time is only when Home Assistant noticed. If the controller's clock is ahead, the calendar no longer stays `on` after a disarm until the clocks agree. An area that is always armed now keeps the calendar `on`, so an automation that waits for it to turn `off` needs another trigger, such as the area's alarm panel.
- Fixed: a person's **last seen** missed badge-ins from while Home Assistant was restarting or the controller was unreachable, and showed when the line was read instead of when the door was used.
- Privacy: removing the integration now deletes the alarm history calendar's file, and the file of who was last seen no longer comes back a few seconds after.
- **Check your automations:** after a restart or an outage, **last seen** and the alarm history calendar can now change well after the fact. An automation that greets, unlocks or disarms should use the door's event entity, which only gets news, or check that the time in **last seen** is recent.

## 0.13.0

- New: **Alarmo handles everything**, a third Alarmo sync direction. It syncs both ways, puts every zone of the area in Alarmo's sensor list (switched off, so Alarmo never alarms on its own), and triggers Alarmo when the controller goes into alarm, so Alarmo's notifications and actions run. Zones already in Alarmo are never rewritten, so changes made on Alarmo's page stay; switching away removes only the zones it added. A repair appears if Alarmo can't take the sensors, and a daily workflow opens an issue when a new Alarmo release changes what it relies on. Tested against a simulated Alarmo; see [Alarmo](docs/Apple-Home-and-Alarmo.md#who-handles-the-alarm).

## 0.12.0

Needs aioprotegewx 0.1.7.

- New: `protege_wx.disarm_all` disarms an area and its 24-hour part, and `protege_wx.set_24_hour` arms or disarms only the 24-hour part. Both check PINs like the alarm panel does.
- New: `protege_wx.door_lockdown` puts one door in the controller's own lockdown (entry only, exit only, both with access, or full) or clears it, and `protege_wx.reset_door_duress` resets a door duress alarm. A `full` lockdown is for admins only (automations, and scripts started by an admin, can run it). Lockdown needs no PIN; clearing it and resetting duress need the unlock PIN when that's on. Tested against a simulated controller only.
- Fixed: the alarm panel's `open_zones` attribute is now always there (an empty list when every zone is closed). Before, it was missing while ready, so Spook reported the notifications blueprint as reading an attribute it couldn't find.

## 0.11.0

Released 14 December 2026. Needs aioprotegewx 0.1.6.

- Fixed: Home Assistant 2026.12 warned that the integration unpacks a `DeviceInfo`, which stops working in 2027.12. It now uses `as_dict()` where it exists.
- New: HTTPS. Start the address with `https://` for a controller whose web interface is HTTPS-only (firmware 4.00.1676 or later can be set that way). A new **Verify the SSL certificate** setting, in setup, Reconfigure and the options, is off by default because controllers ship with a self-signed certificate. Plain HTTP and existing entries work as before. Port 443 without `https://` now gets a hint instead of "HTTPS isn't supported". Uses aioprotegewx 0.1.6. HTTPS has only been tested against a simulated controller.

## 0.10.0

- **Needs Home Assistant 2025.7.2 or newer** (was 2025.6.0). Uses aioprotegewx 0.1.5, which needs aiohttp 3.12.14 and cryptography 44.0.1 or later; Home Assistant 2025.7.1 and older pin older versions, so the integration couldn't install there. With 0.1.5 the integration logs in again after a reply it can't decrypt (for example after the controller restarts), and after two refused new sessions in a row it waits an hour and tries once more before asking for the password again.
- Security: `protege_wx.set_user_enabled` is admins only, like editing users in the options. Before, any Home Assistant user could turn a disabled PIN back on, or turn someone's PIN off. Automations and scripts can still run it.
- Security: the PIN lockout doubles with each lockout in a row (5 minutes, then 10, 20 and so on, up to a day) until a PIN is accepted (a disabled, expired or out-of-schedule user's PIN doesn't count), PIN checks run one at a time so parallel guesses can't slip past it, and it is saved, so restarting Home Assistant no longer clears it. A lockout shows a notification. The PIN form now suggests 6 or more digits.
- Fixed: the Force arm buttons ignored the area's "Allow arm away" and "Allow arm night" switches. They now refuse a mode that is turned off, as the alarm panel does.
- Fixed: reauthentication and reconfiguring stopped with "wrong controller" for a controller found by DHCP before its serial number could be read (its MAC address stood in as its ID), once the serial became readable.
- Privacy: diagnostics redact the controller's MAC address.
- Security: new option "Outputs that need a PIN to turn on". Outputs wired to a door strike or gate could be switched without the unlock PIN. Picked outputs need the PIN of a user allowed to disarm, given to `protege_wx.pulse_output` (new `code` field); their switches refuse to turn on. Nothing changes until you pick outputs.
- Docs: the README and "How it protects your controller" explain what plain HTTP exposes and recommend an isolated VLAN or firewall rule, a long operator password and an operator with only the permissions Home Assistant needs.
- Quality scale self-assessment: dynamic devices (the Rescan button is manual) and unique config entry (no serial, no unique ID) are marked to do.
- CI: the integration's requirements install against Home Assistant's own pins, so a conflict fails the build. Actions are pinned by commit, workflow tokens get write access only in the jobs that need it, checkouts don't keep the token, and Dependabot keeps the action pins current.
- Removed an empty `custom_components/__init__.py`. Home Assistant loads `custom_components` as a namespace package, and nothing imported it.
- Fixed: when the controller keeps refusing one status table (for example area status for an operator without that permission), only that table's entities go unavailable, after 3 refused polls in a row. A single refusal (the controller is busy) keeps the last readings, and a good read resets the count. Before, setup failed and retried forever, or every entity went unavailable after three polls. Setup asks again on a refusal and lists a table still refused after 3 tries in its permissions warning instead of showing "Unexpected error".

## 0.9.2

Released 7 December 2026.

- Fixed: the Alarmo sync and arm-when-ready tasks belong to the config entry, so they are stopped and awaited when the integration unloads instead of running on.
- Tests no longer fail on some days of the month (event-log stamps now use the real weekday), and use a made-up user name.
- Workflows: the Validate token is read-only, hassfest and the HACS action are pinned to commits, and the release workflow passes the version through the environment.

## 0.9.1

Released 30 November 2026.

- The notification blueprints' example now reads `notify.mobile_app_alexs_phone`.
- New logo and Home Assistant brand images, and a matching README header. No behaviour changes.

## 0.9.0

Released 2026-11-24.

**Before you update**

- Every output (PGM) on the controller now gets a switch. Outputs you didn't choose in the options are added to the controller device, turned off. Nothing changes until you turn one on.

**New**

- **`protege_wx.lockdown`** locks every door on every controller, with each door's own lock command. Admins only, no PIN needed (locking only makes the site more secure). It also locks held-open doors and cancels visitor unlocks, carries on past a door that won't lock, and records who ran it in the logbook and the log. It isn't the controller's own lockdown mode, which the web interface has no command for. See [Actions](docs/Actions.md#lockdown).
- **Outputs are found automatically.** Turn on the ones you want under Entities. Outputs chosen in the options still get their own device, as before.

**Not added, and why**

- Setting the controller's clock: the web interface command that sets the time hasn't been captured, so the clock drift check still only warns.
- Reading the controller's users and cards: the web interface's user records haven't been captured. (The integration's own PIN users are unchanged.)

## 0.8.3

Released 2026-11-24.

**Before you update**

- Needs Home Assistant 2025.6 or later (was 2025.1), the oldest version the tests run on.
- Reloading, disabling or removing the integration now locks any door held open by a visitor unlock straight away, instead of leaving it to the end of the visitor time.

**New**

- **Optional PIN for unlocking doors.** Turn on "Require a PIN to unlock doors" in the options (off by default, so nothing changes unless you do). Unlocking then needs the PIN of a user allowed to disarm, and wrong PINs count towards the same lockout as the alarm. `protege_wx.unlock_door` and `protege_wx.visitor_unlock` take a `code`; a door's Hold open switch and Visitor unlock button refuse while it's on.
- A Repairs issue when a door can't be locked at the end of a visitor unlock after 3 tries. It clears once the door locks.

**Improved**

- One missed reading no longer makes everything unavailable: up to 2 failed polls in a row keep the last readings, and entities go unavailable on the 3rd.
- The All areas panel checks a PIN once, so a wrong PIN counts once instead of once per area.
- The wrong-PIN lockout is kept across a reload of the integration, and is forgotten only when the integration is removed.
- Actions are set up once with the integration, and say clearly when the target's controller isn't loaded.
- The connection to the controller uses Home Assistant's own connection pool, with its own cookie jar.
- A visitor unlock that couldn't be locked when the integration was removed is locked when the same controller is added again.
- The "Alarm didn't arm" notification is kept separate for each controller.
- Polling error messages are translatable.
- Removing the integration also clears its login guards and health tracking from memory.
- aioprotegewx 0.1.2.

**Docs**

- Fields, ranges and more examples for every action, and why `protege_wx.arm` says `stay` while `protege_wx.arm_when_ready` says `home`.
- Supported models, a warning that DHCP discovery matches any ICT device, debug logging for both loggers and the "Enable debug logging" button, a note about the plain HTTP web interface, and plainer words for PGMs and the login.
- Older web interfaces are described honestly: tested only against a simulated controller.

## 0.8.2

Released 2026-11-22.

**Fixed**

- On a controller set to month/day dates, event-log times from the 1st to the 12th of a month were read as day/month (4 March became 3 April). The weekday the controller prints now decides which it is (aioprotegewx 0.1.1). Controllers set to day/month, like the Australian default, were not affected.

## 0.8.1

Released 2026-11-20.

**Improved**

- Fully typed (mypy strict, checked in CI) and tested to at least 95% in every module, with CI failing below that. The new tests cover the voice answers, every options step (including editing a user's PIN), the Alarmo sync, arm when ready, triggers, visitor unlocks and the all-areas panel.
- Ready for Home Assistant's probatio schemas while still working on older versions.
- Nothing changes in how the integration behaves.

## 0.8.0

Released 2026-11-20.

**Changed**

- The controller client moved into its own library, [aioprotegewx](https://github.com/olliemaller/aioprotegewx) on PyPI, so other projects can use it. Home Assistant installs it for you; nothing changes in how the integration works.

**Fixed**

- When two names overlap (doors "Front" and "Front Door", say), an event for the longer one was matched to the shorter. It now matches the right one.

## 0.7.0

Released 2026-11-20.

**New**

- **Found automatically.** A controller that gets its address by DHCP shows up under **Discovered**, with its address filled in; you add the operator login. ICT devices are recognised by their MAC address (starting `00:1B:C2`).
- **Follows a new address.** Once Home Assistant knows a controller's MAC address, it updates the address by itself if the controller moves. A controller you added by hand learns its MAC the first time it's seen.

## 0.6.1

Released 2026-11-20.

**Improved**

- Setup errors (controller unreachable, login rejected) are translatable.
- Brand images trimmed to Home Assistant's rules, and a `quality_scale.yaml` self-assessment against every quality scale rule.
- Docs: removing the integration, and known limitations.

## 0.6.0

Released 2026-11-17.

**New**

- **PIN limits.** Each user's PIN can be turned off without deleting it, limited to certain days, to a time range (overnight works) or to a last day: for a cleaner, tradesperson or guest. Set them under **Users and PINs**. A PIN used outside its limits is refused and says why. New action `protege_wx.set_user_enabled` turns a PIN on or off from an automation.
- **Allow arm switches** per area (away, home, night). Turn a mode off and Home Assistant, the alarm card and voice assistants stop offering it for that area.
- **All areas** alarm panel when there's more than one area: arm or disarm everything at once, through each area's own checks.
- **Alarm history** calendar: armed periods with who armed them, alarms and failures to arm, kept across restarts.
- **Quieter polling.** After a minute with nothing happening, the controller is read every 2 s instead of every 1 s (*Update interval when quiet*). It switches back the moment a zone, door, delay or event changes, or after a command. That halves the load on the controller most of the day.
- Zone sensors have a `trips_today` attribute: how many times the zone opened today.
- **Notifications blueprint:** optional camera snapshot on alarm, entry delay, emergency and door forced notifications.
- **New blueprints:** *Auto arm* (arm away when everyone's left, and at bedtime when everyone's home, using Arm when ready) and *Door unlock schedule* (hold a door open while a schedule is on, optionally only while disarmed).

## 0.5.0

Released 2026-11-17.

**Fixed**

- **Alarms during a Home Assistant restart weren't announced.** The first read of the controller's log after a start was treated as history. An alarm, a duress/panic/medical alarm or a failure to arm logged while Home Assistant was restarting fired no automations or notifications. Those from the last 10 minutes are now announced on the first read, with `replayed: true` on the event so automations can tell. Everything else on that page stays history.
- **Busy spells could lose events.** Only the newest page of the log was read. If more happened between two reads than one page holds (after a network drop, or a crowd through a door), the earlier lines were never seen. When every line on the newest page is new, earlier pages are now read until the last known line turns up (up to 3 pages).

**New**

- **Rescan controller** button on the controller device (under Configuration). It reads the controller again, so doors, zones and outputs added or renamed on the controller appear without removing the integration.
- New black-and-white icon, logo and banner, with dark-mode versions of the icon and logo for Home Assistant's integration list.
- README badges now match the black-and-white look.

## 0.4.3

Released 2026-11-04.

- **Force arm buttons follow the PIN rule.** When arming needs a PIN, the Force arm away and Force arm night buttons now refuse (a button can't take a PIN) instead of arming without one. Use the `protege_wx.arm` action with `force: true` and a `code`. If you don't require a PIN to arm, nothing changes.
- The alarm card's help link in the card picker now opens the card's documentation.
- Documentation checked line by line against the code and corrected: event fields, which entities start disabled, option ranges, PIN rules, Arm when ready after a restart, the bypass PIN rule, voice with AI agents, and more.
- The setup form says `http://` is optional.

## 0.4.2

Released 2026-11-04.

- Setup now says clearly when an HTTPS address is entered: this integration uses the web interface over plain HTTP, and points HTTPS and licensed (Automation and Control) panels to [ICT Protege](https://github.com/caboose014/ICT-Protege-Home-Assistant) by caboose014.
- README: a "Which integration is right for you?" guide and a credit to caboose014's ICT Protege, which credits this project too.
- Documentation moved to [docs/](docs/README.md) (also published to the wiki); the README is now a short overview with the new alarm card in light and dark.
- Added a security policy, contributing guide, code of conduct, accessibility statement and pull request template.

## 0.4.1

Released 2026-11-03.

- The project now stands on its own: the alarm card, README, brand images and blueprint no longer carry any company branding.
- Area, door, input and output devices now show Integrated Control Technology as their manufacturer.
- **Alarm card redesign:** quieter and easier to read. It uses your Home Assistant theme's font and colours, shows the state with a tinted icon, puts one line underneath about what matters now (open zones, the exit delay, who set it off), keeps the arm modes on one row, and has a round, phone-style PIN pad. Buttons respond to the press and respect reduced motion.

## 0.4.0

Released 2026-11-01.

**Before you update**

- Needs nothing new. Home Assistant 2025.1 or later still works; the automation triggers and conditions need 2026.10 or later.
- Two entity names are shorter so they read well with Home Assistant 2026.11's device-plus-entity names: a door's **Door** sensor is now **Position**, and the controller's **Controller events** are now **Events**. Entity IDs you already have don't change.
- Outputs you added as switches now each get their own device, under the controller, so you can put them in an area. Their entity IDs don't change.

**New**

- **Arm when ready.** Each area has an **Arm when ready** switch and a mode select (Away, Home or Night), both under the area's configuration. The area arms the moment every zone closes and the panel says it's ready, or gives up after 30 minutes (set in the options) and says what was still open. Turn the switch off to stop. When arming needs a PIN, the switch refuses: use the alarm card's button or the `protege_wx.arm_when_ready` action with a code. Voice assistants don't get the switch by default, and turning on a whole area or device never arms the alarm. A reload or restart stops a wait and says so.
- **Automation triggers and conditions** in the automation editor (Home Assistant 2026.10+): Access granted (optionally only certain people, card or PIN), Access denied, Door forced or left open, Area failed to arm, and Duress, panic or medical alarm; and the condition Area is ready to arm.
- **Alarm card:** a visual editor (no YAML needed), an **Arm when ready** button while zones are open, a status dot beside the state, and pill buttons.
- **Home Assistant Marketplace ready** (2026.11): manifest categories, the HACS action passing with no ignored checks, and these notes shown in **Settings** > **Updates**.

**Fixed and tidied**

- Assist's "Is the house armed?", "Can I arm?" and "Who came in last?" weren't understood on Home Assistant 2026.x, which changed how integrations add sentences. They work again.
- Renaming an entity in Home Assistant 2026.11 updates it in place instead of removing and re-adding it. The Alarmo sync follows a renamed alarm panel.
- In the hour the clocks go back, controller log lines were read as an hour old, so Activity added "(at ...)" to them and a few checks treated them as history. The repeated hour is now read correctly.
- New README banner and brand icons.

## 0.3.2

Released 2026-10-26.

- The alarm card's recent activity skips restart states and repeats.

## 0.3.1

Released 2026-10-26.

- The alarm card registers in Home Assistant's own element registry, so dashboards no longer say "Custom element doesn't exist".
- Area exit and entry delays are read from the controller's real field names.

## 0.3.0

Released 2026-10-26.

- Visitor unlock, and Forced open and Left open sensors for doors.
- Night mapped to instant or stay, Vacation, emergency alerts, what set the alarm off, a delay countdown, zone and person activity, and clock drift checks.
- Walk test switch and two-way Alarmo sync.
- Assist questions, setup permission checks and a release zip.
- The alarm card, an actionable notifications blueprint, stay-arm zones and late times in the logbook.
- Fixes from an independent review: visitor unlock ignores readings from before the unlock and keeps the re-lock if locking fails; Night and Vacation survive restarts; failed-to-arm events carry the entity and mode.

## 0.2.4

Released 2026-10-26.

- Logbook entries in plain English for area, door, access, trouble and system events.
- Repairs for an unreachable controller, low supply voltage and an unreadable event log.
- Connection and open zones sensors.
- Works on Home Assistant 2025.1 and later.
- README images use full links so HACS shows them.

## 0.2.3

Released 2026-10-25.

- Devices the integration creates are named, and the controller keeps ICT as its manufacturer.
- README fixes.

## 0.2.2

Released 2026-10-25.

- README tidied.

## 0.2.1

Released 2026-10-25.

- Health and doors are read on the first poll, and everything is read again straight after a command.
- Brand images, screenshots and a full README.
