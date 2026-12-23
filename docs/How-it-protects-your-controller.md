# How it protects your controller

## Why the web interface

ICT's official way to talk to other systems is the **Automation and Control** service on port 21000. It needs a paid licence, and many WX controllers don't have one. Every WX does have a **web interface**. This integration speaks the same encrypted protocol as those web pages, so if you can log in to your controller in a browser, Home Assistant can control it.

If your controller has the licence, or only offers its web interface over HTTPS, [ICT Protege](https://github.com/caboose014/ICT-Protege-Home-Assistant) by caboose014 is the better fit.

## Being gentle

A controller whose session table filled with abandoned sessions has been seen to stall and reboot. This integration is careful:

- **One session.** It logs in once, keeps that session, and logs out on reload and shutdown.
- **Gentle reconnects.** A dropped session is re-established once. If the controller refuses straight away, logins pause for 30 s, doubling up to 10 minutes, and never exceed 6 in 10 minutes.
- **No operator lockouts.** A refused password (`FAIL:<n>`) stops all login attempts at once and asks you to sign in again. After a reply it can't decrypt (for example after the controller restarts) it logs in again. A bare refusal (`FAIL`) gets one slow retry an hour later; a third in a row stops and asks for the password.
- **Commands aren't repeated.** If the reply to a command (unlock, disarm...) is lost or can't be read, it may already have run, so it isn't sent again. You get an error, and the next poll shows what really happened.
- **Small, cheap polls.** At the default 1 s interval, every second it reads area status, zone status and the newest event-log page. Doors, troubles and outputs are read when the log says they changed, and at least every 5 s. Health is read every minute.
- **Honest states.** Unknown or unreadable states show as unavailable, never as a reassuring *disarmed*, *locked* or *closed*. An arm is reported as successful only after the controller confirms it.
- **Local only.** It talks only to your controller over your own network. No cloud. The protocol code is its own library, [aioprotegewx](https://github.com/olliemaller/aioprotegewx), which Home Assistant installs for you.

## Your network

The web interface speaks plain HTTP or HTTPS, carrying the controller's own protocol. HTTPS with the controller's self-signed certificate (Verify the SSL certificate off) hides the traffic from someone listening, but not from someone who can intercept it. The login is a challenge and response, so the password never crosses the network, but:

- someone who records a login can try passwords offline until one matches, so a long operator password matters;
- replies are encrypted but not signed, so someone on the path could alter them;
- a controller found by its MAC address (DHCP) is followed to a new address on that alone.

So put the controller on an isolated VLAN, or behind a firewall rule, that only Home Assistant can reach. Give Home Assistant its own operator with only the areas, doors and outputs it needs, and never expose the web interface to the internet.
