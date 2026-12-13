# Troubleshooting

| Problem | Fix |
|---|---|
| **"The controller rejected the username or password"** | Log in to the web interface with the same operator to check the details. Check the operator isn't disabled. |
| **"The operator is locked out for … seconds"** | Too many failed logins. Wait for the time shown, then try again. |
| **"Too many wrong PINs"** | After 5 wrong PINs in 5 minutes, every PIN is blocked for 5 minutes, doubling with each lockout in a row (up to a day) until a right PIN is entered. The message says how long is left. Restarting Home Assistant doesn't clear it. Wait, then try again. |
| **"This integration talks to the web interface over plain HTTP"** | You entered an HTTPS address or port 443. Use the web interface's HTTP port (usually 7377). If your controller only offers HTTPS, use [ICT Protege](https://github.com/caboose014/ICT-Protege-Home-Assistant) instead. |
| **Can't connect** | Check you can open `http://<host>:<port>` in a browser on the same network as Home Assistant. |
| **Away won't arm, Home works** | A zone is open (for example someone moving in a room). Check *Ready to arm* or the error message, use [Arm when ready](Arm-when-ready.md), or **Force arm away**. |
| **Some entities unavailable, the rest fine** | The controller is refusing one status table, usually because the operator lacks that permission (for example area status). One refusal keeps the last readings; after 3 in a row that table's entities go unavailable. Give the operator the permission named in Repairs or the setup warning. |
| **No "who did it"** | The operator needs permission to view the event log. Repairs will also tell you. |
| **Arm when ready switch won't turn on** | Arming needs a PIN. Use the alarm card's button or the `protege_wx.arm_when_ready` action with a `code`. |
| **Alarm card shows "Configuration error"** | Update to the latest version, restart Home Assistant, then refresh the browser or app (in the Companion app: **Settings > Reset frontend cache**). |
| **No triggers in the automation editor** | They need Home Assistant 2026.10 or later. On older versions, use the [event entities](Automations.md#event-entities). |
| **No "Last seen" sensor for someone** | It's created the first time that person uses a card or PIN at a door after the integration is running. Entries read while Home Assistant was restarting don't count. |
| **Something seems stuck** | Check the **Connection** sensor on the controller device: it shows whether the link is up, reconnecting or backing off to protect the controller. |

## Known limitations

- **Plain HTTP only.** Controllers whose web interface is HTTPS-only need [ICT Protege](https://github.com/caboose014/ICT-Protege-Home-Assistant) instead.
- **Polled, not pushed.** Changes show up within about a second (doors, troubles and outputs within 5 s), not instantly as with the Automation and Control licence.
- **PINs are Home Assistant's own.** Arming and disarming use the users you add in the integration's options, checked by Home Assistant. They're separate from the controller's keypad users.
- **Tested on one real controller** (web interface 2.3.x, WX firmware 4.00). Older web interfaces have only been tested against a simulated controller.

## Diagnostics and logs

Download diagnostics from the integration's ⋮ menu. Passwords, PINs, serials and names in event lines are redacted. Attach it to a [bug report](https://github.com/olliemaller/ha-protege-wx/issues/new/choose).

Debug logging: the quickest way is **Settings > Devices & services > ICT Protege WX**, then **Enable debug logging** in the ⋮ menu. Reproduce the problem, then select **Disable debug logging** and your browser downloads the log. That covers both the integration and the `aioprotegewx` library that talks to the controller.

To keep it on across restarts, add both loggers to `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.protege_wx: debug
    aioprotegewx: debug
```

Found a security problem? Please don't open an issue; see the [security policy](../SECURITY.md).
