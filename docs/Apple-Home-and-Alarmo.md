# Apple Home and Alarmo

## Apple Home (HomeKit Bridge)

Add these to your HomeKit Bridge and they appear in the Home app:

- the **alarm panel**: Away, Home and Night map to HomeKit's Away, Stay and Night;
- the **locks**;
- the **zone sensors**;
- **Alarm fault**.

Diagnostic and configuration entities, including *Hold open* and *Arm when ready*, are left out of the bridge by default. "Turn on all switches" can't hold every door open or arm the house.

> [!TIP]
> If you set up PINs, Apple Home needs one too. Add it to the HomeKit Bridge's YAML `entity_config` for the alarm panel (`code: "1234"`); the bridge's UI options don't have this setting.

## Wall tablets and keypad cards

Add users and PINs in the [options](Setup.md#3-options). Any keypad-style alarm card then works: the [Protege WX alarm card](Alarm-card.md), the built-in **Alarm panel** card, or other custom cards. You need a valid PIN to disarm, and to arm unless you turn that off. The force-arm buttons can't take a PIN, so they refuse while arming needs one. The user's name shows as `changed_by`.

## Alarmo

Already using **[Alarmo](https://github.com/nielsfaber/alarmo)**? Turn on **Alarmo sync** in the options and pick the Alarmo alarm and the Protege area. Arming or disarming either one does the same to the other:

- the controller has the final say. If it refuses to arm because a zone is open, Alarmo is disarmed again, so the two never disagree about whether the house is protected;
- arming from a Protege keypad arms Alarmo straight away, skipping Alarmo's own exit delay;
- after a restart, Alarmo is set to match the controller, never the other way round;
- if Alarmo asks for a code from automations, save it in the sync options.

> [!IMPORTANT]
> Both ways, anyone who can arm or disarm Alarmo can do the same to the real alarm, with Alarmo's codes rather than the PINs set up here. Make sure Alarmo asks for a code to disarm, or choose **Protege to Alarmo only**.

### Who handles the alarm

The sync's **Direction** setting picks how much Alarmo does:

| Direction | Arming | Alarmo's sensor list | When the controller goes into alarm |
|---|---|---|---|
| **Protege to Alarmo only** | Protege arms Alarmo; Alarmo can't arm the real alarm | left as you set it | Alarmo stays armed |
| **Both ways** | either arms the other | left as you set it | Alarmo stays armed |
| **Alarmo handles everything** | either arms the other | every zone of the area is added | Alarmo is triggered too |

With **Alarmo handles everything**, Alarmo's notifications and actions take over from the integration's own. The controller still detects and sounds its siren:

- each zone goes into Alarmo with its type (door, window, motion, tamper, environmental) and the modes it's armed in. Zones the controller leaves out when stay-armed are left out of Home, and out of Night when Night is set to stay;
- the zones go in **switched off**, so Alarmo never raises a second alarm of its own and can't fire during the controller's entry delay. The controller decides, and the sync triggers Alarmo when it goes into alarm, including 24-hour zones such as tamper or fire while disarmed;
- a zone already in Alarmo is never rewritten, so a sensor you set up yourself, or a change you make to an added zone (switching it on, groups, modes), stays. Switching to another direction, or removing the integration, takes out only the zones it added;
- Alarmo has no official way for another integration to add sensors, so this uses the same method as Alarmo's settings page. If an Alarmo update changes it, a repair says so, and arming, disarming and triggering keep working.

For most homes, the Protege panel and PINs on their own are enough.
