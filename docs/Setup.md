# Setup

## 1. Set up the controller

In the Protege web interface, create an **operator** for Home Assistant, for example `homeassistant`.

| Setting | Recommendation |
|---|---|
| **Permissions** | View status and the event log. Control only the areas, doors and outputs you want in Home Assistant. |
| **Session timeout** | About **15 minutes**. The integration keeps one session open and logs out when it stops. If Home Assistant crashes, the controller frees the session after this time. |
| **Don't give it** | Programming or user-management rights. If it's allowed to read names and settings it uses them; if not, it still works. |

> [!WARNING]
> This controls a live security system. Give the operator only what Home Assistant needs, and test arming, disarming and door control while you're on site.

## 2. Add the integration

[![Add the integration to your Home Assistant.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=protege_wx)

If the controller gets its address by DHCP, it may already be waiting under **Settings > Devices & services > Discovered**, with its address filled in (port 7377 assumed; change it if yours differs).

> [!NOTE]
> Discovery matches any device whose network address (MAC) starts with ICT's prefix, `00:1B:C2`. Other ICT products, such as a GX controller or a reader module, can show up too. Check the address before you add it, and ignore any that aren't a WX controller. Otherwise go to **Settings > Devices & services > Add integration > ICT Protege WX** and enter:

- **Host:** the web interface address and port, for example `192.168.1.10:7377`. `http://` is optional. If the web interface uses HTTPS, start with `https://`, for example `https://192.0.2.10`.
- **Verify the SSL certificate:** only for an `https://` address. Leave it off for the self-signed certificate controllers ship with. Turn it on if you've installed a certificate Home Assistant trusts. You can change it later in the options.
- **Operator username and password.** The password itself is never sent to the controller: the controller sends a one-off random value, and Home Assistant answers with a value worked out from it and the password (a challenge and response), which is useless to anyone who sees it.

Setup checks what the operator can see. If something's hidden (the event log, record details, doors), it tells you what that costs, so you can fix the role and re-check, or carry on.

Areas, doors, inputs, trouble inputs and outputs are discovered with their names from the controller.

## 3. Options

**Settings > Devices & services > ICT Protege WX > Configure** has five sections:

- **Settings:**
  - update interval (1 to 30 s, default 1 s)
  - update interval when quiet (default 2 s): used once nothing has changed for a minute; it goes back to the normal interval as soon as a zone, door, delay or event changes
  - "Arming" display
  - notifications for failed arms (on by default)
  - whether a PIN is needed to arm (on by default; only applies once you add users)
  - whether a PIN is needed to unlock doors (off by default; only applies once you add users). When on, the lock asks for the PIN of a user allowed to disarm, wrong PINs count towards the same lockout, and a door's Hold open switch and Visitor unlock button refuse: use `protege_wx.unlock_door` or `protege_wx.visitor_unlock` with a `code`
  - outputs to add as their own devices (every other output is added turned off)
  - outputs that need a PIN to turn on (only applies once you add users), for outputs wired to door strikes or gates. Their switches then refuse to turn on: use `protege_wx.pulse_output` with a `code`. Turning off never needs one
  - visitor unlock time (1 to 240 minutes, default 15)
  - how long [Arm when ready](Arm-when-ready.md) waits (1 to 240 minutes, default 30)
  - whether to verify the SSL certificate (off by default; only for an `https://` address)
- **Alarm areas:** per area, what Night arms as (instant, stay or off), and the exit and entry delays (0 to 600 s). Only areas with inputs are listed, and only the Night modes the controller allows. Delays the controller reports are filled in for you; otherwise the defaults are 60 s exit and 30 s entry.
- **Input types:** motion, door, window, smoke and so on, per input.
- **Users and PINs:** add, edit or remove users and choose whether each can arm and disarm. PINs are at least 4 digits and must be different for each user; use 6 or more, which take far longer to guess. Only a salted hash of each PIN is stored: a one-way scramble of the PIN mixed with random data, so the PIN can't be read back from it. After 5 wrong PINs in 5 minutes, or 20 in a day, every PIN is blocked for 5 minutes, and Home Assistant shows a notification. Each lockout after that doubles (10 minutes, 20, 40, then an hour at most) until a day passes without one. A right PIN doesn't clear the count, and the PIN of a user who is turned off, expired, outside their hours or not allowed to do something counts as a wrong one. Lockouts survive reloads and restarts. These users are separate from the controller's own keypad users.
  Each PIN can also be limited: turned off without deleting it, only on certain days, only between two times (an overnight range like 22:00 to 06:00 works), or until a last day. A PIN used outside its limits is refused with the reason.
- **Alarmo sync:** see [Apple Home and Alarmo](Apple-Home-and-Alarmo.md#alarmo).

## Changing the address or login

If the controller's address or the operator's password changes, open the integration's ⋮ menu and choose **Reconfigure**. If the password stops working, Home Assistant asks you to sign in again: look for **Re-authenticate** under **Settings > Devices & services**. Either way, your devices and entities are kept.

Next: add the [Alarm card](Alarm-card.md) to a dashboard.
