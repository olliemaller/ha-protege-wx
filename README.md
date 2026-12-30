<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/olliemaller/ha-protege-wx/main/images/banner-dark.png">
    <img src="https://raw.githubusercontent.com/olliemaller/ha-protege-wx/main/images/banner.png" alt="Protege WX for Home Assistant" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://www.home-assistant.io/integrations/marketplace/"><img src="https://img.shields.io/badge/Marketplace-Custom-FFFFFF?style=for-the-badge&logo=homeassistant&logoColor=white&labelColor=000000" alt="Home Assistant Marketplace"></a>
  <a href="https://github.com/olliemaller/ha-protege-wx/releases"><img src="https://img.shields.io/github/v/release/olliemaller/ha-protege-wx?style=for-the-badge&color=FFFFFF&labelColor=000000" alt="Release"></a>
  <a href="https://github.com/olliemaller/ha-protege-wx/actions/workflows/validate.yml"><img src="https://img.shields.io/github/actions/workflow/status/olliemaller/ha-protege-wx/validate.yml?branch=main&style=for-the-badge&label=checks&labelColor=000000" alt="Checks"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2025.7.2%2B-FFFFFF?style=for-the-badge&logo=homeassistant&logoColor=white&labelColor=000000" alt="Home Assistant 2025.7.2+">
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/LICENSE"><img src="https://img.shields.io/github/license/olliemaller/ha-protege-wx?style=for-the-badge&label=licence&color=FFFFFF&labelColor=000000" alt="Licence"></a>
  <a href="https://maller.com.au/projects/protege-wx/"><img src="https://img.shields.io/badge/Read-the%20write--up-FFFFFF?style=for-the-badge&labelColor=000000" alt="Read the write-up"></a>
  <a href="https://maller.com.au/"><img src="https://img.shields.io/badge/Site-maller.com.au-FFFFFF?style=for-the-badge&labelColor=000000" alt="maller.com.au"></a>
</p>

<p align="center">
  <b>Arm, disarm, unlock and watch your ICT Protege WX from Home Assistant and Apple Home.</b><br>
  Through the controller's own web interface, so <b>no Automation and Control licence is needed.</b>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=olliemaller&repository=ha-protege-wx&category=integration"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open in the Marketplace"></a>
  &nbsp;
  <a href="https://my.home-assistant.io/redirect/config_flow_start/?domain=protege_wx"><img src="https://my.home-assistant.io/badges/config_flow_start.svg" alt="Add integration"></a>
</p>

<p align="center">
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Installation.md">Install</a> ·
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Setup.md">Set up</a> ·
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Features.md">Features</a> ·
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Automations.md">Automations</a> ·
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Troubleshooting.md">Troubleshooting</a> ·
  <a href="https://github.com/olliemaller/ha-protege-wx/blob/main/docs/README.md">All docs</a>
</p>

---

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/olliemaller/ha-protege-wx/main/images/alarm-card-dark.png">
  <img src="https://raw.githubusercontent.com/olliemaller/ha-protege-wx/main/images/alarm-card.png" alt="The alarm card: two zones open, arming away when ready, and armed away" width="100%">
</picture>

> [!IMPORTANT]
> **Unofficial.** Not affiliated with or endorsed by Integrated Control Technology. "ICT" and "Protege" are trademarks of their owner, used here only to describe compatibility.

> [!WARNING]
> **It controls a live security system.** Use a dedicated operator with only the permissions Home Assistant needs, and test arming, disarming and door control while you're on site.

## What you get

| | |
|---|---|
| **Alarm panel** | Away, Home, Night and Holidays, with the right modes in Apple Home, even during the exit delay. |
| **[Alarm card](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Alarm-card.md)** | Countdown, open zones, what set it off, a PIN keypad and recent activity. Follows your theme, light or dark. Ships with the integration. |
| **[Arm when ready](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Arm-when-ready.md)** | Arms the moment the last window shuts, or gives up after 30 minutes. |
| **[Automations](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Automations.md)** | "Access granted", "Door forced or left open", "Area failed to arm" and emergency triggers, plus an "Area is ready to arm" condition. |
| **Doors** | Timed unlock, hold open, visitor unlock, lock every door at once, forced and left-open sensors, and who came in last. |
| **Who did it** | The keypad user, card, PIN or Home Assistant user behind every arm, disarm and door. |
| **[Voice](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Voice.md)** | "Is the house armed?", "Can I arm?", "Who came in last?" |
| **Health** | Trouble inputs, an "Alarm fault" sensor, supply voltage and Repairs alerts. |
| **Fast and local** | Updates about every second, straight from your controller. No cloud. |

Also: [Apple Home, wall tablets and Alarmo sync](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Apple-Home-and-Alarmo.md), [actions](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Actions.md), and [how it looks after your controller](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/How-it-protects-your-controller.md).

## Which integration is right for you?

There are two Home Assistant integrations for Protege WX, and they're made to sit side by side. Pick the one that matches your controller:

| Your controller | Use |
|---|---|
| Web interface over **plain HTTP** (usually port 7377), including older firmware, or **HTTPS** | **This one** |
| Has the **Automation and Control** licence | **[ICT Protege](https://github.com/caboose014/ICT-Protege-Home-Assistant)** by caboose014: the panel pushes changes instantly and checks codes itself |

Both work without the licence. This one adds the [alarm card](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Alarm-card.md), [Arm when ready](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Arm-when-ready.md), Alarmo sync, automation triggers and Assist questions. Set up only one of them for each controller, so the panel isn't polled twice.

## Quick start

1. **Install** from the Marketplace (Home Assistant 2026.11+) or HACS with the button above. [Other ways](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Installation.md).
2. **Create an operator** for Home Assistant in the Protege web interface, with a 15-minute session timeout. [Details](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Setup.md).
3. **Add the integration** with the web interface address (for example `192.168.1.10:7377`, or `https://192.0.2.10` for HTTPS) and the operator's login.
4. **Add the card**: search for **Protege WX alarm** in the dashboard editor.

Needs a Protege WX with its web interface turned on over HTTP or HTTPS, and Home Assistant 2025.7.2 or newer. Tested on a real controller with web interface 2.3.x over HTTP. HTTPS and older web interfaces have only been tested against a simulated controller, not real hardware. Please [tell us how it went](https://github.com/olliemaller/ha-protege-wx/issues/new/choose) on yours.

> [!WARNING]
> **Plain HTTP isn't private.** Anyone who can see traffic on your network can see the requests between Home Assistant and the controller and could tamper with them. The login is a challenge and response, so the password isn't sent, but someone who records a login can try to guess the password offline, and the encrypted replies can be altered in transit. Put the controller on an isolated VLAN (or behind a firewall rule) that only Home Assistant can reach, give Home Assistant its own operator with only the permissions it needs and a long password, and never expose the web interface to the internet. HTTPS hides the traffic from someone only listening, but with the controller's self-signed certificate (Verify the SSL certificate off) it doesn't stop someone who can intercept it, so the same advice applies.

## Security at a glance

- **Wrong PINs lock out.** After 5 wrong PINs in 5 minutes, or 20 in a day, every Home Assistant PIN is blocked for 5 minutes, doubling with each lockout up to an hour, until a day passes without one. The controller's own keypads keep working. Home Assistant shows a notification, and restarting doesn't clear it.
- **Only admins** can turn a user's PIN on or off with `protege_wx.set_user_enabled`, as with editing users in the options. Automations and scripts still can.
- **Force arm follows the area's switches.** If **Allow arm away** or **Allow arm night** is off, the matching Force arm button refuses, as the alarm panel does.
- **Outputs can need a PIN.** Optional, off by default: pick outputs wired to a door strike or gate under **Configure**, and, once you add PIN users, they only turn on with a disarm PIN through `protege_wx.pulse_output`.
- **A refused reading doesn't blank the panel.** If the controller refuses one status table once (it's busy), the last readings stay. After 3 refusals in a row only that table's entities go unavailable, and setup names the missing operator permission.

More in [How it protects your controller](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/How-it-protects-your-controller.md).

## Help and contributing

- Something not working? See [Troubleshooting](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Troubleshooting.md), then [open an issue](https://github.com/olliemaller/ha-protege-wx/issues/new/choose).
- Found a security problem? Report it privately; see the [security policy](https://github.com/olliemaller/ha-protege-wx/blob/main/SECURITY.md).
- Want to help? Read [CONTRIBUTING](https://github.com/olliemaller/ha-protege-wx/blob/main/CONTRIBUTING.md) and the [code of conduct](https://github.com/olliemaller/ha-protege-wx/blob/main/CODE_OF_CONDUCT.md).

## Credits

- **[ICT Protege](https://github.com/caboose014/ICT-Protege-Home-Assistant) by caboose014**, the Home Assistant integration for Protege that inspired this one. Its author kindly credits and links this project too. If your panel has the Automation and Control licence, use theirs.
- **[protege-wx-cli](https://github.com/mitchell-johnson/protege-wx-cli) by Mitchell Johnson**, whose protocol work this builds on (MIT).

[More credits](https://github.com/olliemaller/ha-protege-wx/blob/main/docs/Development.md#credits).

## Licence

[MIT](https://github.com/olliemaller/ha-protege-wx/blob/main/LICENSE). See also [NOTICE](https://github.com/olliemaller/ha-protege-wx/blob/main/NOTICE).
